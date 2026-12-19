"""Multi-stage async IPTV stream validator.

Runs Stage 1 HTTP/HLS/MPEG-TS checks, Stage 2 ffprobe, and Stage 3 blackdetect.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import shutil
import time
from collections.abc import (
  AsyncIterator,
  Awaitable,
  Callable,
  Collection,
  Mapping,
  Sequence,
)
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Literal, TypeVar
from urllib.parse import urljoin

import aiohttp

from bellhop.common.http_utils import (
  ClientSessionFactory,
  UpstreamTargetBlockedError,
  default_session_factory,
  extract_explicit_private_origins,
  open_upstream_url,
  redact_url_secrets,
  validate_upstream_url,
)
from bellhop.common.schedule import (
  compute_stream_fingerprint,
  compute_url_fingerprint,
)
from bellhop.common.text_utils import (
  ISO_LANG_TO_ISO1,
  is_offline_placeholder_url,
)
from bellhop.common.tuner_usage import (
  DEFAULT_TEARDOWN_SETTLE_SEC,
  TunerClaim,
  TunerUsageTracker,
)
from bellhop.config import AppConfig, UserAccount
from bellhop.pipeline.models import (
  MappedChannel,
  MatchCandidate,
  ProbeResult,
  XtreamAccountInfo,
  XtreamStream,
  is_audio_group,
)
from bellhop.pipeline.playlist import resolve_stream_url

logger = logging.getLogger(__name__)

STREAM_USER_AGENT = "VLC/3.0.20 LibVLC/3.0.20"
FFMPEG_PROTOCOL_WHITELIST = "http,https,tcp,tls,crypto,hls"
TS_PACKET_SIZE = 188
TS_SYNC_BYTE = 0x47
AUDIO_LANG_MISMATCH_PREFIX = "Audio track language mismatch"
BLACK_DURATION_RE = re.compile(r"black_duration:\s*([0-9]+(?:\.[0-9]+)?)")

DEFAULT_INTER_PROBE_DELAY_SEC: float = 0.35
DEFAULT_HTTP_TIMEOUT_SEC: float = 8.0
DEFAULT_MIN_BYTES_TO_READ: int = 8192
DEFAULT_FFPROBE_TIMEOUT_SEC: float = 12.0
DEFAULT_BLACK_SAMPLE_SEC: float = 1.5
DEFAULT_USE_FFPROBE: bool = True
DEFAULT_DETECT_BLACK_SCREEN: bool = True
DEFAULT_CHECK_AUDIO_LANGUAGE: bool = True
PREEMPTION_API_RETRY_DELAYS_SEC: tuple[float, ...] = (2.0, 4.0)
_OFFLINE_PLACEHOLDER_ERR_TOKEN = "offline placeholder"
_BLOCKED_UPSTREAM_ERR_TOKEN = "blocked upstream"


def _is_deterministic_stream_failure(probe: ProbeResult) -> bool:
  """Return True when failure comes from stream content vs tuner loss."""
  if probe.black_screen:
    return True
  err = (probe.error or "").lower()
  return (
    _OFFLINE_PLACEHOLDER_ERR_TOKEN in err or _BLOCKED_UPSTREAM_ERR_TOKEN in err
  )


_ItemT = TypeVar("_ItemT")
_ResT = TypeVar("_ResT")

UNDETERMINED_LANG_CODES = frozenset(
  {
    "und",
    "unk",
    "mul",
    "zxx",
    "mis",
    "nar",
    "qaa",
    "qab",
    "qac",
    "none",
    "unknown",
    "n/a",
  }
)

ProgressCallback = Callable[[MappedChannel, int, int], None]


def normalize_audio_language_code(raw_lang: str | None) -> str | None:
  """Normalize an ISO-639 audio language tag, ignoring `und` and `mul`."""
  if not raw_lang:
    return None
  token = re.split(r"[-_]", raw_lang.strip().lower(), maxsplit=1)[0].strip()
  if not token or token in UNDETERMINED_LANG_CODES:
    return None
  if token in ISO_LANG_TO_ISO1:
    return ISO_LANG_TO_ISO1[token]
  if len(token) in (2, 3) and token.isalpha():
    return token
  return None


def check_audio_language_compatibility(
  expected_lang: str | None,
  audio_languages: Sequence[str],
  *,
  allow_audio_only: bool = False,
) -> tuple[bool, bool]:
  """Return `(is_compatible, is_verified_match)` for slot vs probe audio."""
  if allow_audio_only:
    return (True, False)
  expected = normalize_audio_language_code(expected_lang)
  actual = [
    normed
    for raw in audio_languages
    if (normed := normalize_audio_language_code(raw)) is not None
  ]
  if expected is None or not actual:
    return (True, False)
  if expected in actual:
    return (True, True)
  return (False, False)


def clone_probe_with_language_mismatch(
  probe: ProbeResult, expected_lang: str
) -> ProbeResult:
  """Return a slot-scoped demoted `ProbeResult` for audio mismatch."""
  exp = normalize_audio_language_code(expected_lang) or expected_lang
  tracks = ",".join(probe.audio_languages) or "unknown"
  return replace(
    probe,
    ok=True,
    audio_language_mismatch=True,
    error=f"{AUDIO_LANG_MISMATCH_PREFIX} ({tracks} != {exp}); demoted fallback",
  )


def strip_slot_language_mismatch(probe: ProbeResult) -> ProbeResult:
  """Recover stream health if `probe` was flagged only for audio language."""
  if not probe.black_screen and (
    probe.audio_language_mismatch
    or (
      not probe.ok
      and probe.error is not None
      and probe.error.startswith(AUDIO_LANG_MISMATCH_PREFIX)
    )
  ):
    return replace(probe, ok=True, audio_language_mismatch=False, error=None)
  return probe


def parse_blackdetect_duration(stderr_text: str) -> float:
  """Sum `black_duration:<sec>` intervals reported by `ffmpeg`."""
  total = 0.0
  for match in BLACK_DURATION_RE.finditer(stderr_text):
    try:
      total += float(match.group(1))
    except ValueError:
      continue
  return total


def effective_concurrency(
  config: AppConfig, account: XtreamAccountInfo | None = None
) -> int:
  """Compute safe probe concurrency hard-capped at `max_connections`."""
  desired = max(1, config.validation.max_tuner_count)
  if account is None:
    return desired
  return max(1, min(desired, max(1, account.max_connections)))


def has_mpegts_sync(data: bytes) -> bool:
  """Verify 188-byte MPEG-TS `0x47` sync cadence in an initial buffer."""
  n = len(data)
  if n < TS_PACKET_SIZE * 2:
    return False
  limit = min(n - TS_PACKET_SIZE * 2, TS_PACKET_SIZE * 3)
  for offset in range(max(1, limit)):
    if (
      data[offset] == TS_SYNC_BYTE
      and data[offset + TS_PACKET_SIZE] == TS_SYNC_BYTE
    ):
      if offset + TS_PACKET_SIZE * 2 < n:
        if data[offset + TS_PACKET_SIZE * 2] == TS_SYNC_BYTE:
          return True
      else:
        return True
  return False


def _looks_like_fmp4_or_flv(data: bytes) -> bool:
  if len(data) >= 8 and data[4:8] in {b"ftyp", b"moof", b"styp"}:
    return True
  return bool(len(data) >= 3 and data[:3] == b"FLV")


def _looks_like_error_payload(data: bytes, content_type: str) -> bool:
  ct = content_type.lower()
  if "text/html" in ct or "application/json" in ct:
    return True
  head = data[:256].lstrip().lower()
  return head.startswith(
    (b"<!doctype", b"<html", b'{"user_info"', b'{"error"', b"error:")
  )


def _extract_first_hls_uri(manifest_text: str) -> tuple[str | None, bool]:
  """Return (first_uri, is_master_playlist) from an M3U8 manifest."""
  is_master = "#EXT-X-STREAM-INF" in manifest_text
  for raw_line in manifest_text.splitlines():
    line = raw_line.strip()
    if not line or line.startswith("#"):
      continue
    return line, is_master
  return None, is_master


def _parse_fps(rate_str: str | None) -> float | None:
  if not rate_str or rate_str in {"0/0", "0"}:
    return None
  if "/" in rate_str:
    num_s, den_s = rate_str.split("/", 1)
    try:
      num, den = float(num_s), float(den_s)
      return round(num / den, 2) if den > 0 else None
    except ValueError:
      return None
  try:
    val = float(rate_str)
    return round(val, 2) if val > 0 else None
  except ValueError:
    return None


_PROBED_TIER_RANK: dict[str | None, int] = {
  None: 0,
  "sd": 1,
  "hd": 2,
  "fhd": 3,
  "4k": 4,
}


def _probe_quality_sort_key(probe: ProbeResult) -> tuple[int, int, float]:
  """Rank probed streams by resolution tier, pixel area, then FPS."""
  return (
    _PROBED_TIER_RANK.get(probe.probed_quality_tier, 0),
    (probe.width or 0) * (probe.height or 0),
    probe.fps or 0.0,
  )


class TunerPreemptedError(Exception):
  """Raised internally when live validation yields the tuner to a viewer."""


@dataclass(slots=True)
class StreamProbeTask:
  """Single deduplicated candidate stream queued for Phase (4) validation."""

  stream: XtreamStream
  stream_fingerprint: str = ""
  allow_audio_only: bool = False


class StreamValidator:
  """Validates candidate live streams via HTTP/HLS, ffprobe, & ffmpeg."""

  def __init__(
    self,
    config: AppConfig,
    account: XtreamAccountInfo | None = None,
    *,
    pipeline_account: UserAccount | None = None,
    session_factory: ClientSessionFactory | None = None,
    tuner_usage: TunerUsageTracker | None = None,
    tuner_server_url: str = "",
    initial_concurrency: int | None = None,
    baseline_external: int = 0,
    initial_redirect_keys: Collection[tuple[str, float]] = (),
    preemption_settle_sec: float = DEFAULT_TEARDOWN_SETTLE_SEC,
    preemption_retry_delays_sec: Sequence[float] = (
      PREEMPTION_API_RETRY_DELAYS_SEC
    ),
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    inter_probe_delay_sec: float | None = None,
    http_timeout_sec: float | None = None,
    min_bytes_to_read: int | None = None,
    ffprobe_timeout_sec: float | None = None,
    black_sample_sec: float | None = None,
    use_ffprobe: bool | None = None,
    detect_black_screen: bool | None = None,
    check_audio_language: bool | None = None,
  ) -> None:
    self.config = config
    self.val_cfg = config.validation
    self.pipeline_account: UserAccount | None = (
      pipeline_account or config.pipeline_account
    )
    self._upstream_secret: str = (
      self.pipeline_account.upstream_password
      if self.pipeline_account is not None
      else ""
    )
    self.concurrency = (
      max(1, initial_concurrency)
      if initial_concurrency is not None
      else effective_concurrency(config, account)
    )
    self._max_active_probes: int = self.concurrency
    self._active_probes: int = 0
    self._preemption_checking: bool = False
    self._slot_cond = asyncio.Condition()
    self._preemption_lock = asyncio.Lock()
    self._preemption_epoch: int = 0
    self._last_preemption_outcome: Literal[
      "aborted", "scaled_down", "false_alarm"
    ] = "false_alarm"
    self._tuner_usage = tuner_usage
    self._tuner_server_url = (
      tuner_server_url or config.xtream.server_url
    ).strip()
    self._enforce_tuner_gate = bool(
      tuner_usage is not None
      and self.pipeline_account is not None
      and self._tuner_server_url
      and self.pipeline_account.upstream_username
    )
    self._validator_claim_id = (
      tuner_usage.validator_claim_id_for(self.pipeline_account)
      if (tuner_usage is not None and self.pipeline_account is not None)
      else ""
    )
    self._baseline_external: int = max(0, int(baseline_external))
    self._seen_redirect_keys: set[tuple[str, float]] = set(
      initial_redirect_keys
    )
    self._preemption_settle_sec = max(0.0, float(preemption_settle_sec))
    self._preemption_retry_delays_sec = tuple(
      max(0.0, float(d)) for d in preemption_retry_delays_sec
    )
    self._sleep_fn = sleep_fn
    self._inter_probe_delay_sec = max(
      0.0,
      DEFAULT_INTER_PROBE_DELAY_SEC
      if inter_probe_delay_sec is None
      else float(inter_probe_delay_sec),
    )
    self._http_timeout_sec = (
      DEFAULT_HTTP_TIMEOUT_SEC
      if http_timeout_sec is None
      else float(http_timeout_sec)
    )
    self._min_bytes_to_read = max(
      512,
      DEFAULT_MIN_BYTES_TO_READ
      if min_bytes_to_read is None
      else int(min_bytes_to_read),
    )
    self._ffprobe_timeout_sec = (
      DEFAULT_FFPROBE_TIMEOUT_SEC
      if ffprobe_timeout_sec is None
      else float(ffprobe_timeout_sec)
    )
    self._black_sample_sec = max(
      0.5,
      DEFAULT_BLACK_SAMPLE_SEC
      if black_sample_sec is None
      else float(black_sample_sec),
    )
    self._use_ffprobe = (
      DEFAULT_USE_FFPROBE if use_ffprobe is None else bool(use_ffprobe)
    )
    self._detect_black_screen = (
      DEFAULT_DETECT_BLACK_SCREEN
      if detect_black_screen is None
      else bool(detect_black_screen)
    )
    self._check_audio_language = (
      DEFAULT_CHECK_AUDIO_LANGUAGE
      if check_audio_language is None
      else bool(check_audio_language)
    )
    self._last_claim_heartbeat: float = 0.0
    self._had_any_ok_probe: bool = False
    self._consecutive_stage1_failures: int = 0
    self._consecutive_initial_stage1_failures: int = 0
    self._checked_initial_preemption: bool = False
    self._recent_stage1_fail_sids: list[int] = []
    self.rolled_back_sids: set[int] = set()
    self.preempted_reason: str | None = None
    self._session_factory: ClientSessionFactory = (
      session_factory or default_session_factory
    )
    self._probe_cache: dict[int, ProbeResult] = {}
    self._inflight: dict[int, asyncio.Future[ProbeResult]] = {}
    self.ffprobe_path: str | None = (
      shutil.which("ffprobe") if self._use_ffprobe else None
    )
    self.ffmpeg_path: str | None = (
      shutil.which("ffmpeg")
      if (self._use_ffprobe and self._detect_black_screen)
      else None
    )
    if self._use_ffprobe and not self.ffprobe_path:
      logger.warning(
        "ffprobe not found on PATH; proceeding with Stage 1 HTTP/MPEG-TS/HLS stream checks only."
      )

  def build_stream_url(self, stream: XtreamStream) -> str:
    return resolve_stream_url(
      stream, self.config, account=self.pipeline_account
    )

  def _stream_fingerprint_for(self, stream: XtreamStream) -> str:
    direct = stream.direct_source.strip()
    if direct:
      url_fp = compute_url_fingerprint(direct)
    elif self.config.xtream.server_url.strip():
      url_fp = compute_url_fingerprint(self.build_stream_url(stream))
    else:
      url_fp = ""
    return compute_stream_fingerprint(stream.category_name, stream.name, url_fp)

  @property
  def aborted_by_tuner_busy(self) -> bool:
    """Return `True` when validation yielded early due to busy tuner."""
    return self.preempted_reason is not None

  def _claim_now(self) -> float:
    return (
      self._tuner_usage.clock()
      if self._tuner_usage is not None
      else time.monotonic()
    )

  def _sync_validator_claim(self, slots: int) -> None:
    if not self._enforce_tuner_gate:
      return
    assert self._tuner_usage is not None
    assert self.pipeline_account is not None
    try:
      self._tuner_usage.acquire_validator_claim(
        self._tuner_server_url, self.pipeline_account, slots=slots
      )
      self._last_claim_heartbeat = self._claim_now()
    except OSError as exc:
      logger.warning("Failed updating validator tuner claim: %s", exc)

  def _evict_failed_probes(self, sids: Collection[int]) -> None:
    for sid in sids:
      self._probe_cache.pop(sid, None)
      self.rolled_back_sids.add(sid)

  def _update_seen_redirects(
    self,
    redirect_claims: Sequence[TunerClaim],
    *,
    max_connections: int,
  ) -> None:
    current_keys = {(c.claim_id, c.created_at) for c in redirect_claims}
    disappeared = self._seen_redirect_keys - current_keys
    if disappeared:
      self._baseline_external = min(
        max(1, max_connections), self._baseline_external + len(disappeared)
      )
    self._seen_redirect_keys = current_keys

  def _abort_tuner_busy_locked(self, reason: str) -> TunerPreemptedError:
    msg = reason or "Upstream tuner busy; deferring remaining validation"
    self.preempted_reason = msg
    self._slot_cond.notify_all()
    return TunerPreemptedError(msg)

  async def _acquire_probe_slot(self) -> int:
    async with self._slot_cond:
      while True:
        if self.aborted_by_tuner_busy:
          raise TunerPreemptedError(
            self.preempted_reason
            or "Upstream tuner busy; deferring remaining validation"
          )
        if not self._preemption_checking:
          if self._enforce_tuner_gate:
            assert self._tuner_usage is not None
            assert self.pipeline_account is not None
            local_snap = self._tuner_usage.get_local_usage(
              self._tuner_server_url, self.pipeline_account
            )
            self._update_seen_redirects(
              local_snap.redirect_claims,
              max_connections=local_snap.max_connections,
            )
            free = local_snap.free_slots_for_validator(
              baseline_external=self._baseline_external,
              exclude_claim_id=self._validator_claim_id,
            )
            next_budget = min(self._max_active_probes, free)
            if next_budget <= 0:
              raise self._abort_tuner_busy_locked(
                f"Upstream tuner claimed by viewer "
                f"({local_snap.effective_active}/{local_snap.max_connections} active); "
                "deferring remaining validation"
              )
            now = self._claim_now()
            if (
              next_budget != self._max_active_probes
              or (now - self._last_claim_heartbeat) >= 5.0
            ):
              self._max_active_probes = next_budget
              self._sync_validator_claim(next_budget)
          if self._active_probes < self._max_active_probes:
            self._active_probes += 1
            return self._max_active_probes
        await self._slot_cond.wait()

  async def _release_probe_slot(self) -> None:
    async with self._slot_cond:
      self._active_probes = max(0, self._active_probes - 1)
      self._slot_cond.notify_all()

  async def _abort_preemption(
    self,
    to_rollback: set[int],
    *,
    trigger: str,
    trigger_sid: int,
    reason: str,
  ) -> None:
    self._evict_failed_probes(to_rollback)
    logger.warning(
      "Preemption check aborted remaining validation "
      "(trigger=%s, stream=#%d, rolled_back=%d): %s",
      trigger,
      trigger_sid,
      len(to_rollback),
      reason,
    )
    async with self._slot_cond:
      self._abort_tuner_busy_locked(reason)

  async def _check_remote_preemption(
    self,
    failed_sids: set[int],
    *,
    probe_budget: int,
    trigger_reason: str = "",
    trigger_sid: int = 0,
  ) -> Literal["aborted", "scaled_down", "false_alarm"]:
    """Coordinate single-flight tuner preemption check and rollback.

    Uses `_preemption_epoch` so concurrent workers arriving while a check runs
    coalesce onto the completed check's decision instead of firing duplicate
    `player_api.php` calls. Drains `_active_probes` while holding
    `_preemption_checking = True` before releasing the validator claim, then
    retries transient lookup errors across `PREEMPTION_API_RETRY_DELAYS_SEC`
    before failing closed.
    """
    if not self._enforce_tuner_gate:
      return "false_alarm"
    assert self._tuner_usage is not None
    assert self.pipeline_account is not None
    eff_trigger = trigger_reason or "unknown"

    captured_epoch = self._preemption_epoch
    async with self._preemption_lock:
      if self.aborted_by_tuner_busy:
        self._evict_failed_probes(failed_sids)
        return "aborted"
      if self._preemption_epoch != captured_epoch:
        if self._last_preemption_outcome == "scaled_down":
          self._evict_failed_probes(failed_sids)
        return self._last_preemption_outcome

      outcome: Literal["aborted", "scaled_down", "false_alarm"] = "aborted"
      try:
        async with self._slot_cond:
          self._preemption_checking = True
          while self._active_probes > 0 and not self.aborted_by_tuner_busy:
            await self._slot_cond.wait()

        to_rollback = failed_sids | set(self._recent_stage1_fail_sids)
        logger.info(
          "Triggering preemption check (trigger=%s, stream=#%d, rollback_candidates=%d, budget=%d).",
          eff_trigger,
          trigger_sid,
          len(to_rollback),
          probe_budget,
        )
        local_snap = self._tuner_usage.get_local_usage(
          self._tuner_server_url, self.pipeline_account
        )
        self._update_seen_redirects(
          local_snap.redirect_claims,
          max_connections=local_snap.max_connections,
        )
        local_free = local_snap.free_slots_for_validator(
          baseline_external=self._baseline_external,
          exclude_claim_id=self._validator_claim_id,
        )
        if local_free <= 0:
          local_reason = (
            f"Upstream tuner claimed by viewer "
            f"({local_snap.effective_active}/{local_snap.max_connections} active); "
            "deferring remaining validation"
          )
          await self._abort_preemption(
            to_rollback,
            trigger=eff_trigger,
            trigger_sid=trigger_sid,
            reason=local_reason,
          )
          outcome = "aborted"
        else:
          with contextlib.suppress(OSError):
            self._tuner_usage.release_validator_claim(
              self._tuner_server_url, self.pipeline_account
            )
          if self._preemption_settle_sec > 0.0:
            await self._sleep_fn(self._preemption_settle_sec)

          total_attempts = 1 + len(self._preemption_retry_delays_sec)
          snap = None
          for attempt_idx in range(total_attempts):
            snap = await self._tuner_usage.get_usage(
              self._tuner_server_url,
              self.pipeline_account,
              purpose="preemption_check",
              force_refresh=True,
            )
            if snap.upstream is not None and not snap.upstream_error:
              break
            if attempt_idx < len(self._preemption_retry_delays_sec):
              delay = self._preemption_retry_delays_sec[attempt_idx]
              logger.warning(
                "Preemption status check attempt %d/%d failed for account %s "
                "(trigger=%s, stream=#%d); retrying in %.1fs.",
                attempt_idx + 1,
                total_attempts,
                self.pipeline_account.account_id,
                eff_trigger,
                trigger_sid,
                delay,
              )
              if delay > 0.0:
                await self._sleep_fn(delay)

          assert snap is not None
          if snap.upstream is None or snap.upstream_error:
            free = 0
            reason = (
              "Upstream Xtream account status unavailable during preemption check; "
              "deferring remaining validation"
            )
          else:
            self._baseline_external = max(
              0, snap.upstream_external_active - snap.pending_teardown_slots
            )
            self._seen_redirect_keys = {
              (c.claim_id, c.created_at) for c in snap.redirect_claims
            }
            free = snap.free_slots
            reason = (
              f"Upstream tuner busy during validation "
              f"({snap.effective_active}/{snap.max_connections} active); "
              "deferring remaining validation"
            )

          if free <= 0:
            await self._abort_preemption(
              to_rollback,
              trigger=eff_trigger,
              trigger_sid=trigger_sid,
              reason=reason,
            )
            outcome = "aborted"
          else:
            self._consecutive_stage1_failures = 0
            self._consecutive_initial_stage1_failures = 0
            self._recent_stage1_fail_sids.clear()
            if free < probe_budget:
              self._evict_failed_probes(to_rollback)
              self._max_active_probes = min(self._max_active_probes, free)
              logger.warning(
                "Preemption check scaled validation concurrency %d -> %d "
                "(upstream active=%d/%d, rolled_back=%d).",
                probe_budget,
                self._max_active_probes,
                snap.effective_active,
                snap.max_connections,
                len(to_rollback),
              )
              outcome = "scaled_down"
            else:
              logger.info(
                "Preemption check cleared (trigger=%s, stream=#%d, "
                "upstream active=%d/%d, free=%d); resuming validation.",
                eff_trigger,
                trigger_sid,
                snap.effective_active,
                snap.max_connections,
                free,
              )
              outcome = "false_alarm"
            self._sync_validator_claim(self._max_active_probes)
      except BaseException:
        if outcome == "aborted" and self.preempted_reason is None:
          self.preempted_reason = (
            "Preemption check interrupted; deferring remaining validation"
          )
        raise
      finally:
        self._preemption_epoch += 1
        self._last_preemption_outcome = outcome
        async with self._slot_cond:
          self._preemption_checking = False
          self._slot_cond.notify_all()

      return outcome

  @contextlib.asynccontextmanager
  async def _validator_tuner_session(
    self,
  ) -> AsyncIterator[aiohttp.ClientSession]:
    stop_heartbeat = asyncio.Event()
    heartbeat_task: asyncio.Task[None] | None = None
    if self._enforce_tuner_gate:
      self._sync_validator_claim(self._max_active_probes)

      async def _heartbeat() -> None:
        while not stop_heartbeat.is_set() and not self.aborted_by_tuner_busy:
          try:
            await asyncio.wait_for(stop_heartbeat.wait(), timeout=10.0)
          except asyncio.TimeoutError:
            if (
              self._enforce_tuner_gate
              and not self._preemption_checking
              and not self.aborted_by_tuner_busy
            ):
              self._sync_validator_claim(self._max_active_probes)

      heartbeat_task = asyncio.create_task(_heartbeat())

    timeout = aiohttp.ClientTimeout(
      total=None,
      connect=min(5.0, self._http_timeout_sec),
      sock_read=self._http_timeout_sec,
    )
    try:
      async with self._session_factory(
        timeout=timeout,
        headers={"User-Agent": STREAM_USER_AGENT, "Icy-MetaData": "0"},
      ) as client:
        yield client
    finally:
      stop_heartbeat.set()
      if heartbeat_task is not None:
        if not heartbeat_task.done():
          heartbeat_task.cancel()
        await asyncio.gather(heartbeat_task, return_exceptions=True)
      if self._enforce_tuner_gate:
        assert self._tuner_usage is not None
        assert self.pipeline_account is not None
        with contextlib.suppress(OSError):
          self._tuner_usage.release_validator_claim(
            self._tuner_server_url, self.pipeline_account
          )

  async def _run_worker_pool(
    self,
    items: Sequence[_ItemT],
    run_item: Callable[[_ItemT, aiohttp.ClientSession], Awaitable[_ResT]],
    *,
    on_start: Callable[[_ItemT, int, int], None] | None = None,
    on_done: Callable[[_ItemT, _ResT, int, int], None] | None = None,
  ) -> None:
    if not items:
      return
    async with self._validator_tuner_session() as client:
      total = len(items)
      completed = 0
      queue: asyncio.Queue[_ItemT] = asyncio.Queue()
      for item in items:
        queue.put_nowait(item)

      async def _worker() -> None:
        nonlocal completed
        while not queue.empty():
          if self.aborted_by_tuner_busy:
            return
          try:
            item = queue.get_nowait()
          except asyncio.QueueEmpty:
            return
          if on_start is not None:
            on_start(item, completed, total)
          try:
            res = await run_item(item, client)
          except TunerPreemptedError:
            return
          else:
            completed += 1
            if on_done is not None:
              on_done(item, res, completed, total)
          finally:
            queue.task_done()

      worker_count = min(max(1, self.concurrency), max(1, total))
      workers = [asyncio.create_task(_worker()) for _ in range(worker_count)]
      await asyncio.gather(*workers)

  async def validate_streams(
    self,
    tasks: Sequence[StreamProbeTask],
    *,
    on_stream_start: Callable[[StreamProbeTask, int, int], None] | None = None,
    on_stream_done: Callable[[StreamProbeTask, ProbeResult, int, int], None]
    | None = None,
  ) -> dict[int, ProbeResult]:
    """Probe deduplicated stream tasks once each while respecting limits."""
    results: dict[int, ProbeResult] = {}

    async def _run_stream(
      task: StreamProbeTask, client: aiohttp.ClientSession
    ) -> ProbeResult:
      probe = await self.probe_stream(
        task.stream,
        client,
        allow_audio_only=task.allow_audio_only,
      )
      updated = probe
      if (
        task.stream_fingerprint
        and updated.stream_fingerprint != task.stream_fingerprint
      ):
        updated = replace(updated, stream_fingerprint=task.stream_fingerprint)
      if not updated.checked_at:
        updated = replace(
          updated, checked_at=datetime.now(timezone.utc).isoformat()
        )
      if updated is not probe:
        self._probe_cache[task.stream.stream_id] = updated
      results[task.stream.stream_id] = updated
      return updated

    await self._run_worker_pool(
      tasks,
      _run_stream,
      on_start=on_stream_start,
      on_done=on_stream_done,
    )
    return results

  async def validate_mappings(
    self,
    mappings: list[MappedChannel],
    *,
    on_channel_done: ProgressCallback | None = None,
    on_channel_start: ProgressCallback | None = None,
  ) -> list[MappedChannel]:
    """Validate candidates per channel, stopping on first winner."""

    async def _run_channel(
      mapped: MappedChannel, client: aiohttp.ClientSession
    ) -> MappedChannel:
      await self._validate_single_channel(mapped, client)
      return mapped

    def _on_done(
      mapped: MappedChannel,
      _res: MappedChannel,
      completed: int,
      total: int,
    ) -> None:
      if on_channel_done is not None:
        on_channel_done(mapped, completed, total)

    await self._run_worker_pool(
      mappings,
      _run_channel,
      on_start=on_channel_start,
      on_done=_on_done if on_channel_done is not None else None,
    )
    return mappings

  async def _validate_single_channel(
    self,
    mapped: MappedChannel,
    client: aiohttp.ClientSession,
  ) -> None:
    if not mapped.candidates:
      return

    last_probe: ProbeResult | None = None
    fallback_sd: tuple[MatchCandidate, ProbeResult] | None = None
    fallback_mismatch: tuple[MatchCandidate, ProbeResult] | None = None
    allow_audio_only = is_audio_group(mapped.channel.group)

    for candidate in mapped.candidates:
      if candidate.is_fallback and (
        fallback_sd is not None or fallback_mismatch is not None
      ):
        break
      mapped.probes_attempted += 1
      probe = await self.probe_stream(
        candidate.stream,
        client,
        allow_audio_only=allow_audio_only,
      )
      if not probe.ok:
        last_probe = probe
        continue

      probed_tier = probe.probed_quality_tier
      if (
        mapped.channel.is_4k and probed_tier is not None and probed_tier != "4k"
      ):
        last_probe = probe
        continue

      if probed_tier is not None:
        candidate.quality_tier = probed_tier

      if self._check_audio_language:
        compat, _ = check_audio_language_compatibility(
          mapped.channel.language,
          probe.audio_languages,
          allow_audio_only=allow_audio_only,
        )
        if not compat:
          demoted_probe = clone_probe_with_language_mismatch(
            probe, mapped.channel.language
          )
          if fallback_mismatch is None or _probe_quality_sort_key(
            demoted_probe
          ) > _probe_quality_sort_key(fallback_mismatch[1]):
            fallback_mismatch = (candidate, demoted_probe)
          last_probe = demoted_probe
          continue

      if (
        not allow_audio_only
        and not mapped.channel.is_4k
        and probed_tier == "sd"
      ):
        if fallback_sd is None or _probe_quality_sort_key(
          probe
        ) > _probe_quality_sort_key(fallback_sd[1]):
          fallback_sd = (candidate, probe)
        last_probe = probe
        continue

      mapped.selected = candidate
      mapped.probe = probe
      return

    # Fall back to best working SD stream before considering language-mismatched
    # streams.
    if fallback_sd is not None:
      mapped.selected, mapped.probe = fallback_sd
      return

    # If no language-compatible stream succeeded, fall back to the highest
    # quality working stream demoted solely for audio-track language metadata.
    if fallback_mismatch is not None:
      mapped.selected, mapped.probe = fallback_mismatch
      return

    # Record last failed probe for diagnostics if all candidates failed
    mapped.probe = last_probe

  async def probe_stream(
    self,
    stream: XtreamStream,
    client: aiohttp.ClientSession,
    *,
    allow_audio_only: bool = False,
  ) -> ProbeResult:
    """Probe one Xtream stream (deduplicated across sharing channels)."""
    if self.aborted_by_tuner_busy:
      raise TunerPreemptedError(
        self.preempted_reason
        or "Upstream tuner busy; deferring remaining validation"
      )
    sid = stream.stream_id
    if sid in self._probe_cache:
      return self._probe_cache[sid]

    if sid in self._inflight:
      return await asyncio.shield(self._inflight[sid])

    eff_fp = self._stream_fingerprint_for(stream)
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[ProbeResult] = loop.create_future()
    self._inflight[sid] = fut

    try:
      result: ProbeResult | None = None
      for attempt in range(2):
        probe_budget = await self._acquire_probe_slot()
        try:
          try:
            result = await self._execute_two_stage_probe(
              stream,
              client,
              allow_audio_only=allow_audio_only,
            )
          finally:
            if self._inter_probe_delay_sec > 0:
              await self._sleep_fn(self._inter_probe_delay_sec)
        finally:
          await self._release_probe_slot()

        if result.ok:
          self._had_any_ok_probe = True
          self._consecutive_stage1_failures = 0
          self._consecutive_initial_stage1_failures = 0
          self._recent_stage1_fail_sids.clear()
          break

        if not self._enforce_tuner_gate:
          break
        if _is_deterministic_stream_failure(result):
          break

        stage1_then_later_fail = bool(result.ffprobe_checked)
        preemption_http = result.http_status in {403, 458}
        if not stage1_then_later_fail:
          if self._had_any_ok_probe:
            self._consecutive_stage1_failures += 1
            if sid not in self._recent_stage1_fail_sids:
              self._recent_stage1_fail_sids.append(sid)
          elif not self._checked_initial_preemption:
            self._consecutive_initial_stage1_failures += 1
            if sid not in self._recent_stage1_fail_sids:
              self._recent_stage1_fail_sids.append(sid)

        should_check_initial = (
          not self._had_any_ok_probe
          and not self._checked_initial_preemption
          and self._consecutive_initial_stage1_failures >= 3
        )
        trigger_reason = ""
        if preemption_http:
          trigger_reason = "http_403_458"
        elif stage1_then_later_fail:
          trigger_reason = "stage2_ffprobe_failure"
        elif should_check_initial:
          trigger_reason = "initial_3_stage1_failures"
        elif self._consecutive_stage1_failures >= 3:
          trigger_reason = "3_consecutive_stage1_failures"

        if trigger_reason:
          if should_check_initial:
            self._checked_initial_preemption = True
          outcome = await self._check_remote_preemption(
            {sid, *self._recent_stage1_fail_sids},
            probe_budget=probe_budget,
            trigger_reason=trigger_reason,
            trigger_sid=sid,
          )
          if outcome == "aborted":
            raise TunerPreemptedError(
              self.preempted_reason
              or "Upstream tuner busy; deferring remaining validation"
            )
          if outcome == "scaled_down" and attempt == 0:
            continue
        break

      assert result is not None
      if not result.stream_fingerprint:
        result.stream_fingerprint = eff_fp
      if not result.checked_at:
        result.checked_at = datetime.now(timezone.utc).isoformat()
      self.rolled_back_sids.discard(sid)
      self._probe_cache[sid] = result
      if not fut.done():
        fut.set_result(result)
      return result
    except TunerPreemptedError as exc:
      self._probe_cache.pop(sid, None)
      if not fut.done():
        fut.set_exception(exc)
        _ = fut.exception()
      raise
    except Exception as exc:
      fallback = ProbeResult(
        stream_id=sid,
        url=self.build_stream_url(stream),
        ok=False,
        error=redact_url_secrets(
          f"Unexpected probe error: {exc}",
          secret=self._upstream_secret,
        ),
        checked_at=datetime.now(timezone.utc).isoformat(),
        stream_fingerprint=eff_fp,
      )
      self.rolled_back_sids.discard(sid)
      self._probe_cache[sid] = fallback
      if not fut.done():
        fut.set_result(fallback)
      return fallback
    except BaseException as exc:
      self._probe_cache.pop(sid, None)
      if not fut.done():
        fut.set_exception(exc)
        _ = fut.exception()
      raise
    finally:
      self._inflight.pop(sid, None)

  async def _execute_two_stage_probe(
    self,
    stream: XtreamStream,
    client: aiohttp.ClientSession,
    *,
    allow_audio_only: bool = False,
  ) -> ProbeResult:
    """Execute Stage-1 HTTP/HLS, Stage-2 ffprobe, and Stage-3 black checks."""
    url = self.build_stream_url(stream)
    allowed_origins = extract_explicit_private_origins(
      (self.config.xtream.server_url, url)
    )
    result = await self._stage1_http_check(
      stream.stream_id,
      url,
      client,
      allowed_private_origins=allowed_origins,
    )
    if not result.ok:
      return result

    if self.ffprobe_path:
      # Give max_connections=1 Xtream panels time to release Stage 1's tuner
      # slot
      if self._inter_probe_delay_sec > 0:
        await self._sleep_fn(self._inter_probe_delay_sec)
      await self._stage2_ffprobe_check(
        result,
        allow_audio_only=allow_audio_only,
        allowed_private_origins=allowed_origins,
      )

    if (
      result.ok
      and self.ffmpeg_path
      and self._detect_black_screen
      and not allow_audio_only
      and result.video_codec
    ):
      if self._inter_probe_delay_sec > 0:
        await self._sleep_fn(self._inter_probe_delay_sec)
      await self._stage3_black_screen_check(
        result,
        allowed_private_origins=allowed_origins,
      )

    return result

  async def _read_initial_stream_response(
    self,
    stream_id: int,
    url: str,
    client: aiohttp.ClientSession,
    *,
    checked_at: str,
    t0: float,
    min_bytes: int,
    _hls_depth: int,
    allowed_private_origins: frozenset[tuple[str, int]] = frozenset(),
  ) -> tuple[ProbeResult | None, int, str, str, bool, bytes]:
    try:
      async with open_upstream_url(
        client,
        url,
        allowed_private_origins=allowed_private_origins,
      ) as resp:
        latency_ms = (time.perf_counter() - t0) * 1000.0
        status = resp.status
        content_type = resp.headers.get("Content-Type", "")
        final_url = str(resp.url)

        if status not in (200, 206):
          return (
            ProbeResult(
              stream_id=stream_id,
              url=url,
              ok=False,
              http_status=status,
              content_type=content_type,
              latency_ms=latency_ms,
              error=f"HTTP {status}",
              checked_at=checked_at,
            ),
            status,
            content_type,
            final_url,
            False,
            b"",
          )

        path_lower = final_url.split("?", 1)[0].lower()
        # Reject Xtream panel offline placeholder / dummy loop redirects.
        if _hls_depth == 0 and (
          is_offline_placeholder_url(final_url)
          or (
            not path_lower.endswith(".m3u8")
            and resp.headers.get("Last-Modified") is not None
            and resp.headers.get("ETag") is not None
            and resp.headers.get("Content-Length") is not None
          )
        ):
          return (
            ProbeResult(
              stream_id=stream_id,
              url=url,
              ok=False,
              http_status=status,
              content_type=content_type,
              latency_ms=latency_ms,
              error=redact_url_secrets(
                f"Redirected to static offline placeholder ({final_url})",
                secret=self._upstream_secret,
              ),
              checked_at=checked_at,
            ),
            status,
            content_type,
            final_url,
            False,
            b"",
          )

        is_hls_hint = "mpegurl" in content_type.lower() or path_lower.endswith(
          ".m3u8"
        )
        buf = bytearray()
        read_limit = (
          65536 if is_hls_hint else max(min_bytes, TS_PACKET_SIZE * 4)
        )

        async def _read_initial() -> None:
          async for chunk in resp.content.iter_chunked(4096):
            if chunk:
              buf.extend(chunk)
              if len(buf) >= read_limit:
                break

        await asyncio.wait_for(_read_initial(), timeout=self._http_timeout_sec)
        return (None, status, content_type, final_url, is_hls_hint, bytes(buf))
    except UpstreamTargetBlockedError as exc:
      return (
        ProbeResult(
          stream_id=stream_id,
          url=url,
          ok=False,
          latency_ms=(time.perf_counter() - t0) * 1000.0,
          error=f"Blocked upstream redirect/target: {exc}",
          checked_at=checked_at,
        ),
        0,
        "",
        url,
        False,
        b"",
      )
    except asyncio.TimeoutError:
      return (
        ProbeResult(
          stream_id=stream_id,
          url=url,
          ok=False,
          latency_ms=(time.perf_counter() - t0) * 1000.0,
          error="Stream read timed out",
          checked_at=checked_at,
        ),
        0,
        "",
        url,
        False,
        b"",
      )
    except aiohttp.ClientError as exc:
      return (
        ProbeResult(
          stream_id=stream_id,
          url=url,
          ok=False,
          latency_ms=(time.perf_counter() - t0) * 1000.0,
          error=redact_url_secrets(
            f"HTTP error: {exc}",
            secret=self._upstream_secret,
          ),
          checked_at=checked_at,
        ),
        0,
        "",
        url,
        False,
        b"",
      )

  async def _classify_stage1_hls(
    self,
    stream_id: int,
    url: str,
    client: aiohttp.ClientSession,
    *,
    status: int,
    content_type: str,
    final_url: str,
    data: bytes,
    latency_ms: float,
    checked_at: str,
    _hls_depth: int,
    allowed_private_origins: frozenset[tuple[str, int]] = frozenset(),
  ) -> ProbeResult:
    manifest_text = data.decode("utf-8", errors="replace")
    if "#EXTM3U" not in manifest_text:
      return ProbeResult(
        stream_id=stream_id,
        url=url,
        ok=False,
        http_status=status,
        content_type=content_type,
        bytes_read=len(data),
        latency_ms=latency_ms,
        is_hls=True,
        error="Invalid HLS manifest (missing #EXTM3U)",
        checked_at=checked_at,
      )

    child_uri, _ = _extract_first_hls_uri(manifest_text)
    if not child_uri:
      return ProbeResult(
        stream_id=stream_id,
        url=url,
        ok=False,
        http_status=status,
        content_type=content_type,
        bytes_read=len(data),
        latency_ms=latency_ms,
        is_hls=True,
        error="Empty HLS manifest (no variant or segment URIs)",
        checked_at=checked_at,
      )

    if _hls_depth >= 2:
      return ProbeResult(
        stream_id=stream_id,
        url=url,
        ok=True,
        http_status=status,
        content_type=content_type,
        bytes_read=len(data),
        latency_ms=latency_ms,
        is_hls=True,
        checked_at=checked_at,
      )

    resolved_child = urljoin(final_url, child_uri)
    seg_probe = await self._stage1_http_check(
      stream_id,
      resolved_child,
      client,
      _hls_depth=_hls_depth + 1,
      allowed_private_origins=allowed_private_origins,
    )
    seg_probe.url = url
    seg_probe.is_hls = True
    seg_probe.latency_ms = latency_ms + seg_probe.latency_ms
    return seg_probe

  async def _stage1_http_check(
    self,
    stream_id: int,
    url: str,
    client: aiohttp.ClientSession,
    *,
    _hls_depth: int = 0,
    allowed_private_origins: frozenset[tuple[str, int]] | None = None,
  ) -> ProbeResult:
    checked_at = datetime.now(timezone.utc).isoformat()
    t0 = time.perf_counter()
    min_bytes = self._min_bytes_to_read
    eff_origins = (
      allowed_private_origins
      if allowed_private_origins is not None
      else extract_explicit_private_origins(
        (self.config.xtream.server_url, url)
      )
    )

    (
      early,
      status,
      content_type,
      final_url,
      is_hls_hint,
      data,
    ) = await self._read_initial_stream_response(
      stream_id,
      url,
      client,
      checked_at=checked_at,
      t0=t0,
      min_bytes=min_bytes,
      _hls_depth=_hls_depth,
      allowed_private_origins=eff_origins,
    )
    if early is not None:
      return early

    latency_ms = (time.perf_counter() - t0) * 1000.0
    if not data:
      return ProbeResult(
        stream_id=stream_id,
        url=url,
        ok=False,
        http_status=status,
        content_type=content_type,
        latency_ms=latency_ms,
        error="Empty stream response (0 bytes)",
        checked_at=checked_at,
      )

    if is_hls_hint or data.lstrip().startswith(b"#EXTM3U"):
      return await self._classify_stage1_hls(
        stream_id,
        url,
        client,
        status=status,
        content_type=content_type,
        final_url=final_url,
        data=data,
        latency_ms=latency_ms,
        checked_at=checked_at,
        _hls_depth=_hls_depth,
        allowed_private_origins=eff_origins,
      )

    if _looks_like_error_payload(data, content_type):
      return ProbeResult(
        stream_id=stream_id,
        url=url,
        ok=False,
        http_status=status,
        content_type=content_type,
        bytes_read=len(data),
        latency_ms=latency_ms,
        error=f"Non-media payload returned ({content_type or 'text/json'})",
        checked_at=checked_at,
      )

    ts_ok = has_mpegts_sync(data)
    container_ok = ts_ok or _looks_like_fmp4_or_flv(data)
    enough_bytes = len(data) >= min_bytes or (_hls_depth > 0 and container_ok)
    if not enough_bytes:
      return ProbeResult(
        stream_id=stream_id,
        url=url,
        ok=False,
        http_status=status,
        content_type=content_type,
        bytes_read=len(data),
        latency_ms=latency_ms,
        ts_sync_verified=ts_ok,
        error=f"Insufficient stream bytes ({len(data)} < {min_bytes})",
        checked_at=checked_at,
      )

    if not container_ok:
      return ProbeResult(
        stream_id=stream_id,
        url=url,
        ok=False,
        http_status=status,
        content_type=content_type,
        bytes_read=len(data),
        latency_ms=latency_ms,
        ts_sync_verified=False,
        error="Unrecognized media stream header (missing MPEG-TS 0x47 sync)",
        checked_at=checked_at,
      )

    return ProbeResult(
      stream_id=stream_id,
      url=url,
      ok=True,
      http_status=status,
      content_type=content_type,
      bytes_read=len(data),
      latency_ms=latency_ms,
      is_hls=_hls_depth > 0,
      ts_sync_verified=ts_ok,
      checked_at=checked_at,
    )

  async def _stage2_ffprobe_check(
    self,
    probe: ProbeResult,
    *,
    allow_audio_only: bool = False,
    allowed_private_origins: frozenset[tuple[str, int]] | None = None,
  ) -> None:
    assert self.ffprobe_path is not None
    eff_origins = (
      allowed_private_origins
      if allowed_private_origins is not None
      else extract_explicit_private_origins((self.config.xtream.server_url,))
    )
    try:
      validate_upstream_url(
        probe.url,
        allowed_private_origins=eff_origins,
      )
    except UpstreamTargetBlockedError as exc:
      probe.ffprobe_checked = True
      probe.ok = False
      probe.error = f"Blocked upstream URL: {exc}"
      return
    cmd = [
      self.ffprobe_path,
      "-v",
      "error",
      "-print_format",
      "json",
      "-show_streams",
      "-analyzeduration",
      "3000000",
      "-probesize",
      "2000000",
      "-protocol_whitelist",
      FFMPEG_PROTOCOL_WHITELIST,
      "-user_agent",
      STREAM_USER_AGENT,
      "-i",
      probe.url,
    ]

    proc: asyncio.subprocess.Process | None = None
    try:
      proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
      )
      stdout, stderr = await asyncio.wait_for(
        proc.communicate(),
        timeout=self._ffprobe_timeout_sec,
      )
    except asyncio.TimeoutError:
      if proc is not None and proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
          proc.kill()
        await proc.wait()
      probe.ffprobe_checked = True
      probe.ok = False
      probe.error = "ffprobe timed out"
      return
    except asyncio.CancelledError:
      if proc is not None and proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
          proc.kill()
        await proc.wait()
      raise
    except OSError as exc:
      logger.warning(
        "Failed to execute ffprobe (%s); keeping Stage 1 result.", exc
      )
      return

    probe.ffprobe_checked = True
    if proc.returncode != 0:
      err_msg = stderr.decode("utf-8", errors="replace").strip().splitlines()
      short_err = err_msg[-1] if err_msg else f"exit code {proc.returncode}"
      probe.ok = False
      probe.error = redact_url_secrets(
        f"ffprobe failed: {short_err}",
        secret=self._upstream_secret,
      )
      return

    try:
      payload = json.loads(stdout.decode("utf-8", errors="replace") or "{}")
    except ValueError:
      probe.ok = False
      probe.error = "ffprobe returned invalid JSON"
      return

    streams = payload.get("streams") or []
    video = next(
      (
        s
        for s in streams
        if isinstance(s, Mapping) and s.get("codec_type") == "video"
      ),
      None,
    )
    audio_streams = [
      s
      for s in streams
      if isinstance(s, Mapping) and s.get("codec_type") == "audio"
    ]

    if video:
      probe.video_codec = (
        str(video["codec_name"]) if video.get("codec_name") else None
      )
      if video.get("width"):
        probe.width = int(video["width"])
      if video.get("height"):
        probe.height = int(video["height"])
      probe.fps = _parse_fps(video.get("avg_frame_rate")) or _parse_fps(
        video.get("r_frame_rate")
      )
    if audio_streams:
      first_codec = audio_streams[0].get("codec_name")
      probe.audio_codec = str(first_codec) if first_codec else None
      seen_langs: list[str] = []
      for a_stream in audio_streams:
        tags = a_stream.get("tags")
        if isinstance(tags, Mapping):
          raw_tag_lang: str | None = None
          for k, v in tags.items():
            if str(k).lower() == "language" and v:
              raw_tag_lang = str(v)
              break
          norm_lang = normalize_audio_language_code(raw_tag_lang)
          if norm_lang and norm_lang not in seen_langs:
            seen_langs.append(norm_lang)
      probe.audio_languages = seen_langs

    if not probe.video_codec and not (allow_audio_only and probe.audio_codec):
      probe.ok = False
      probe.error = "ffprobe found no decodable video stream"

  async def _stage3_black_screen_check(
    self,
    probe: ProbeResult,
    *,
    allowed_private_origins: frozenset[tuple[str, int]] | None = None,
  ) -> None:
    """Decode a short video sample via `ffmpeg` and reject black feeds."""
    assert self.ffmpeg_path is not None
    eff_origins = (
      allowed_private_origins
      if allowed_private_origins is not None
      else extract_explicit_private_origins((self.config.xtream.server_url,))
    )
    try:
      validate_upstream_url(
        probe.url,
        allowed_private_origins=eff_origins,
      )
    except UpstreamTargetBlockedError as exc:
      probe.ok = False
      probe.error = f"Blocked upstream URL: {exc}"
      return
    sample_sec = max(0.5, float(self._black_sample_sec))
    min_black_dur = round(sample_sec * 0.85, 2)
    cmd = [
      self.ffmpeg_path,
      "-hide_banner",
      "-nostats",
      "-loglevel",
      "info",
      "-protocol_whitelist",
      FFMPEG_PROTOCOL_WHITELIST,
      "-user_agent",
      STREAM_USER_AGENT,
      "-t",
      f"{sample_sec:.2f}",
      "-i",
      probe.url,
      "-an",
      "-sn",
      "-dn",
      "-vf",
      f"blackdetect=d={min_black_dur:.2f}:pix_th=0.05:pic_th=0.98",
      "-f",
      "null",
      "-",
    ]

    proc: asyncio.subprocess.Process | None = None
    try:
      proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
      )
      _stdout, stderr = await asyncio.wait_for(
        proc.communicate(),
        timeout=self._ffprobe_timeout_sec,
      )
    except asyncio.TimeoutError:
      if proc is not None and proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
          proc.kill()
        await proc.wait()
      logger.warning(
        "ffmpeg blackdetect timed out on stream #%s; keeping Stage 2 result.",
        probe.stream_id,
      )
      return
    except asyncio.CancelledError:
      if proc is not None and proc.returncode is None:
        with contextlib.suppress(ProcessLookupError):
          proc.kill()
        await proc.wait()
      raise
    except OSError as exc:
      logger.warning(
        "Failed to execute ffmpeg blackdetect (%s); keeping Stage 2 result.",
        exc,
      )
      return

    stderr_text = stderr.decode("utf-8", errors="replace")
    total_black = parse_blackdetect_duration(stderr_text)
    if total_black >= sample_sec * 0.85:
      probe.black_screen = True
      probe.ok = False
      probe.error = f"Black screen stream detected ({total_black:.2f}s/{sample_sec:.2f}s black)"

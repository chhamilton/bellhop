"""Dynamic Schedules Direct & XMLTV EPG refresher backed by SQLite.

Fetches multi-day Schedules Direct (`20141201`) and passthrough XMLTV guide data
in the background, reconciles non-overlapping per-slot schedules, and commits
them to `cache/epg.sqlite3` without retaining schedule objects in
Python heap memory.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sqlite3
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

import aiohttp

from bellhop.common.api_contracts import EpgStatusDict as EpgStatusDict
from bellhop.common.export_bundle import (
  build_epg_chains_from_pairs,
  build_epg_lookup_from_pairs,
)
from bellhop.common.file_utils import ensure_private_dir
from bellhop.common.http_utils import (
  ClientSessionFactory,
  default_session_factory,
  extract_explicit_private_origins,
  open_upstream_url,
  redact_url_secrets,
)
from bellhop.epg.constants import (
  EPG_MIN_FUTURE_COVERAGE_SEC,
  EPG_STALE_ENTRY_GRACE_SEC,
  MAX_XMLTV_DOWNLOAD_BYTES,
)
from bellhop.epg.db import DEFAULT_EPG_DB_FILE, EpgDatabase
from bellhop.epg.models import (
  DEFAULT_LINEUP_KEY,
  GuideSnapshotProto,
  GuideStoreProto,
  MultiGuideStoreProto,
  ProgramItem,
  channel_storage_id,
  compute_multi_guide_fingerprint,
)
from bellhop.epg.sd_epg import (
  SchedulesDirectEpgClient,
  SchedulesDirectEpgConfig,
  SdMultiFetchSummary,
)
from bellhop.epg.xmltv import (
  DEFAULT_EPG_USER_AGENT,
  parse_xmltv_for_channels,
)

__all__ = [
  "DEFAULT_EPG_USER_AGENT",
  "STALE_ENTRY_GRACE_SEC",
  "EpgRefreshConfig",
  "EpgRefreshOutcomeCallback",
  "EpgRefreshService",
  "EpgRefreshStatus",
  "parse_xmltv_for_channels",
]

EpgRefreshOutcomeCallback = Callable[
  [bool, str | None, int, EpgStatusDict], Awaitable[None]
]

logger = logging.getLogger("bellhop.epg")

STALE_ENTRY_GRACE_SEC = EPG_STALE_ENTRY_GRACE_SEC


def _format_safe_error(exc: Exception) -> str:
  raw = str(exc).strip()
  msg = f"{type(exc).__name__}: {raw}" if raw else type(exc).__name__
  return redact_url_secrets(msg)


@dataclass(slots=True)
class EpgRefreshStatus:
  """Structured runtime EPG refresh state and schedule coverage summary."""

  enabled: bool
  configured: bool
  refreshing: bool
  state: str
  last_updated: float | None = None
  last_attempt: float | None = None
  last_reason: str = ""
  last_error: str | None = None
  program_count: int = 0
  active_program_count: int = 0
  channels_with_epg: int = 0
  max_stop_timestamp: int = 0
  refresh_hours: float | None = None

  @classmethod
  def disabled(cls) -> EpgRefreshStatus:
    """Return a disabled EPG status record when no refresher is configured."""
    return cls(
      enabled=False,
      configured=False,
      refreshing=False,
      state="disabled",
    )

  def to_dict(self) -> EpgStatusDict:
    return {
      "enabled": self.enabled,
      "configured": self.configured,
      "refreshing": self.refreshing,
      "state": self.state,
      "last_updated": self.last_updated,
      "last_attempt": self.last_attempt,
      "last_reason": self.last_reason,
      "last_error": self.last_error,
      "program_count": self.program_count,
      "active_program_count": self.active_program_count,
      "channels_with_epg": self.channels_with_epg,
      "max_stop_timestamp": self.max_stop_timestamp,
      "refresh_hours": self.refresh_hours,
    }


@dataclass(slots=True)
class EpgRefreshConfig:
  """Configuration for background and on-demand SQLite EPG caching."""

  enabled: bool = True
  refresh_hours: float = 6.0
  request_timeout_sec: float = 90.0
  xmltv_url: str = ""
  xmltv_url_provider: Callable[[], str] | None = None
  xmltv_file: Path | None = None
  cache_file: Path = DEFAULT_EPG_DB_FILE
  check_interval_sec: float = 900.0
  min_future_coverage_sec: float = EPG_MIN_FUTURE_COVERAGE_SEC
  min_retry_sec: float = 300.0
  max_per_channel: int = 120
  max_xmltv_bytes: int = MAX_XMLTV_DOWNLOAD_BYTES
  sd_epg: SchedulesDirectEpgConfig | None = None


class EpgRefreshService:
  """Dynamically fetches Schedules Direct & XMLTV EPG into `epg.sqlite3`."""

  def __init__(
    self,
    store: GuideStoreProto,
    config: EpgRefreshConfig,
    *,
    session_factory: ClientSessionFactory | None = None,
    clock: Callable[[], float] = time.time,
    on_refresh_outcome: EpgRefreshOutcomeCallback | None = None,
  ) -> None:
    self.store = store
    self.config = config
    self._clock = clock
    self._on_refresh_outcome = on_refresh_outcome
    self._consecutive_failures: int = 0
    self._session_factory: ClientSessionFactory = (
      session_factory or default_session_factory
    )
    self.db = EpgDatabase(config.cache_file)
    self._sd_client: SchedulesDirectEpgClient | None = (
      SchedulesDirectEpgClient(
        config.sd_epg,
        db=self.db,
        session_factory=self._session_factory,
        clock=self._clock,
      )
      if (config.sd_epg is not None and config.sd_epg.enabled)
      else None
    )
    self._client: aiohttp.ClientSession | None = None
    self._task: asyncio.Task[None] | None = None
    self._stop_event = asyncio.Event()
    self._refresh_lock = asyncio.Lock()
    self._sync_lock = threading.Lock()
    self._in_flight: asyncio.Task[EpgStatusDict] | None = None

    self._refreshing: bool = False
    self._state: str = "idle" if config.enabled else "disabled"
    self._last_updated: float | None = None
    self._last_attempt: float | None = None
    self._last_reason: str = ""
    self._last_error: str | None = None
    self._covered_channel_ids: frozenset[str] = frozenset()
    self._covered_guide_fingerprint: str = ""
    self._seen_db_mtime_ns: int = -1

  def _cached_snapshots_if_ready(
    self,
  ) -> Mapping[str, GuideSnapshotProto] | None:
    cached_fn = getattr(self.store, "cached_snapshots", None)
    if callable(cached_fn):
      snaps = cached_fn()
      if isinstance(snaps, Mapping) and snaps:
        return snaps
    return None

  def _load_snapshots(self) -> dict[str, GuideSnapshotProto]:
    if isinstance(self.store, MultiGuideStoreProto):
      snaps = dict(self.store.get_all_snapshots())
      if snaps:
        return snaps
    return {DEFAULT_LINEUP_KEY: self.store.get_snapshot()}

  def _resolve_effective_xmltv_url(
    self, snaps: Mapping[str, GuideSnapshotProto] | None = None
  ) -> str:
    target_snaps = (
      snaps if snaps is not None else self._cached_snapshots_if_ready()
    )
    if target_snaps is not None:
      for snap in target_snaps.values():
        if snap.xmltv_url:
          return snap.xmltv_url
    elif snaps is None:
      try:
        for snap in self._load_snapshots().values():
          if snap.xmltv_url:
            return snap.xmltv_url
      except (OSError, ValueError) as exc:
        logger.debug("Could not read XMLTV URL from snapshot: %s", exc)
    if self.config.xmltv_url_provider is not None:
      return self.config.xmltv_url_provider().strip()
    return self.config.xmltv_url

  @property
  def sd_enabled(self) -> bool:
    """Return `True` when Schedules Direct JSON EPG is configured and active."""
    return self._sd_client is not None and self._sd_client.enabled

  def current_epoch(self) -> int:
    """Return current integer UNIX timestamp from the configured clock."""
    return int(self._clock())

  @property
  def is_configured(self) -> bool:
    if self.sd_enabled or self.config.xmltv_file is not None:
      return True
    if self.config.xmltv_url:
      return True
    if (
      self.config.xmltv_url_provider is not None
      and self.config.xmltv_url_provider().strip()
    ):
      return True
    return bool(self._resolve_effective_xmltv_url())

  def _current_db_mtime_ns(self) -> int:
    best = -1
    for suffix in ("", "-wal"):
      cand = Path(f"{self.db.db_path}{suffix}")
      with contextlib.suppress(OSError):
        best = max(best, cand.stat().st_mtime_ns)
    return best

  def _apply_meta_dict(
    self, meta: Mapping[str, str], *, fallback_mtime: float = 0.0
  ) -> None:
    fetched_at_raw = meta.get("fetched_at", "")
    try:
      fetched_at = float(fetched_at_raw) if fetched_at_raw else 0.0
    except ValueError:
      fetched_at = 0.0
    if fetched_at <= 0.0:
      fetched_at = fallback_mtime

    covered_ids: set[str] = set()
    raw_cov_json = meta.get("covered_channel_ids", "")
    if raw_cov_json:
      with contextlib.suppress(ValueError, TypeError):
        parsed_cov = json.loads(raw_cov_json)
        if isinstance(parsed_cov, list):
          covered_ids = {
            str(cid).strip().lower() for cid in parsed_cov if str(cid).strip()
          }

    self._covered_channel_ids = frozenset(covered_ids)
    self._covered_guide_fingerprint = meta.get("guide_fingerprint", "").strip()
    if fetched_at > 0.0:
      self._last_updated = fetched_at

  def sync_external_if_needed(self, now_ts: int) -> None:
    """Refresh cached coverage and detect external DB writes in worker."""
    if not self.db.db_path.is_file():
      return
    with self._sync_lock:
      cur_mtime = self._current_db_mtime_ns()
      if cur_mtime != self._seen_db_mtime_ns and not self._refreshing:
        cov = self.db.coverage_stats(now_ts=now_ts)
        meta: Mapping[str, str] = {}
        if cov.total_programs > 0:
          meta = self.db.get_meta()
        self._seen_db_mtime_ns = cur_mtime
        if cov.total_programs > 0:
          self._apply_meta_dict(meta)
          self.store.touch_epg_revision()
          if self._state == "idle":
            self._state = "ok"

  def _sync_disk_state(self, now_ts: int) -> None:
    """Recompute active coverage and sync external DB writes.

    Runs periodically on the worker thread.
    """
    if not self.db.db_path.is_file():
      return
    with self._sync_lock:
      cur_mtime = self._current_db_mtime_ns()
      cov = self.db.coverage_stats(now_ts=now_ts)
      changed = cur_mtime != self._seen_db_mtime_ns and not self._refreshing
      meta = self.db.get_meta() if (changed and cov.total_programs > 0) else {}
      if changed:
        self._seen_db_mtime_ns = cur_mtime
        if cov.total_programs > 0:
          self._apply_meta_dict(meta)
          self.store.touch_epg_revision()
          if self._state == "idle":
            self._state = "ok"

  def hydrate_from_cache(self, *, now_ts: int | None = None) -> int:
    """Validate and prune the persistent SQLite EPG database on startup."""
    cache_path = self.db.db_path
    if not cache_path.is_file():
      self.db.coverage_stats(now_ts=now_ts)
      return 0
    try:
      with cache_path.open("rb") as fh:
        header = fh.read(16)
      if header != b"SQLite format 3\x00":
        logger.warning("Ignoring non-SQLite EPG cache file at %s.", cache_path)
        return 0
    except OSError as exc:
      logger.warning("Ignoring unreadable EPG cache %s: %s", cache_path, exc)
      return 0

    try:
      self.db.ensure_initialized()
      ref_now = int(self._clock()) if now_ts is None else now_ts
      stale_cutoff = ref_now - STALE_ENTRY_GRACE_SEC
      evicted_count, remaining = self.db.prune_stale_airings(
        stale_cutoff_ts=stale_cutoff
      )
      if remaining == 0:
        if not self.db.has_sd_cache():
          self.db.delete_database()
        self._seen_db_mtime_ns = self._current_db_mtime_ns()
        if evicted_count > 0:
          logger.info(
            "Evicted %d stale EPG listings from %s (guide airings empty; will refresh).",
            evicted_count,
            cache_path,
          )
        return 0

      meta = self.db.get_meta()
      self._apply_meta_dict(meta, fallback_mtime=cache_path.stat().st_mtime)
      if not self._covered_guide_fingerprint:
        with contextlib.suppress(OSError, ValueError):
          self._covered_guide_fingerprint = compute_multi_guide_fingerprint(
            self._load_snapshots()
          )
      self.store.touch_epg_revision()
      if self._state == "idle":
        self._state = "ok"

      cov = self.db.coverage_stats(now_ts=ref_now)
      self._seen_db_mtime_ns = self._current_db_mtime_ns()
      logger.info(
        "Hydrated %d SQLite EPG listings across %d channels from %s%s.",
        remaining,
        cov.channels_with_epg,
        cache_path,
        f" (evicted {evicted_count} stale)" if evicted_count > 0 else "",
      )
      return remaining
    except (OSError, sqlite3.Error, ValueError) as exc:
      logger.warning("Ignoring unreadable EPG database %s: %s", cache_path, exc)
      return 0

  def status_dict(self, *, now_ts: int | None = None) -> EpgStatusDict:
    effective_now = int(self._clock()) if now_ts is None else now_ts
    cov = self.db.cached_coverage_stats(now_ts=effective_now)
    return EpgRefreshStatus(
      enabled=self.config.enabled,
      configured=self.is_configured,
      refreshing=self._refreshing,
      state="refreshing" if self._refreshing else self._state,
      last_updated=self._last_updated,
      last_attempt=self._last_attempt,
      last_reason=self._last_reason,
      last_error=self._last_error,
      program_count=cov.total_programs,
      active_program_count=cov.active_programs,
      channels_with_epg=cov.channels_with_epg,
      max_stop_timestamp=cov.max_stop_timestamp,
      refresh_hours=self.config.refresh_hours,
    ).to_dict()

  def needs_refresh(
    self,
    *,
    now_ts: int | None = None,
    snaps: Mapping[str, GuideSnapshotProto] | None = None,
  ) -> tuple[bool, str]:
    if not self.config.enabled:
      return False, "disabled"
    if not self.is_configured:
      return False, "unconfigured"

    now = int(self._clock()) if now_ts is None else now_ts
    self.sync_external_if_needed(now)
    try:
      eff_snaps = snaps if snaps is not None else self._load_snapshots()
    except (OSError, ValueError) as exc:
      logger.warning("Failed to load lineup snapshot for EPG check: %s", exc)
      return False, "no_snapshot"

    cov = self.db.cached_coverage_stats(now_ts=now)
    active_progs = cov.active_programs
    max_stop_ts = cov.max_stop_timestamp
    current_epg_ids = frozenset(
      cid.strip().lower()
      for snap in eff_snaps.values()
      for cid in snap.build_epg_channel_lookup().values()
      if cid.strip()
    )
    cur_fp = compute_multi_guide_fingerprint(eff_snaps)
    lineup_changed = bool(
      (current_epg_ids or any(snap.channels for snap in eff_snaps.values()))
      and self._last_updated is not None
      and (
        (
          bool(self._covered_guide_fingerprint)
          and cur_fp != self._covered_guide_fingerprint
        )
        or bool(current_epg_ids - self._covered_channel_ids)
      )
    )

    if self.config.xmltv_file is not None and not self.sd_enabled:
      if not self.config.xmltv_file.is_file():
        return False, "xmltv_file_missing"
      if active_progs == 0:
        return True, "no_active_programs"
      if lineup_changed:
        return True, "lineup_changed"
      if (
        self._last_updated is None
        or self.config.xmltv_file.stat().st_mtime > self._last_updated
      ):
        return True, "xmltv_file_updated"
      return False, "fresh"

    if (
      self.config.xmltv_file is not None
      and self.config.xmltv_file.is_file()
      and self._last_updated is not None
      and self.config.xmltv_file.stat().st_mtime > self._last_updated
    ):
      return True, "xmltv_file_updated"

    ttl_sec = max(60.0, self.config.refresh_hours * 3600.0)
    if active_progs == 0:
      return True, "no_active_programs"
    if lineup_changed:
      return True, "lineup_changed"
    if max_stop_ts > 0 and max_stop_ts < (
      now + int(self.config.min_future_coverage_sec)
    ):
      return True, "low_coverage"
    if self._last_updated is None:
      return True, "cache_missing"
    if (now - self._last_updated) >= ttl_sec:
      return True, "ttl_expired"
    return False, "fresh"

  def trigger_background_if_needed(
    self, *, reason_prefix: str = "on_demand"
  ) -> bool:
    """Kick off a background refresh non-blockingly if EPG is stale."""
    if not self.config.enabled:
      return False
    if self._in_flight is not None and not self._in_flight.done():
      return False
    cached_snaps = self._cached_snapshots_if_ready()
    if cached_snaps is not None:
      if not self.is_configured:
        return False
      should_refresh, reason = self.needs_refresh(snaps=cached_snaps)
    else:
      if (
        not self.sd_enabled
        and self.config.xmltv_file is None
        and not self.config.xmltv_url
        and (
          self.config.xmltv_url_provider is None
          or not self.config.xmltv_url_provider().strip()
        )
      ):
        return False
      now = int(self._clock())
      cov = self.db.cached_coverage_stats(now_ts=now)
      ttl_sec = max(60.0, self.config.refresh_hours * 3600.0)
      if cov.active_programs == 0:
        should_refresh, reason = True, "no_active_programs"
      elif cov.max_stop_timestamp > 0 and cov.max_stop_timestamp < (
        now + int(self.config.min_future_coverage_sec)
      ):
        should_refresh, reason = True, "low_coverage"
      elif self._last_updated is None:
        should_refresh, reason = True, "cache_missing"
      elif (now - self._last_updated) >= ttl_sec:
        should_refresh, reason = True, "ttl_expired"
      else:
        should_refresh, reason = False, "fresh"
    if not should_refresh:
      return False
    bypass_retry_backoff = reason == "lineup_changed" and self._state != "error"
    if (
      not bypass_retry_backoff
      and self._last_attempt is not None
      and (self._clock() - self._last_attempt) < self.config.min_retry_sec
    ):
      return False

    task = asyncio.create_task(
      self._execute_refresh(reason=f"{reason_prefix}:{reason}"),
      name="bellhop-epg-ondemand",
    )
    self._in_flight = task

    def _clear_done(done_task: asyncio.Task[EpgStatusDict]) -> None:
      if self._in_flight is done_task:
        self._in_flight = None

    task.add_done_callback(_clear_done)
    return True

  def _new_session(self) -> aiohttp.ClientSession:
    return self._session_factory(
      timeout=aiohttp.ClientTimeout(
        total=max(30.0, self.config.request_timeout_sec),
        connect=15.0,
        sock_read=max(30.0, self.config.request_timeout_sec),
      ),
      headers={"User-Agent": DEFAULT_EPG_USER_AGENT},
    )

  async def start(self) -> None:
    if self._client is None:
      self._client = self._new_session()
    if self._last_updated is None:
      await asyncio.to_thread(self.hydrate_from_cache)
    if not self.config.enabled:
      self._state = "disabled"
      return
    if self._task is None or self._task.done():
      self._stop_event.clear()
      self._task = asyncio.create_task(
        self._run_loop(), name="bellhop-epg-refresher"
      )

  async def stop(self) -> None:
    self._stop_event.set()
    if self._task is not None and not self._task.done():
      self._task.cancel()
      with contextlib.suppress(asyncio.CancelledError):
        await self._task
    self._task = None
    if self._in_flight is not None and not self._in_flight.done():
      self._in_flight.cancel()
      with contextlib.suppress(asyncio.CancelledError):
        await self._in_flight
    self._in_flight = None
    if self._client is not None:
      await self._client.close()
      self._client = None
    self.db.close()

  async def refresh_now(
    self, *, force: bool = True, reason: str = "manual"
  ) -> EpgStatusDict:
    """Run or join an EPG refresh immediately and return status payload."""
    if not self.is_configured:
      self._state = "error"
      self._last_error = (
        "No upstream XMLTV passthrough URL configured "
        "(check generated playlist or credentials.yaml)."
      )
      return self.status_dict()

    if self._in_flight is not None and not self._in_flight.done():
      return await asyncio.shield(self._in_flight)

    if not force:
      should_refresh, _ = self.needs_refresh()
      if not should_refresh:
        return self.status_dict()

    task = asyncio.create_task(
      self._execute_refresh(reason=reason),
      name="bellhop-epg-refresh-once",
    )
    self._in_flight = task
    try:
      return await asyncio.shield(task)
    finally:
      if self._in_flight is task:
        self._in_flight = None

  async def _run_loop(self) -> None:
    while not self._stop_event.is_set():
      try:
        await asyncio.to_thread(self._sync_disk_state, int(self._clock()))
        should_refresh, reason = self.needs_refresh()
        if should_refresh:
          now = self._clock()
          bypass_retry = reason == "lineup_changed" and self._state != "error"
          if (
            bypass_retry
            or self._last_attempt is None
            or (now - self._last_attempt) >= self.config.min_retry_sec
          ):
            await self.refresh_now(force=True, reason=reason)
        elif self._state == "idle":
          self._state = "ok"
      except asyncio.CancelledError:
        raise
      except Exception as exc:
        logger.warning("Background EPG check error: %s", exc, exc_info=True)

      try:
        await asyncio.wait_for(
          self._stop_event.wait(),
          timeout=max(0.02, self.config.check_interval_sec),
        )
      except asyncio.TimeoutError:
        continue

  async def _fetch_sd_schedules(
    self,
    snaps: Mapping[str, GuideSnapshotProto],
    *,
    has_xmltv_source: bool,
  ) -> tuple[SdMultiFetchSummary | None, Exception | None]:
    """Fetch deduplicated primary Schedules Direct schedules when configured."""
    if self._sd_client is None or not self._sd_client.enabled:
      return None, None
    try:
      sd_summary = await self._sd_client.fetch_for_snapshots(
        snaps,
        now_ts=int(self._clock()),
        max_per_channel=self.config.max_per_channel,
      )
      return sd_summary, None
    except Exception as exc:
      if not has_xmltv_source:
        raise
      logger.warning(
        "Schedules Direct EPG failed (%s); falling back to XMLTV.",
        _format_safe_error(exc),
      )
      return None, exc

  async def _fetch_xmltv_schedules(
    self,
    *,
    effective_url: str,
    channel_id_map: dict[str, str],
    candidate_chains: dict[str, tuple[str, ...]],
    reason: str,
  ) -> dict[str, list[ProgramItem]]:
    """Fetch and stream-parse secondary/backfill XMLTV listings."""
    if self.config.xmltv_file is not None:
      xml_path = self.config.xmltv_file
      if not xml_path.is_file():
        raise FileNotFoundError(f"Configured XMLTV file not found: {xml_path}")
      return await asyncio.to_thread(
        parse_xmltv_for_channels,
        xml_path,
        channel_id_map,
        candidate_chains=candidate_chains,
        max_per_channel=self.config.max_per_channel,
        now_timestamp=int(self._clock()),
      )

    ensure_private_dir(self.db.db_path.parent)
    fd, tmp_name = tempfile.mkstemp(
      prefix="xmltv_fetch_",
      suffix=".xml",
      dir=str(self.db.db_path.parent),
    )
    tmp_xml_path = Path(tmp_name)
    try:
      logger.info(
        "Fetching live XMLTV guide from upstream passthrough (reason=%s)...",
        reason,
      )
      owns_client = self._client is None
      client = self._client if self._client is not None else self._new_session()
      max_bytes = max(1024, self.config.max_xmltv_bytes)
      try:
        allowed_origins = extract_explicit_private_origins((effective_url,))
        with open(fd, "wb") as out_fh:
          async with open_upstream_url(
            client,
            effective_url,
            allowed_private_origins=allowed_origins,
          ) as resp:
            resp.raise_for_status()
            if (
              resp.content_length is not None
              and resp.content_length > max_bytes
            ):
              raise ValueError(
                f"Upstream XMLTV Content-Length ({resp.content_length} bytes) "
                f"exceeds safety limit ({max_bytes} bytes)."
              )
            downloaded = 0
            async for chunk in resp.content.iter_chunked(65536):
              downloaded += len(chunk)
              if downloaded > max_bytes:
                raise ValueError(
                  f"Upstream XMLTV response exceeded {max_bytes} bytes."
                )
              await asyncio.to_thread(out_fh.write, chunk)
      finally:
        if owns_client:
          await client.close()

      return await asyncio.to_thread(
        parse_xmltv_for_channels,
        tmp_xml_path,
        channel_id_map,
        candidate_chains=candidate_chains,
        max_per_channel=self.config.max_per_channel,
        now_timestamp=int(self._clock()),
      )
    finally:
      with contextlib.suppress(OSError):
        tmp_xml_path.unlink(missing_ok=True)

  async def _merge_and_commit_schedules(
    self,
    *,
    snaps: Mapping[str, GuideSnapshotProto],
    sd_summary: SdMultiFetchSummary | None,
    xmltv_programs: dict[str, list[ProgramItem]],
    covered_ids: frozenset[str],
    guide_fp: str,
    effective_url: str,
  ) -> float:
    """Merge SD primary and XMLTV backfill into SQLite atomically."""
    now_epoch = self._clock()
    redacted_url = redact_url_secrets(effective_url) if effective_url else ""
    if sd_summary is not None and sd_summary.programs_by_channel_id:
      sd_by_cid = sd_summary.programs_by_channel_id
      merged_by_cid: dict[str, list[ProgramItem]] = dict(sd_by_cid)
      merged_by_id: dict[str, list[ProgramItem]] = dict(xmltv_programs)
      sd_claimed_ids: set[str] = set()
      covered_slots = 0
      total_slots = 0
      sd_slot_count = 0
      xmltv_backfilled = 0
      for lsnap in snaps.values():
        for ch in lsnap.channels:
          total_slots += 1
          cid = channel_storage_id(ch)
          if cid in sd_by_cid:
            sd_slot_count += 1
            covered_slots += 1
            if ch.epg_channel_id and ch.epg_channel_id not in sd_claimed_ids:
              merged_by_id[ch.epg_channel_id] = sd_by_cid[cid]
              sd_claimed_ids.add(ch.epg_channel_id)
          elif ch.epg_channel_id in xmltv_programs:
            covered_slots += 1
            xmltv_backfilled += 1
            if cid not in merged_by_cid:
              merged_by_cid[cid] = xmltv_programs[ch.epg_channel_id]

      total_loaded = await asyncio.to_thread(
        self.db.replace_guide_schedules,
        snapshots=snaps,
        programs_by_id=merged_by_id,
        programs_by_channel_id=merged_by_cid,
        fetched_at=now_epoch,
        covered_channel_ids=covered_ids,
        guide_fingerprint=guide_fp,
        xmltv_url_redacted=redacted_url,
      )
      self.store.touch_epg_revision(xmltv_url=effective_url)
      logger.info(
        "EPG guide refreshed (%d listings across %d/%d slots: %d Schedules Direct + %d XMLTV backfill; saved to %s).",
        total_loaded,
        covered_slots,
        total_slots,
        sd_slot_count,
        xmltv_backfilled,
        self.db.db_path,
      )
    else:
      total_loaded = await asyncio.to_thread(
        self.db.replace_guide_schedules,
        snapshots=snaps,
        programs_by_id=xmltv_programs,
        fetched_at=now_epoch,
        covered_channel_ids=covered_ids,
        guide_fingerprint=guide_fp,
        xmltv_url_redacted=redacted_url,
      )
      self.store.touch_epg_revision(xmltv_url=effective_url)
      logger.info(
        "EPG guide refreshed (%d listings across %d channels; saved to %s).",
        total_loaded,
        len(xmltv_programs),
        self.db.db_path,
      )
    return now_epoch

  async def _execute_refresh(self, *, reason: str) -> EpgStatusDict:
    async with self._refresh_lock:
      self._refreshing = True
      self._last_attempt = self._clock()
      self._last_reason = reason
      self._last_error = None
      succeeded = False
      err_message: str | None = None
      try:
        snaps = await asyncio.to_thread(self._load_snapshots)
        guide_fp = compute_multi_guide_fingerprint(snaps)
        channel_id_map: dict[str, str] = {}
        candidate_chains: dict[str, tuple[str, ...]] = {}
        total_slots = 0
        for lsnap in snaps.values():
          total_slots += len(lsnap.channels)
          for k, v in lsnap.build_epg_channel_lookup().items():
            channel_id_map.setdefault(k, v)
          for epg_id, chain in lsnap.build_epg_candidate_chains().items():
            existing = candidate_chains.get(epg_id)
            if existing is None:
              candidate_chains[epg_id] = chain
            else:
              merged_chain = list(dict.fromkeys((*existing, *chain)))
              candidate_chains[epg_id] = tuple(merged_chain)

        covered_ids = frozenset(
          cid.strip().lower() for cid in candidate_chains if cid.strip()
        )
        if not candidate_chains and total_slots == 0:
          with self._sync_lock:
            self._covered_channel_ids = covered_ids
            self._covered_guide_fingerprint = guide_fp
            self._state = "ok"
          return self.status_dict()

        effective_url = self._resolve_effective_xmltv_url(snaps)
        has_xmltv_source = self.config.xmltv_file is not None or bool(
          effective_url
        )

        sd_summary, sd_error = await self._fetch_sd_schedules(
          snaps, has_xmltv_source=has_xmltv_source
        )
        sd_cids = (
          set(sd_summary.programs_by_channel_id)
          if sd_summary is not None
          else set()
        )
        sd_has_data = bool(sd_cids)

        allow_synth = self.config.xmltv_file is not None or not sd_has_data
        uncovered_pairs: list[tuple[str, tuple[str, ...]]] = []
        for lsnap in snaps.values():
          for ch in lsnap.channels:
            if channel_storage_id(ch) in sd_cids:
              continue
            raw_aliases = tuple(
              a.strip()
              for a in ch.epg_aliases
              if a.strip()
              and (allow_synth or not a.strip().lower().startswith("bellhop."))
            )
            eff_epg = ch.epg_channel_id.strip()
            if not allow_synth and eff_epg.lower().startswith("bellhop."):
              if not raw_aliases:
                continue
              eff_epg = raw_aliases[0]
            if eff_epg:
              uncovered_pairs.append((eff_epg, raw_aliases))

        uncovered_chains = build_epg_chains_from_pairs(uncovered_pairs)
        uncovered_id_map = build_epg_lookup_from_pairs(uncovered_pairs)
        need_xmltv = (not sd_has_data) or bool(uncovered_chains)
        xmltv_programs: dict[str, list[ProgramItem]] = {}
        if need_xmltv and has_xmltv_source:
          target_id_map = uncovered_id_map if sd_has_data else channel_id_map
          target_chains = uncovered_chains if sd_has_data else candidate_chains
          if target_chains:
            try:
              xmltv_programs = await self._fetch_xmltv_schedules(
                effective_url=effective_url,
                channel_id_map=target_id_map,
                candidate_chains=target_chains,
                reason=reason,
              )
            except Exception as exc:
              if not sd_has_data:
                if sd_error is not None:
                  raise sd_error from exc
                raise
              logger.warning(
                "XMLTV backfill failed (%s); retaining %d Schedules Direct channels.",
                _format_safe_error(exc),
                len(sd_cids),
              )
        elif not sd_has_data and not has_xmltv_source:
          raise RuntimeError("No upstream XMLTV passthrough URL available.")

        now_epoch = await self._merge_and_commit_schedules(
          snaps=snaps,
          sd_summary=sd_summary,
          xmltv_programs=xmltv_programs,
          covered_ids=covered_ids,
          guide_fp=guide_fp,
          effective_url=effective_url,
        )

        db_mtime_ns = await asyncio.to_thread(self._current_db_mtime_ns)
        with self._sync_lock:
          self._seen_db_mtime_ns = db_mtime_ns
          self._covered_channel_ids = covered_ids
          self._covered_guide_fingerprint = guide_fp
          self._last_updated = now_epoch
          self._state = "ok"
        self._consecutive_failures = 0
        succeeded = True
      except asyncio.CancelledError:
        raise
      except Exception as exc:
        safe_err = _format_safe_error(exc)
        self._state = "error"
        self._last_error = safe_err
        self._consecutive_failures += 1
        err_message = safe_err
        logger.warning("EPG fetch failed (%s): %s", reason, safe_err)
      finally:
        self._refreshing = False

      status_snap = self.status_dict()
      consecutive = self._consecutive_failures

    cb = self._on_refresh_outcome
    if cb is not None:
      try:
        await cb(succeeded, err_message, consecutive, status_snap)
      except asyncio.CancelledError:
        raise
      except Exception as exc:
        logger.warning(
          "EPG refresh outcome callback error: %s", _format_safe_error(exc)
        )
    return status_snap

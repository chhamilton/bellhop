"""Cross-process upstream tuner usage tracking & reconciliation.

Coordinates three visibility tiers into a single atomic, eventually-consistent
view per upstream account (`tuner_key`) shared across all Bellhop processes
on the same host (`bellhop serve`, `bellhop run`, sibling containers):

1. Bellhop-tuned slots (`web_relay`, `validator`) with exact start/stop and
   heartbeat leases safe across PID namespaces.
2. Externally-tuned slots routed through Bellhop's Xtream `/live/...` redirect
   endpoints (`xtream_redirect`), recorded prior to issuing HTTP `302` with a
   bounded onset lease reconciled against upstream `active_cons` increments.
3. Upstream `player_api.php` `user_info` eventual consistency (`active_cons`,
   `max_connections`, `status`, `exp_date`), refreshed automatically only when
   staleness or onset/teardown windows require it.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import fcntl
import hashlib
import hmac
import json
import logging
import os
import secrets
import socket
import stat
import threading
import time
from collections.abc import (
  AsyncIterator,
  Awaitable,
  Callable,
  Iterator,
  Mapping,
  Sequence,
)
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Literal, TypeVar

from bellhop.common.accounts import (
  UserAccount,
  normalize_exp_date,
  normalize_upstream_host_key,
)
from bellhop.common.api_contracts import UpstreamSubscriptionDict
from bellhop.common.file_utils import (
  PRIVATE_FILE_MODE,
  ensure_private_dir,
  write_private_bytes,
)
from bellhop.common.text_utils import safe_float, safe_int

__all__ = [
  "BELLHOP_TUNER_STATE_ENV",
  "CHANNEL_SWITCH_INHERIT_SEC",
  "DEFAULT_BELLHOP_CLAIM_TTL_SEC",
  "DEFAULT_HOST_MIN_GAP_SEC",
  "DEFAULT_ONSET_SETTLE_SEC",
  "DEFAULT_REDIRECT_TTL_SEC",
  "DEFAULT_TEARDOWN_POLL_DELAYS_SEC",
  "DEFAULT_TEARDOWN_SETTLE_SEC",
  "DEFAULT_UPSTREAM_ERROR_TTL_SEC",
  "DEFAULT_UPSTREAM_TTL_SEC",
  "MAX_REDIRECT_CLAIMS_PER_KEY",
  "MAX_STATE_FILE_BYTES",
  "MAX_STORED_ENTRIES",
  "TUNER_USAGE_FILENAME",
  "TUNER_USAGE_SCHEMA_VERSION",
  "ClaimKind",
  "SharedTunerStore",
  "TunerClaim",
  "TunerUsageMetrics",
  "TunerUsageSnapshot",
  "TunerUsageTracker",
  "UpstreamTunerFetcher",
  "UpstreamTunerInfo",
  "UsagePurpose",
  "client_key_for",
  "default_instance_id",
  "summarize_tuner_usage",
  "tuner_key_for",
]

logger = logging.getLogger(__name__)

TUNER_USAGE_FILENAME = "tuner_usage.json"
BELLHOP_TUNER_STATE_ENV = "BELLHOP_TUNER_STATE_FILE"
TUNER_USAGE_SCHEMA_VERSION = 1

DEFAULT_UPSTREAM_TTL_SEC = 25.0
DEFAULT_UPSTREAM_ERROR_TTL_SEC = 30.0
DEFAULT_HOST_MIN_GAP_SEC = 0.25
DEFAULT_BELLHOP_CLAIM_TTL_SEC = 30.0
DEFAULT_REDIRECT_TTL_SEC = 20.0
DEFAULT_ONSET_SETTLE_SEC = 12.0
DEFAULT_TEARDOWN_POLL_DELAYS_SEC: tuple[float, ...] = (
  5.0,
  10.0,
  15.0,
  25.0,
  40.0,
)
DEFAULT_TEARDOWN_SETTLE_SEC = 15.0
CHANNEL_SWITCH_INHERIT_SEC = 3.0

MAX_STATE_FILE_BYTES = 1_048_576
MAX_STORED_ENTRIES = 256
MAX_REDIRECT_CLAIMS_PER_KEY = 32
_STAT_CACHE_GRACE_NS = 50_000_000

ClaimKind = Literal["web_relay", "validator", "xtream_redirect"]
UsagePurpose = Literal["status", "validation_preflight", "preemption_check"]
_T = TypeVar("_T")

UpstreamTunerFetcher = Callable[
  [str, UserAccount], Awaitable["UpstreamTunerInfo | None"]
]
SleepFn = Callable[[float], Awaitable[None]]


def default_instance_id() -> str:
  """Return a process-unique identifier safe across PID namespaces."""
  host = socket.gethostname()[:24] or "bellhop"
  return f"{host}:{os.getpid()}:{secrets.token_hex(4)}"


def tuner_key_for(server_url: str, upstream_username: str) -> str:
  """Return secret-free SHA-256 key identifying one upstream account."""
  norm = normalize_upstream_host_key(server_url)
  user = upstream_username.strip()
  if not norm or not user:
    return ""
  return hashlib.sha256(f"{norm}|{user}".encode()).hexdigest()[:16]


def client_key_for(
  client_ip: str, user_agent: str, *, salt: bytes | None = None
) -> str:
  """Return privacy-safe client fingerprint for deduplicating channel surfs."""
  payload = f"{client_ip.strip()}|{user_agent.strip()[:120]}".encode()
  if salt:
    return hmac.new(salt, payload, hashlib.sha256).hexdigest()[:12]
  return hashlib.sha256(payload).hexdigest()[:12]


def _parse_claim_kind(raw: object) -> ClaimKind | None:
  cleaned = str(raw or "").strip()
  if cleaned == "web_relay":
    return "web_relay"
  if cleaned == "validator":
    return "validator"
  if cleaned == "xtream_redirect":
    return "xtream_redirect"
  return None


@dataclass(slots=True)
class TunerClaim:
  """Active lease representing local Bellhop or redirected Xtream usage."""

  claim_id: str
  kind: ClaimKind
  instance_id: str
  account_id: str
  slots: int = 1
  reconciled_slots: int = 0
  created_at: float = 0.0
  updated_at: float = 0.0
  expires_at: float = 0.0
  session_token: str = ""

  def __post_init__(self) -> None:
    self.slots = max(1, int(self.slots))
    self.reconciled_slots = min(self.slots, max(0, int(self.reconciled_slots)))

  @property
  def is_bellhop(self) -> bool:
    return self.kind in {"web_relay", "validator"}

  @property
  def settled_slots(self) -> int:
    return min(self.slots, max(0, self.reconciled_slots))

  @property
  def pending_slots(self) -> int:
    return max(0, self.slots - self.settled_slots)

  def to_dict(self) -> dict[str, Any]:
    return asdict(self)

  @classmethod
  def from_dict(cls, raw: Mapping[str, Any]) -> TunerClaim | None:
    claim_id = str(raw.get("claim_id") or "").strip()
    kind = _parse_claim_kind(raw.get("kind"))
    if not claim_id or kind is None:
      return None
    return cls(
      claim_id=claim_id,
      kind=kind,
      instance_id=str(raw.get("instance_id") or ""),
      account_id=str(raw.get("account_id") or ""),
      slots=max(1, safe_int(raw.get("slots"), 1)),
      reconciled_slots=max(0, safe_int(raw.get("reconciled_slots"), 0)),
      created_at=safe_float(raw.get("created_at"), 0.0),
      updated_at=safe_float(raw.get("updated_at"), 0.0),
      expires_at=safe_float(raw.get("expires_at"), 0.0),
      session_token=str(raw.get("session_token") or ""),
    )


@dataclass(slots=True, frozen=True)
class UpstreamTunerInfo:
  """Secret-free upstream `player_api.php` `user_info` snapshot."""

  status: str = "Active"
  exp_date: str | None = None
  is_trial: bool = False
  active_connections: int = 0
  max_connections: int = 1
  allowed_output_formats: tuple[str, ...] = ("ts", "m3u8")
  fetched_at: float = 0.0

  def __post_init__(self) -> None:
    object.__setattr__(self, "status", self.status or "Active")
    object.__setattr__(
      self, "active_connections", max(0, int(self.active_connections))
    )
    object.__setattr__(
      self, "max_connections", max(1, int(self.max_connections))
    )
    object.__setattr__(
      self,
      "allowed_output_formats",
      tuple(self.allowed_output_formats) or ("ts", "m3u8"),
    )

  def to_dict(self) -> dict[str, Any]:
    data = asdict(self)
    data["allowed_output_formats"] = list(self.allowed_output_formats)
    return data

  @classmethod
  def from_dict(cls, raw: Mapping[str, Any]) -> UpstreamTunerInfo:
    raw_fmts = raw.get("allowed_output_formats")
    formats = (
      tuple(str(x).strip() for x in raw_fmts if str(x).strip())
      if isinstance(raw_fmts, list)
      else ()
    )
    return cls(
      status=str(raw.get("status") or "Active"),
      exp_date=normalize_exp_date(raw.get("exp_date")),
      is_trial=bool(raw.get("is_trial", False)),
      active_connections=safe_int(raw.get("active_connections"), 0),
      max_connections=safe_int(raw.get("max_connections"), 1),
      allowed_output_formats=formats or ("ts", "m3u8"),
      fetched_at=safe_float(raw.get("fetched_at"), 0.0),
    )


@dataclass(slots=True)
class _TunerEntry:
  """Mutable per-`tuner_key` state persisted in `tuner_usage.json`."""

  claims: dict[str, TunerClaim]
  upstream: UpstreamTunerInfo | None = None
  upstream_observed_at: float = 0.0
  last_error_at: float = 0.0
  last_local_release_at: float = 0.0
  pending_teardown_slots: int = 0
  pending_teardown_until: float = 0.0

  @classmethod
  def empty(cls) -> _TunerEntry:
    return cls(claims={})

  def copy(self) -> _TunerEntry:
    return replace(
      self,
      claims={cid: replace(c) for cid, c in self.claims.items()},
    )

  def prune(self, now: float) -> bool:
    changed = False
    for cid in list(self.claims):
      if self.claims[cid].expires_at <= now:
        del self.claims[cid]
        changed = True
    if self.pending_teardown_slots > 0 and now >= self.pending_teardown_until:
      self.pending_teardown_slots = 0
      self.pending_teardown_until = 0.0
      changed = True
    return changed

  def is_empty(self) -> bool:
    return (
      not self.claims
      and self.upstream is None
      and self.last_error_at <= 0.0
      and self.last_local_release_at <= 0.0
      and self.pending_teardown_slots <= 0
    )

  def to_dict(self) -> dict[str, Any]:
    return {
      "upstream": self.upstream.to_dict()
      if self.upstream is not None
      else None,
      "upstream_observed_at": self.upstream_observed_at,
      "last_error_at": self.last_error_at,
      "last_local_release_at": self.last_local_release_at,
      "pending_teardown_slots": self.pending_teardown_slots,
      "pending_teardown_until": self.pending_teardown_until,
      "claims": [c.to_dict() for c in self.claims.values()],
    }

  @classmethod
  def from_dict(cls, raw: Mapping[str, Any]) -> _TunerEntry:
    up_raw = raw.get("upstream")
    upstream = (
      UpstreamTunerInfo.from_dict(up_raw)
      if isinstance(up_raw, Mapping)
      else None
    )
    claims: dict[str, TunerClaim] = {}
    claims_raw = raw.get("claims")
    if isinstance(claims_raw, list):
      for item in claims_raw:
        if isinstance(item, Mapping):
          claim = TunerClaim.from_dict(item)
          if claim is not None:
            claims[claim.claim_id] = claim
    fallback_obs = upstream.fetched_at if upstream is not None else 0.0
    return cls(
      claims=claims,
      upstream=upstream,
      upstream_observed_at=safe_float(
        raw.get("upstream_observed_at"), fallback_obs
      ),
      last_error_at=safe_float(raw.get("last_error_at"), 0.0),
      last_local_release_at=safe_float(raw.get("last_local_release_at"), 0.0),
      pending_teardown_slots=max(
        0, safe_int(raw.get("pending_teardown_slots"), 0)
      ),
      pending_teardown_until=safe_float(raw.get("pending_teardown_until"), 0.0),
    )


@dataclass(slots=True, frozen=True)
class TunerUsageSnapshot:
  """Unified point-in-time view of tuner occupancy for one upstream account."""

  upstream: UpstreamTunerInfo | None
  upstream_error: bool
  bellhop_claims: tuple[TunerClaim, ...]
  redirect_claims: tuple[TunerClaim, ...]
  pending_teardown_slots: int
  max_connections: int
  bellhop_active: int
  bellhop_settled: int
  bellhop_pending: int
  redirect_pending: int
  upstream_active: int
  external_active: int
  raw_effective_active: int
  effective_active: int
  free_slots: int

  @property
  def upstream_external_active(self) -> int:
    """Return upstream connections not backed by settled Bellhop slots."""
    return max(0, self.upstream_active - self.bellhop_settled)

  def free_slots_for_validator(
    self,
    *,
    baseline_external: int,
    exclude_claim_id: str = "",
  ) -> int:
    """Return safe probe budget using local claims and known external usage."""
    other_bellhop = sum(
      c.slots for c in self.bellhop_claims if c.claim_id != exclude_claim_id
    )
    other_settled = sum(
      c.settled_slots
      for c in self.bellhop_claims
      if c.claim_id != exclude_claim_id
    )
    my_slots = sum(
      c.slots for c in self.bellhop_claims if c.claim_id == exclude_claim_id
    )
    inferred_ext = max(0, self.upstream_active - my_slots - other_settled)
    other_in_u = max(
      max(0, baseline_external) + max(0, self.pending_teardown_slots),
      inferred_ext,
    )
    used = other_bellhop + other_in_u + self.redirect_pending
    return max(0, self.max_connections - used)

  @property
  def is_releasing(self) -> bool:
    """Return True while a recently closed Web relay is clearing upstream."""
    return (
      self.pending_teardown_slots > 0
      and self.bellhop_active == 0
      and self.upstream_active > 0
      and self.effective_active > 0
    )

  def to_subscription_dict(self) -> UpstreamSubscriptionDict | None:
    """Serialize upstream subscription info for `/api/account`."""
    if self.upstream is None:
      return None
    return {
      "status": self.upstream.status,
      "exp_date": self.upstream.exp_date,
      "is_trial": self.upstream.is_trial,
      "active_connections": self.effective_active,
      "max_connections": self.max_connections,
      "releasing": self.is_releasing,
    }


@dataclass(slots=True, frozen=True)
class TunerUsageMetrics:
  """Normalized tuner occupancy and upstream status fields for API views."""

  status: str
  exp_date: str | None
  is_trial: bool
  fetched_at: float | None
  upstream_error: bool
  active_connections: int
  max_connections: int
  free_slots: int
  bellhop_web_active: int
  validator_active: int
  xtream_redirect_pending: int
  external_active: int
  releasing: bool


def summarize_tuner_usage(
  snap: TunerUsageSnapshot | None,
  *,
  web_active_fallback: bool = False,
) -> TunerUsageMetrics:
  """Flatten a `TunerUsageSnapshot` (or local fallback) into API metrics."""
  if snap is None:
    web_slots = 1 if web_active_fallback else 0
    return TunerUsageMetrics(
      status="Unknown",
      exp_date=None,
      is_trial=False,
      fetched_at=None,
      upstream_error=False,
      active_connections=web_slots,
      max_connections=1,
      free_slots=0 if web_active_fallback else 1,
      bellhop_web_active=web_slots,
      validator_active=0,
      xtream_redirect_pending=0,
      external_active=0,
      releasing=False,
    )
  upstream = snap.upstream
  return TunerUsageMetrics(
    status=upstream.status if upstream is not None else "Unknown",
    exp_date=upstream.exp_date if upstream is not None else None,
    is_trial=upstream.is_trial if upstream is not None else False,
    fetched_at=(
      upstream.fetched_at
      if (upstream is not None and upstream.fetched_at > 0)
      else None
    ),
    upstream_error=snap.upstream_error,
    active_connections=snap.effective_active,
    max_connections=snap.max_connections,
    free_slots=snap.free_slots,
    bellhop_web_active=sum(
      c.slots for c in snap.bellhop_claims if c.kind == "web_relay"
    ),
    validator_active=sum(
      c.slots for c in snap.bellhop_claims if c.kind == "validator"
    ),
    xtream_redirect_pending=snap.redirect_pending,
    external_active=snap.external_active,
    releasing=snap.is_releasing,
  )


def _snapshot_from_entry(
  entry: _TunerEntry,
  *,
  now: float,
) -> TunerUsageSnapshot:
  bellhop = tuple(
    sorted(
      (c for c in entry.claims.values() if c.is_bellhop and c.expires_at > now),
      key=lambda c: (c.created_at, c.claim_id),
    )
  )
  redirects = tuple(
    sorted(
      (
        c
        for c in entry.claims.values()
        if c.kind == "xtream_redirect" and c.expires_at > now
      ),
      key=lambda c: (c.created_at, c.claim_id),
    )
  )
  up = entry.upstream
  max_cons = max(1, up.max_connections) if up is not None else 1
  upstream_active = max(0, up.active_connections) if up is not None else 0
  last_fetched = up.fetched_at if up is not None else 0.0
  upstream_error = entry.last_error_at > last_fetched
  td_slots = (
    entry.pending_teardown_slots
    if entry.pending_teardown_slots > 0 and now < entry.pending_teardown_until
    else 0
  )

  bellhop_active = sum(c.slots for c in bellhop)
  bellhop_settled = sum(c.settled_slots for c in bellhop)
  bellhop_pending = sum(c.pending_slots for c in bellhop)
  redirect_pending = sum(c.pending_slots for c in redirects)
  raw_effective = (
    max(bellhop_settled, upstream_active) + bellhop_pending + redirect_pending
  )
  cap = max(max_cons, upstream_active)
  effective = min(cap, raw_effective)
  clamped_bellhop = min(cap, bellhop_active)
  raw_external = max(0, upstream_active - bellhop_settled) + redirect_pending
  external_active = min(max(0, effective - clamped_bellhop), raw_external)
  free_slots = max(0, max_cons - raw_effective)

  return TunerUsageSnapshot(
    upstream=up,
    upstream_error=upstream_error,
    bellhop_claims=bellhop,
    redirect_claims=redirects,
    pending_teardown_slots=td_slots,
    max_connections=max_cons,
    bellhop_active=bellhop_active,
    bellhop_settled=bellhop_settled,
    bellhop_pending=bellhop_pending,
    redirect_pending=redirect_pending,
    upstream_active=upstream_active,
    external_active=external_active,
    raw_effective_active=raw_effective,
    effective_active=effective,
    free_slots=free_slots,
  )


class SharedTunerStore:
  """File-backed atomic state store shared across host Bellhop processes."""

  def __init__(self, state_path: Path) -> None:
    self.state_path = state_path
    self.lock_path = state_path.with_name(
      f"{state_path.stem}.lock"
      if state_path.name == TUNER_USAGE_FILENAME
      else f"{state_path.name}.lock"
    )
    self._thread_lock = threading.Lock()
    self._cached_sig: tuple[int, int, int] | None = None
    self._cached_entries: dict[str, _TunerEntry] = {}

  def _clear_cache_unlocked(self) -> None:
    self._cached_sig = None
    self._cached_entries = {}

  def _decode_raw_bytes(self, raw: bytes) -> dict[str, _TunerEntry]:
    if not raw.strip():
      return {}
    try:
      data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
      logger.warning(
        "Ignoring corrupt tuner usage state file %s: %s",
        self.state_path,
        exc,
      )
      return {}
    if not isinstance(data, Mapping):
      return {}
    tuners_raw = data.get("tuners")
    if not isinstance(tuners_raw, Mapping):
      return {}
    entries: dict[str, _TunerEntry] = {}
    for tkey, raw_entry in tuners_raw.items():
      if isinstance(tkey, str) and tkey and isinstance(raw_entry, Mapping):
        entries[tkey] = _TunerEntry.from_dict(raw_entry)
        if len(entries) >= MAX_STORED_ENTRIES:
          break
    return entries

  def _load_entries_unlocked(
    self, *, use_stat_cache: bool = True
  ) -> dict[str, _TunerEntry]:
    if not self.state_path.name or self.state_path.is_symlink():
      self._clear_cache_unlocked()
      raise OSError(
        f"Refusing invalid/symlink tuner state path: {self.state_path}"
      )
    flags = (
      os.O_RDONLY
      | getattr(os, "O_NOFOLLOW", 0)
      | getattr(os, "O_NONBLOCK", 0)
      | getattr(os, "O_CLOEXEC", 0)
    )
    try:
      fd = os.open(str(self.state_path), flags)
    except FileNotFoundError:
      self._clear_cache_unlocked()
      return {}
    except OSError as exc:
      self._clear_cache_unlocked()
      if exc.errno == errno.ELOOP:
        raise
      logger.warning(
        "Unable to open tuner usage state file %s: %s", self.state_path, exc
      )
      return {}

    try:
      st = os.fstat(fd)
    except OSError as exc:
      if fd >= 0:
        with contextlib.suppress(OSError):
          os.close(fd)
      self._clear_cache_unlocked()
      logger.warning(
        "Failed inspecting tuner usage file %s: %s", self.state_path, exc
      )
      return {}

    if not stat.S_ISREG(st.st_mode):
      with contextlib.suppress(OSError):
        os.close(fd)
      self._clear_cache_unlocked()
      raise OSError(f"Refusing non-regular tuner state file: {self.state_path}")

    try:
      if st.st_size > MAX_STATE_FILE_BYTES:
        self._clear_cache_unlocked()
        logger.warning(
          "Ignoring oversized tuner usage file %s (%d bytes)",
          self.state_path,
          st.st_size,
        )
        return {}
      sig = (st.st_mtime_ns, st.st_size, st.st_ino)
      if (
        use_stat_cache
        and self._cached_sig == sig
        and (time.time_ns() - st.st_mtime_ns) > _STAT_CACHE_GRACE_NS
      ):
        return self._cached_entries
      with os.fdopen(fd, "rb") as fh:
        fd = -1
        raw = fh.read(MAX_STATE_FILE_BYTES + 1)
    except OSError as exc:
      self._clear_cache_unlocked()
      logger.warning(
        "Failed reading tuner usage file %s: %s", self.state_path, exc
      )
      return {}
    finally:
      if fd >= 0:
        with contextlib.suppress(OSError):
          os.close(fd)

    if len(raw) > MAX_STATE_FILE_BYTES:
      self._clear_cache_unlocked()
      logger.warning(
        "Ignoring oversized tuner usage payload in %s", self.state_path
      )
      return {}

    parsed = self._decode_raw_bytes(raw)
    self._cached_sig = sig
    self._cached_entries = parsed
    return parsed

  def _write_entries_unlocked(
    self, entries: Mapping[str, _TunerEntry], *, now: float
  ) -> None:
    serialized_tuners: dict[str, Any] = {}
    cleaned: dict[str, _TunerEntry] = {}
    for tkey, entry in sorted(entries.items()):
      entry.prune(now)
      if not entry.is_empty():
        cleaned[tkey] = entry
        serialized_tuners[tkey] = entry.to_dict()
        if len(cleaned) >= MAX_STORED_ENTRIES:
          break

    payload = {
      "schema_version": TUNER_USAGE_SCHEMA_VERSION,
      "updated_at": now,
      "tuners": serialized_tuners,
    }
    encoded = json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")
    write_private_bytes(self.state_path, encoded)
    try:
      st = self.state_path.stat()
      self._cached_sig = (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
      self._cached_sig = None
    self._cached_entries = {k: v.copy() for k, v in cleaned.items()}

  @contextlib.contextmanager
  def _exclusive_file_lock(self) -> Iterator[None]:
    if not self.lock_path.name or self.lock_path.is_symlink():
      raise OSError(
        f"Refusing invalid/symlink tuner lock path: {self.lock_path}"
      )
    ensure_private_dir(self.lock_path.parent)
    flags = (
      os.O_RDWR
      | os.O_CREAT
      | getattr(os, "O_NOFOLLOW", 0)
      | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open(str(self.lock_path), flags, PRIVATE_FILE_MODE)
    try:
      st = os.fstat(fd)
      if not stat.S_ISREG(st.st_mode):
        raise OSError(f"Refusing non-regular tuner lock path: {self.lock_path}")
      fcntl.flock(fd, fcntl.LOCK_EX)
      with contextlib.suppress(OSError):
        os.fchmod(fd, PRIVATE_FILE_MODE)
      yield
    finally:
      with contextlib.suppress(OSError):
        fcntl.flock(fd, fcntl.LOCK_UN)
      with contextlib.suppress(OSError):
        os.close(fd)

  def read_entry(self, tuner_key: str, *, now: float) -> _TunerEntry:
    """Return a pruned copy of `_TunerEntry` via stat-cached read."""
    if not tuner_key:
      return _TunerEntry.empty()
    with self._thread_lock:
      entries = self._load_entries_unlocked(use_stat_cache=True)
      entry = entries.get(tuner_key)
      if entry is None:
        return _TunerEntry.empty()
      cloned = entry.copy()
    cloned.prune(now)
    return cloned

  def mutate(
    self,
    fn: Callable[[dict[str, _TunerEntry]], _T],
    *,
    now: float,
  ) -> _T:
    """Run an atomic read-modify-write under thread lock + `flock`."""
    with self._thread_lock, self._exclusive_file_lock():
      self._cached_sig = None
      loaded = self._load_entries_unlocked(use_stat_cache=False)
      entries = {k: v.copy() for k, v in loaded.items()}
      for entry in entries.values():
        entry.prune(now)
      result = fn(entries)
      self._write_entries_unlocked(entries, now=now)
      return result

  def upsert_claim(
    self,
    tuner_key: str,
    claim: TunerClaim,
    *,
    now: float,
  ) -> None:
    """Insert or renew one lease atomically for `tuner_key`."""
    if not tuner_key:
      return

    def _op(entries: dict[str, _TunerEntry]) -> None:
      entry = entries.setdefault(tuner_key, _TunerEntry.empty())
      existing = entry.claims.get(claim.claim_id)
      if claim.kind == "xtream_redirect":
        entry.claims[claim.claim_id] = replace(
          claim,
          slots=1,
          reconciled_slots=0,
          created_at=now,
          updated_at=now,
        )
        max_cons = entry.upstream.max_connections if entry.upstream else 1
        cap = max(MAX_REDIRECT_CLAIMS_PER_KEY, max_cons * 4)
        redirects = sorted(
          (
            c
            for c in entry.claims.values()
            if c.kind == "xtream_redirect" and c.claim_id != claim.claim_id
          ),
          key=lambda c: (c.updated_at, c.created_at, c.claim_id),
        )
        while len(redirects) + 1 > cap:
          evict = redirects.pop(0)
          entry.claims.pop(evict.claim_id, None)
        return

      reconciled = 0
      created_at = claim.created_at or now
      if existing is not None and existing.expires_at > now:
        created_at = existing.created_at
        reconciled = min(claim.slots, existing.settled_slots)
      elif (
        claim.kind == "web_relay"
        and entry.pending_teardown_slots > 0
        and entry.last_local_release_at > 0.0
        and (now - entry.last_local_release_at) <= CHANNEL_SWITCH_INHERIT_SEC
      ):
        reconciled = min(claim.slots, entry.pending_teardown_slots)
        entry.pending_teardown_slots -= reconciled
        if entry.pending_teardown_slots == 0:
          entry.pending_teardown_until = 0.0
          entry.last_local_release_at = 0.0

      entry.claims[claim.claim_id] = replace(
        claim,
        reconciled_slots=reconciled,
        created_at=created_at,
        updated_at=now,
      )

    self.mutate(_op, now=now)

  def renew_claim(
    self,
    tuner_key: str,
    claim_id: str,
    *,
    now: float,
    expires_at: float,
    session_token: str = "",
  ) -> bool:
    """Extend expiration of an existing claim when `session_token` matches."""
    if not tuner_key or not claim_id:
      return False

    def _op(entries: dict[str, _TunerEntry]) -> bool:
      entry = entries.get(tuner_key)
      existing = entry.claims.get(claim_id) if entry is not None else None
      if existing is None:
        return False
      if session_token and existing.session_token != session_token:
        return False
      existing.updated_at = now
      existing.expires_at = expires_at
      return True

    return self.mutate(_op, now=now)

  @staticmethod
  def _mark_bellhop_claim_released(
    entry: _TunerEntry,
    claim: TunerClaim,
    *,
    now: float,
    teardown_settle_sec: float,
  ) -> None:
    if claim.kind != "web_relay":
      return
    entry.last_local_release_at = max(entry.last_local_release_at, now)
    if claim.settled_slots <= 0:
      return
    up_active = (
      entry.upstream.active_connections if entry.upstream is not None else 0
    )
    other_settled = sum(
      c.settled_slots for c in entry.claims.values() if c.is_bellhop
    )
    avail = max(0, up_active - other_settled - entry.pending_teardown_slots)
    add_td = min(claim.settled_slots, avail)
    if add_td > 0:
      entry.pending_teardown_slots += add_td
      entry.pending_teardown_until = now + max(0.0, teardown_settle_sec)

  def release_claim(
    self,
    tuner_key: str,
    claim_id: str,
    *,
    now: float,
    expected_token: str = "",
    teardown_settle_sec: float = DEFAULT_TEARDOWN_SETTLE_SEC,
  ) -> bool:
    """Remove `claim_id` atomically when `expected_token` matches."""
    if not tuner_key or not claim_id:
      return False

    def _op(entries: dict[str, _TunerEntry]) -> bool:
      entry = entries.get(tuner_key)
      existing = entry.claims.get(claim_id) if entry is not None else None
      if existing is None:
        return False
      if expected_token and existing.session_token != expected_token:
        return False
      assert entry is not None
      del entry.claims[claim_id]
      self._mark_bellhop_claim_released(
        entry, existing, now=now, teardown_settle_sec=teardown_settle_sec
      )
      return True

    return self.mutate(_op, now=now)

  def release_instance(
    self,
    instance_id: str,
    *,
    now: float,
    teardown_settle_sec: float = DEFAULT_TEARDOWN_SETTLE_SEC,
  ) -> int:
    """Remove all Bellhop claims owned by `instance_id`."""
    if not instance_id:
      return 0

    def _op(entries: dict[str, _TunerEntry]) -> int:
      removed = 0
      for entry in entries.values():
        for cid in list(entry.claims):
          claim = entry.claims[cid]
          if claim.is_bellhop and claim.instance_id == instance_id:
            del entry.claims[cid]
            removed += 1
            self._mark_bellhop_claim_released(
              entry, claim, now=now, teardown_settle_sec=teardown_settle_sec
            )
      return removed

    return self.mutate(_op, now=now)

  @staticmethod
  def _trim_settled_claims(
    entry: _TunerEntry, *, kind: ClaimKind, limit: int
  ) -> int:
    settled = sum(
      c.settled_slots for c in entry.claims.values() if c.kind == kind
    )
    if settled <= limit:
      return settled
    excess = settled - max(0, limit)
    for claim in sorted(
      (
        c
        for c in entry.claims.values()
        if c.kind == kind and c.settled_slots > 0
      ),
      key=lambda c: (c.created_at, c.claim_id),
      reverse=True,
    ):
      trim = min(excess, claim.settled_slots)
      claim.reconciled_slots -= trim
      excess -= trim
      if excess <= 0:
        break
    return max(0, limit)

  def apply_upstream_result(
    self,
    tuner_key: str,
    info: UpstreamTunerInfo,
    *,
    now: float,
    observed_at: float | None = None,
    onset_settle_sec: float = DEFAULT_ONSET_SETTLE_SEC,
    teardown_settle_sec: float = DEFAULT_TEARDOWN_SETTLE_SEC,
    teardown_window_sec: float | None = None,
  ) -> _TunerEntry:
    """Reconcile a fresh upstream snapshot against local & redirect claims."""
    if not tuner_key:
      return _TunerEntry.empty()

    eff_teardown_window = max(
      0.0,
      teardown_settle_sec
      if teardown_window_sec is None
      else teardown_window_sec,
    )

    def _op(entries: dict[str, _TunerEntry]) -> _TunerEntry:
      entry = entries.setdefault(tuner_key, _TunerEntry.empty())
      obs = info.fetched_at if observed_at is None else observed_at
      if entry.upstream is not None and obs < entry.upstream_observed_at:
        return entry

      old_u = (
        entry.upstream.active_connections if entry.upstream is not None else 0
      )
      has_active_local = any(
        c.kind in {"web_relay", "xtream_redirect"} and c.expires_at > now
        for c in entry.claims.values()
      )
      new_u = max(0, info.active_connections)
      if entry.upstream is not None:
        delta = new_u - entry.upstream.active_connections
        already_settled = sum(c.settled_slots for c in entry.claims.values())
        if delta > 0:
          remaining = min(delta, max(0, new_u - already_settled))
          pending_claims = sorted(
            (c for c in entry.claims.values() if c.pending_slots > 0),
            key=lambda c: (
              1 if c.kind == "validator" else 0,
              c.created_at,
              c.claim_id,
            ),
          )
          for claim in pending_claims:
            if remaining <= 0:
              break
            absorb = min(remaining, claim.pending_slots)
            if claim.kind == "xtream_redirect":
              entry.claims.pop(claim.claim_id, None)
            else:
              claim.reconciled_slots += absorb
            remaining -= absorb
        elif delta < 0 and entry.pending_teardown_slots > 0:
          used_td = min(abs(delta), entry.pending_teardown_slots)
          entry.pending_teardown_slots -= used_td
          if entry.pending_teardown_slots == 0:
            entry.pending_teardown_until = 0.0
            entry.last_local_release_at = 0.0

      # Persistent Web Guide streams mature after onset lag (bounded by new_u).
      web_settled = sum(
        c.settled_slots for c in entry.claims.values() if c.kind == "web_relay"
      )
      for claim in sorted(
        (
          c
          for c in entry.claims.values()
          if c.kind == "web_relay"
          and c.pending_slots > 0
          and info.fetched_at >= (c.created_at + onset_settle_sec)
        ),
        key=lambda c: (c.created_at, c.claim_id),
      ):
        room = max(0, new_u - web_settled)
        if room <= 0:
          break
        add_s = min(claim.pending_slots, room)
        claim.reconciled_slots += add_s
        web_settled += add_s

      # Maintain invariant: bellhop_settled <= new_u.
      web_settled = self._trim_settled_claims(
        entry, kind="web_relay", limit=new_u
      )
      self._trim_settled_claims(
        entry, kind="validator", limit=max(0, new_u - web_settled)
      )

      # Trailing 0->1 from a recently closed unsettled web_relay stream.
      if (
        entry.last_local_release_at > 0.0
        and entry.pending_teardown_slots == 0
        and not has_active_local
        and new_u > old_u
        and info.fetched_at
        < (entry.last_local_release_at + teardown_settle_sec)
      ):
        entry.pending_teardown_slots = min(1, new_u)
        entry.pending_teardown_until = (
          entry.last_local_release_at + eff_teardown_window
        )

      if new_u == 0 or (
        entry.last_local_release_at > 0.0
        and info.fetched_at
        >= (entry.last_local_release_at + eff_teardown_window)
      ):
        entry.last_local_release_at = 0.0
        entry.pending_teardown_slots = 0
        entry.pending_teardown_until = 0.0

      entry.upstream = info
      entry.upstream_observed_at = obs
      entry.last_error_at = 0.0
      return entry

    return self.mutate(_op, now=now)

  def record_upstream_error(self, tuner_key: str, *, now: float) -> _TunerEntry:
    """Record a failed upstream lookup while keeping prior cached data."""
    if not tuner_key:
      return _TunerEntry.empty()

    def _op(entries: dict[str, _TunerEntry]) -> _TunerEntry:
      entry = entries.setdefault(tuner_key, _TunerEntry.empty())
      entry.last_error_at = now
      return entry

    return self.mutate(_op, now=now)

  def invalidate_upstream(
    self, *, now: float, tuner_key: str | None = None
  ) -> None:
    """Clear cached upstream metadata while preserving active local claims."""

    def _clear(entry: _TunerEntry) -> None:
      entry.upstream = None
      entry.upstream_observed_at = 0.0
      entry.last_error_at = 0.0
      entry.pending_teardown_slots = 0
      entry.pending_teardown_until = 0.0

    def _op(entries: dict[str, _TunerEntry]) -> None:
      if tuner_key is not None:
        target = entries.get(tuner_key)
        if target is not None:
          _clear(target)
        return
      for entry in entries.values():
        _clear(entry)

    self.mutate(_op, now=now)


class TunerUsageTracker:
  """Policy & coordination facade over `SharedTunerStore` + upstream polling."""

  def __init__(
    self,
    state_path: Path,
    *,
    upstream_fetcher: UpstreamTunerFetcher | None = None,
    instance_id: str | None = None,
    upstream_ttl_sec: float = DEFAULT_UPSTREAM_TTL_SEC,
    error_ttl_sec: float = DEFAULT_UPSTREAM_ERROR_TTL_SEC,
    bellhop_claim_ttl_sec: float = DEFAULT_BELLHOP_CLAIM_TTL_SEC,
    redirect_ttl_sec: float = DEFAULT_REDIRECT_TTL_SEC,
    onset_settle_sec: float = DEFAULT_ONSET_SETTLE_SEC,
    teardown_settle_sec: float = DEFAULT_TEARDOWN_SETTLE_SEC,
    teardown_poll_delays_sec: Sequence[float] | None = None,
    host_min_gap_sec: float = 0.0,
    auto_reconcile: bool = False,
    clock: Callable[[], float] = time.time,
    sleep_fn: SleepFn = asyncio.sleep,
  ) -> None:
    self._store = SharedTunerStore(state_path)
    self._upstream_fetcher = upstream_fetcher
    self.instance_id = instance_id or default_instance_id()
    self._upstream_ttl_sec = max(0.0, float(upstream_ttl_sec))
    self._error_ttl_sec = max(0.0, float(error_ttl_sec))
    self._host_min_gap_sec = max(0.0, float(host_min_gap_sec))
    self._bellhop_claim_ttl_sec = max(1.0, float(bellhop_claim_ttl_sec))
    self._redirect_ttl_sec = max(1.0, float(redirect_ttl_sec))
    self._onset_settle_sec = max(0.0, float(onset_settle_sec))
    self._teardown_settle_sec = max(0.0, float(teardown_settle_sec))
    raw_td_delays = (
      DEFAULT_TEARDOWN_POLL_DELAYS_SEC
      if teardown_poll_delays_sec is None
      else teardown_poll_delays_sec
    )
    td_delays = tuple(
      sorted({max(0.0, float(d)) for d in raw_td_delays if float(d) > 0.0})
    )
    if not td_delays:
      td_delays = (max(0.0, self._teardown_settle_sec),)
    self._teardown_poll_delays_sec: tuple[float, ...] = td_delays
    self._teardown_window_sec = max(
      self._teardown_settle_sec, self._teardown_poll_delays_sec[-1]
    )
    self._auto_reconcile = bool(auto_reconcile)
    self._clock = clock
    self._sleep_fn = sleep_fn
    self._inflight: dict[str, asyncio.Task[bool]] = {}
    self._host_locks: dict[str, asyncio.Lock] = {}
    self._host_last_finished_at: dict[str, float] = {}
    self._reconcile_tasks: dict[str, asyncio.Task[None]] = {}
    self._reconcile_deadlines: dict[str, dict[str, float]] = {}
    self._reconcile_context: dict[str, tuple[str, UserAccount]] = {}
    self._reconcile_wake_events: dict[str, asyncio.Event] = {}

  @property
  def clock(self) -> Callable[[], float]:
    return self._clock

  def validator_claim_id_for(self, account: UserAccount) -> str:
    """Return deterministic `claim_id` used for this instance's validator."""
    return f"val:{self.instance_id}:{account.account_id}"

  def web_claim_id_for(self, account: UserAccount) -> str:
    """Return deterministic `claim_id` used for this instance's Web relay."""
    return f"web:{self.instance_id}:{account.account_id}"

  @staticmethod
  def redirect_claim_id_for(account: UserAccount, client_key: str) -> str:
    """Return the deterministic `claim_id` for a redirected client."""
    return f"redir:{account.account_id}:{client_key}"

  @staticmethod
  def _tuner_key(server_url: str, account: UserAccount) -> str:
    return tuner_key_for(server_url, account.upstream_username)

  def _due_teardown_step_ts(
    self,
    entry: _TunerEntry,
    *,
    now: float,
  ) -> float | None:
    if (
      entry.last_local_release_at <= 0.0
      or entry.upstream is None
      or entry.upstream.active_connections <= 0
    ):
      return None
    elapsed = now - entry.last_local_release_at
    due_ts: float | None = None
    for delay in self._teardown_poll_delays_sec:
      if elapsed >= delay:
        step_ts = entry.last_local_release_at + delay
        if entry.upstream.fetched_at < step_ts:
          due_ts = step_ts
    return due_ts

  def _should_fetch_upstream(
    self,
    entry: _TunerEntry,
    *,
    now: float,
    purpose: UsagePurpose,
    force_refresh: bool,
    exclude_claim_id: str,
  ) -> bool:
    if self._upstream_fetcher is None:
      return False
    if force_refresh or purpose == "preemption_check":
      return True

    up = entry.upstream
    if purpose == "validation_preflight":
      if up is not None:
        local_other = sum(
          c.slots
          for c in entry.claims.values()
          if c.expires_at > now and c.claim_id != exclude_claim_id
        )
        if local_other >= max(1, up.max_connections):
          return False
      return True

    # purpose == "status"
    last_fetched = up.fetched_at if up is not None else 0.0
    in_error_backoff = (
      entry.last_error_at > last_fetched
      and (now - entry.last_error_at) < self._error_ttl_sec
    )
    if in_error_backoff:
      return False
    if up is None:
      return True
    if (now - up.fetched_at) >= self._upstream_ttl_sec:
      return True
    for claim in entry.claims.values():
      if (
        claim.expires_at > now
        and claim.pending_slots > 0
        and (now - claim.created_at) >= self._onset_settle_sec
        and up.fetched_at < (claim.created_at + self._onset_settle_sec)
      ):
        return True
    return self._due_teardown_step_ts(entry, now=now) is not None

  def host_request_lock(self, server_url: str) -> asyncio.Lock:
    """Return the per-upstream-host lock serializing metadata requests."""
    host_key = normalize_upstream_host_key(server_url) or "_"
    lock = self._host_locks.get(host_key)
    if lock is None:
      lock = asyncio.Lock()
      self._host_locks[host_key] = lock
    return lock

  @contextlib.asynccontextmanager
  async def pace_host_request(self, server_url: str) -> AsyncIterator[None]:
    """Serialize and pace upstream metadata calls per normalized host.

    Ensures at most one metadata request (`player_api.php`, Schedules Direct
    `/status`, etc.) is in flight to any upstream host at a time (preventing
    WAF/provider anti-burst rejections across accounts sharing one provider),
    enforcing `host_min_gap_sec` between consecutive calls.
    """
    host_key = normalize_upstream_host_key(server_url) or "_"
    lock = self.host_request_lock(server_url)
    async with lock:
      if self._host_min_gap_sec > 0.0:
        last_at = self._host_last_finished_at.get(host_key, 0.0)
        if last_at > 0.0:
          remaining = self._host_min_gap_sec - (self._clock() - last_at)
          if remaining > 0.0:
            await self._sleep_fn(remaining)
      try:
        yield
      finally:
        self._host_last_finished_at[host_key] = self._clock()

  async def _refresh_upstream(
    self,
    tkey: str,
    server_url: str,
    account: UserAccount,
  ) -> bool:
    fetcher = self._upstream_fetcher
    assert fetcher is not None
    existing = self._inflight.get(tkey)
    if existing is not None and not existing.done():
      return await asyncio.shield(existing)

    async def _run_fetch() -> bool:
      async with self.pace_host_request(server_url):
        started_at = self._clock()
        try:
          raw_info = await fetcher(server_url, account)
        except Exception as exc:
          logger.debug(
            "Upstream tuner lookup raised %s for account %s",
            type(exc).__name__,
            account.account_id,
          )
          raw_info = None

      now = self._clock()
      if raw_info is None:
        self._store.record_upstream_error(tkey, now=now)
        return False

      normalized = replace(
        raw_info,
        fetched_at=raw_info.fetched_at if raw_info.fetched_at > 0 else now,
      )
      self._store.apply_upstream_result(
        tkey,
        normalized,
        now=now,
        observed_at=started_at,
        onset_settle_sec=self._onset_settle_sec,
        teardown_settle_sec=self._teardown_settle_sec,
        teardown_window_sec=self._teardown_window_sec,
      )
      return True

    def _on_fetch_done(done_task: asyncio.Task[bool]) -> None:
      if not done_task.cancelled():
        _ = done_task.exception()
      if self._inflight.get(tkey) is done_task:
        self._inflight.pop(tkey, None)

    task = asyncio.create_task(_run_fetch())
    self._inflight[tkey] = task
    task.add_done_callback(_on_fetch_done)
    return await asyncio.shield(task)

  def _next_teardown_delay_sec(
    self,
    entry: _TunerEntry,
    *,
    now: float,
  ) -> float | None:
    if entry.last_local_release_at <= 0.0:
      return None
    if any(
      c.kind == "web_relay" and c.expires_at > now
      for c in entry.claims.values()
    ):
      return None
    up = entry.upstream
    last_fetched = up.fetched_at if up is not None else 0.0
    if (
      entry.last_error_at > last_fetched
      and (now - entry.last_error_at) < self._error_ttl_sec
    ):
      return None
    if up is not None and up.active_connections <= 0:
      return None
    for delay in self._teardown_poll_delays_sec:
      step_ts = entry.last_local_release_at + delay
      if last_fetched < step_ts:
        return max(0.05, step_ts - now)
    return None

  def _cancel_reconcile_kind(
    self,
    tkey: str,
    kind: Literal["onset", "teardown"],
  ) -> None:
    if not tkey:
      return
    slots = self._reconcile_deadlines.get(tkey)
    if not slots or kind not in slots:
      return
    slots.pop(kind, None)
    if not slots:
      self._reconcile_deadlines.pop(tkey, None)
    wake_ev = self._reconcile_wake_events.get(tkey)
    if wake_ev is not None:
      wake_ev.set()

  def _schedule_reconcile(
    self,
    tkey: str,
    server_url: str,
    account: UserAccount,
    *,
    kind: Literal["onset", "teardown"],
    delay_sec: float,
  ) -> None:
    if not self._auto_reconcile or self._upstream_fetcher is None or not tkey:
      return
    try:
      asyncio.get_running_loop()
    except RuntimeError:
      return

    target_at = self._clock() + max(0.05, float(delay_sec)) + 0.05
    slots = self._reconcile_deadlines.setdefault(tkey, {})
    slots[kind] = target_at
    self._reconcile_context[tkey] = (server_url, account)
    wake_ev = self._reconcile_wake_events.setdefault(tkey, asyncio.Event())
    wake_ev.set()

    existing = self._reconcile_tasks.get(tkey)
    if existing is not None and not existing.done():
      return

    async def _worker() -> None:
      sleep_task: asyncio.Task[None] | None = None
      wake_task: asyncio.Task[bool] | None = None
      try:
        while True:
          cur_slots = self._reconcile_deadlines.get(tkey)
          if not cur_slots:
            return
          due_kind, earliest_at = min(cur_slots.items(), key=lambda kv: kv[1])
          wait_sec = max(0.05, earliest_at - self._clock())
          wake_ev.clear()

          async def _do_sleep(dur: float = wait_sec) -> None:
            await self._sleep_fn(dur)

          sleep_task = asyncio.create_task(_do_sleep())
          wake_task = asyncio.create_task(wake_ev.wait())
          done, pending = await asyncio.wait(
            {sleep_task, wake_task},
            return_when=asyncio.FIRST_COMPLETED,
          )
          sleep_completed = sleep_task in done
          for pend in pending:
            pend.cancel()
          await asyncio.gather(*pending, return_exceptions=True)
          sleep_task = None
          wake_task = None
          if not sleep_completed:
            continue

          cur_slots = self._reconcile_deadlines.get(tkey)
          if not cur_slots:
            return
          now_t = self._clock()
          fired_kinds = {
            key
            for key, ts in list(cur_slots.items())
            if now_t >= ts or key == due_kind
          }
          for k in fired_kinds:
            cur_slots.pop(k, None)
          if not cur_slots:
            self._reconcile_deadlines.pop(tkey, None)
          ctx = self._reconcile_context.get(tkey)
          if ctx is None:
            return
          s_url, acct_obj = ctx
          await self.get_usage(s_url, acct_obj, purpose="status")
          if "teardown" in fired_kinds:
            post_now = self._clock()
            post_entry = self._store.read_entry(tkey, now=post_now)
            next_td_delay = self._next_teardown_delay_sec(
              post_entry, now=post_now
            )
            if next_td_delay is not None:
              latest_slots = self._reconcile_deadlines.setdefault(tkey, {})
              if "teardown" not in latest_slots:
                latest_slots["teardown"] = post_now + next_td_delay + 0.05
      except asyncio.CancelledError:
        for child in (sleep_task, wake_task):
          if child is not None and not child.done():
            child.cancel()
        children = [c for c in (sleep_task, wake_task) if c is not None]
        if children:
          await asyncio.gather(*children, return_exceptions=True)
        return
      except Exception:
        return
      finally:
        self._reconcile_deadlines.pop(tkey, None)
        self._reconcile_context.pop(tkey, None)
        self._reconcile_wake_events.pop(tkey, None)
        if self._reconcile_tasks.get(tkey) is task:
          self._reconcile_tasks.pop(tkey, None)

    task = asyncio.create_task(_worker())
    self._reconcile_tasks[tkey] = task

  def get_local_usage(
    self,
    server_url: str,
    account: UserAccount,
  ) -> TunerUsageSnapshot:
    """Resolve current tuner usage purely from local + shared state."""
    now = self._clock()
    tkey = self._tuner_key(server_url, account)
    entry = self._store.read_entry(tkey, now=now)
    return _snapshot_from_entry(entry, now=now)

  async def get_usage(
    self,
    server_url: str,
    account: UserAccount,
    *,
    purpose: UsagePurpose = "status",
    force_refresh: bool = False,
    exclude_claim_id: str = "",
  ) -> TunerUsageSnapshot:
    """Return unified tuner usage, fetching upstream `user_info` if needed."""
    now = self._clock()
    tkey = self._tuner_key(server_url, account)
    if not tkey:
      return _snapshot_from_entry(_TunerEntry.empty(), now=now)

    entry = self._store.read_entry(tkey, now=now)
    if self._should_fetch_upstream(
      entry,
      now=now,
      purpose=purpose,
      force_refresh=force_refresh,
      exclude_claim_id=exclude_claim_id,
    ):
      await self._refresh_upstream(tkey, server_url, account)
      now = self._clock()
      entry = self._store.read_entry(tkey, now=now)

    return _snapshot_from_entry(entry, now=now)

  def _upsert_local_claim(
    self,
    server_url: str,
    account: UserAccount,
    *,
    claim_id: str,
    kind: ClaimKind,
    slots: int,
    ttl_sec: float | None,
    default_ttl_sec: float,
    session_token: str = "",
  ) -> str:
    tkey = self._tuner_key(server_url, account)
    if not tkey:
      return ""
    now = self._clock()
    lease = default_ttl_sec if ttl_sec is None else max(1.0, float(ttl_sec))
    self._store.upsert_claim(
      tkey,
      TunerClaim(
        claim_id=claim_id,
        kind=kind,
        instance_id=self.instance_id,
        account_id=account.account_id,
        slots=max(1, int(slots)),
        reconciled_slots=0,
        created_at=now,
        updated_at=now,
        expires_at=now + lease,
        session_token=session_token,
      ),
      now=now,
    )
    return claim_id

  def _release_local_claim(
    self,
    server_url: str,
    account: UserAccount,
    *,
    claim_id: str,
    expected_token: str = "",
    schedule_teardown: bool = False,
  ) -> bool:
    tkey = self._tuner_key(server_url, account)
    if not tkey:
      return False
    now = self._clock()
    released = self._store.release_claim(
      tkey,
      claim_id,
      now=now,
      expected_token=expected_token,
      teardown_settle_sec=self._teardown_window_sec,
    )
    if released and schedule_teardown:
      self._schedule_reconcile(
        tkey,
        server_url,
        account,
        kind="teardown",
        delay_sec=self._teardown_poll_delays_sec[0],
      )
    return released

  def record_web_relay(
    self,
    server_url: str,
    account: UserAccount,
    *,
    session_token: str = "",
    ttl_sec: float | None = None,
  ) -> str:
    """Record or replace a Bellhop Web Guide stream claim before tuning."""
    cid = self._upsert_local_claim(
      server_url,
      account,
      claim_id=self.web_claim_id_for(account),
      kind="web_relay",
      slots=1,
      ttl_sec=ttl_sec,
      default_ttl_sec=self._bellhop_claim_ttl_sec,
      session_token=session_token,
    )
    if cid:
      self._cancel_reconcile_kind(
        self._tuner_key(server_url, account), "teardown"
      )
    return cid

  def renew_web_relay(
    self,
    server_url: str,
    account: UserAccount,
    *,
    session_token: str = "",
    ttl_sec: float | None = None,
  ) -> bool:
    """Refresh lease expiration on an active Web Guide claim."""
    tkey = self._tuner_key(server_url, account)
    if not tkey:
      return False
    now = self._clock()
    lease = (
      self._bellhop_claim_ttl_sec
      if ttl_sec is None
      else max(1.0, float(ttl_sec))
    )
    return self._store.renew_claim(
      tkey,
      self.web_claim_id_for(account),
      now=now,
      expires_at=now + lease,
      session_token=session_token,
    )

  def release_web_relay(
    self,
    server_url: str,
    account: UserAccount,
    *,
    session_token: str = "",
    schedule_teardown: bool = True,
  ) -> bool:
    """Release an active Web Guide claim and optionally schedule reconcile."""
    return self._release_local_claim(
      server_url,
      account,
      claim_id=self.web_claim_id_for(account),
      expected_token=session_token,
      schedule_teardown=schedule_teardown,
    )

  def record_xtream_redirect(
    self,
    server_url: str,
    account: UserAccount,
    *,
    client_key: str,
    ttl_sec: float | None = None,
  ) -> str:
    """Record a short-lived onset claim before issuing HTTP `302` redirect."""
    cid = self._upsert_local_claim(
      server_url,
      account,
      claim_id=self.redirect_claim_id_for(account, client_key),
      kind="xtream_redirect",
      slots=1,
      ttl_sec=ttl_sec,
      default_ttl_sec=self._redirect_ttl_sec,
    )
    if cid:
      self._schedule_reconcile(
        self._tuner_key(server_url, account),
        server_url,
        account,
        kind="onset",
        delay_sec=self._onset_settle_sec,
      )
    return cid

  def acquire_validator_claim(
    self,
    server_url: str,
    account: UserAccount,
    *,
    slots: int = 1,
    ttl_sec: float | None = None,
  ) -> str:
    """Acquire or update this process's validation claim in shared state."""
    return self._upsert_local_claim(
      server_url,
      account,
      claim_id=self.validator_claim_id_for(account),
      kind="validator",
      slots=slots,
      ttl_sec=ttl_sec,
      default_ttl_sec=self._bellhop_claim_ttl_sec,
    )

  def release_validator_claim(
    self,
    server_url: str,
    account: UserAccount,
  ) -> bool:
    """Release this process's active validator claim."""
    return self._release_local_claim(
      server_url,
      account,
      claim_id=self.validator_claim_id_for(account),
    )

  def invalidate_upstream(self, *, tuner_key: str | None = None) -> None:
    """Clear cached upstream `user_info` for one key or all tuners."""
    self._store.invalidate_upstream(now=self._clock(), tuner_key=tuner_key)

  def invalidate_upstream_for(
    self, server_url: str, account: UserAccount
  ) -> None:
    """Clear cached upstream `user_info` for a single account tuner key."""
    tkey = self._tuner_key(server_url, account)
    if tkey:
      self._store.invalidate_upstream(now=self._clock(), tuner_key=tkey)

  async def close(self) -> None:
    """Cancel background tasks and release this instance's active claims."""
    reconcile_tasks = list(self._reconcile_tasks.values())
    self._reconcile_tasks.clear()
    self._reconcile_deadlines.clear()
    self._reconcile_context.clear()
    self._reconcile_wake_events.clear()
    inflight_tasks = list(self._inflight.values())
    self._inflight.clear()
    all_tasks = [*reconcile_tasks, *inflight_tasks]
    for task in all_tasks:
      if not task.done():
        task.cancel()
    if all_tasks:
      await asyncio.gather(*all_tasks, return_exceptions=True)
    with contextlib.suppress(OSError):
      self._store.release_instance(
        self.instance_id,
        now=self._clock(),
        teardown_settle_sec=self._teardown_window_sec,
      )

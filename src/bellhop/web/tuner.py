"""Per-account single-tuner coordination and HLS relay state management."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import re
import secrets
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urljoin

from bellhop.common.api_contracts import TunerActiveInfoDict
from bellhop.common.http_utils import (
  UpstreamTargetBlockedError,
  validate_upstream_url,
)

__all__ = [
  "HLS_ASSET_TTL_SEC",
  "HLS_MAX_ASSETS",
  "HLS_SESSION_LEASE_SEC",
  "HLS_URI_ATTR_RE",
  "ActiveTunerSession",
  "HlsRelayState",
  "TunerSessionManager",
  "rewrite_hls_manifest",
  "to_hls_url",
]

HLS_URI_ATTR_RE = re.compile(r'URI="([^"]+)"')
HLS_ASSET_TTL_SEC = 300.0
HLS_MAX_ASSETS = 1024
HLS_SESSION_LEASE_SEC = 20.0
_PREEMPTED_HLS_TTL_SEC = 120.0


def to_hls_url(direct_source: str) -> str:
  """Normalize an upstream stream URL to its `.m3u8` HLS variant."""
  if ".m3u8" in direct_source.lower():
    return direct_source
  if re.search(r"\.ts(?:\?|$)", direct_source, flags=re.IGNORECASE):
    return re.sub(
      r"\.ts(\?.*)?$", r".m3u8\1", direct_source, flags=re.IGNORECASE
    )
  return f"{direct_source.rstrip('/')}.m3u8"


def rewrite_hls_manifest(
  manifest_text: str,
  base_url: str,
  channel_ref: str | int,
  *,
  register_asset: Callable[[str], str],
) -> str:
  """Rewrite relative and absolute URIs in an M3U8 manifest to tokens."""
  out_lines: list[str] = []
  ref_q = quote(str(channel_ref), safe="")

  def _proxy_uri(raw_uri: str) -> str | None:
    resolved = urljoin(base_url, raw_uri.strip())
    tok = register_asset(resolved)
    if not tok:
      return None
    return f"/api/hls/{ref_q}/asset?u={tok}"

  for raw_line in manifest_text.splitlines():
    stripped = raw_line.strip()
    if not stripped:
      out_lines.append("")
      continue
    if stripped.startswith("#"):
      if 'URI="' in stripped:
        blocked = False

        def _replace_attr(m: re.Match[str]) -> str:
          nonlocal blocked
          proxied = _proxy_uri(m.group(1))
          if proxied is None:
            blocked = True
            return m.group(0)
          return f'URI="{proxied}"'

        rewritten_tag = HLS_URI_ATTR_RE.sub(_replace_attr, stripped)
        if blocked:
          continue
        out_lines.append(rewritten_tag)
      else:
        out_lines.append(stripped)
      continue
    proxied_line = _proxy_uri(stripped)
    if proxied_line is None:
      continue
    out_lines.append(proxied_line)

  return "\n".join(out_lines) + "\n"


@dataclass(slots=True)
class ActiveTunerSession:
  """Live-stream relay session currently holding the single upstream tuner."""

  session_id: int
  chno: int
  channel_name: str
  mode: str
  started_at: float
  channel_id: str = ""
  client_id: str = ""
  tune_token: str = ""
  lease_expires_at: float | None = None
  cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
  closed_event: asyncio.Event = field(default_factory=asyncio.Event)
  task: asyncio.Task[Any] | None = None

  def __post_init__(self) -> None:
    if not self.channel_id:
      self.channel_id = f"ch-{self.chno}"

  def is_expired(self, now: float) -> bool:
    return self.closed_event.is_set() or (
      self.lease_expires_at is not None and now >= self.lease_expires_at
    )


class TunerSessionManager:
  """Coordinate single-tuner handoffs for `max_connections=1` streams."""

  def __init__(
    self,
    settle_sec: float = 0.18,
    *,
    clock: Callable[[], float] = time.time,
  ) -> None:
    self.settle_sec = max(0.0, settle_sec)
    self._clock = clock
    self._lock = asyncio.Lock()
    self._seq = 0
    self._wait_ticket = 0
    self._pending_settle = False
    self._active: ActiveTunerSession | None = None
    self._preempted_hls_tunes: dict[tuple[str, str, str], float] = {}

  def _prune_preempted_locked(self, now: float) -> None:
    for key, exp in list(self._preempted_hls_tunes.items()):
      if exp <= now:
        self._preempted_hls_tunes.pop(key, None)

  @staticmethod
  def _cancelled_dummy(
    *,
    chno: int,
    channel_id: str = "",
    channel_name: str,
    mode: str,
    client_id: str,
    now: float,
  ) -> ActiveTunerSession:
    dummy = ActiveTunerSession(
      session_id=0,
      chno=chno,
      channel_id=channel_id,
      channel_name=channel_name,
      mode=mode,
      started_at=now,
      client_id=client_id,
    )
    dummy.cancel_event.set()
    dummy.closed_event.set()
    return dummy

  @property
  def active_info(self) -> TunerActiveInfoDict | None:
    s = self._active
    if s is None or s.is_expired(self._clock()):
      return None
    return {
      "session_id": s.session_id,
      "channel_id": s.channel_id,
      "chno": s.chno,
      "channel_name": s.channel_name,
      "mode": s.mode,
      "uptime_sec": round(max(0.0, self._clock() - s.started_at), 1),
    }

  async def _acquire_new_locked(
    self,
    *,
    chno: int,
    eff_cid: str,
    channel_name: str,
    mode: str,
    client_id: str,
    tune_token: str,
    lease_ttl_sec: float | None,
    task: asyncio.Task[Any] | None,
    my_ticket: int,
    is_disconnected: Callable[[], bool] | None,
    pre_check: Callable[[], None] | None = None,
  ) -> ActiveTunerSession | None:
    await self._close_active_locked()
    if pre_check is not None:
      pre_check()
    if my_ticket != self._wait_ticket or (
      is_disconnected is not None and is_disconnected()
    ):
      return None
    if self._pending_settle and self.settle_sec > 0:
      self._pending_settle = False
      await asyncio.sleep(self.settle_sec)
      if my_ticket != self._wait_ticket or (
        is_disconnected is not None and is_disconnected()
      ):
        return None
    self._pending_settle = False
    self._seq += 1
    now = self._clock()
    session = ActiveTunerSession(
      session_id=self._seq,
      chno=chno,
      channel_id=eff_cid,
      channel_name=channel_name,
      mode=mode,
      started_at=now,
      client_id=client_id,
      tune_token=tune_token,
      lease_expires_at=(
        now + lease_ttl_sec if lease_ttl_sec is not None else None
      ),
      task=task,
    )
    self._active = session
    return session

  async def preempt_and_acquire(
    self,
    chno: int,
    channel_name: str,
    mode: str = "mpegts",
    task: asyncio.Task[Any] | None = None,
    client_id: str = "",
    *,
    channel_id: str = "",
    tune_token: str = "",
    lease_ttl_sec: float | None = None,
    is_disconnected: Callable[[], bool] | None = None,
    on_preempt: Callable[[], None] | None = None,
  ) -> ActiveTunerSession:
    eff_cid = channel_id or f"ch-{chno}"
    self._wait_ticket += 1
    my_ticket = self._wait_ticket
    async with self._lock:
      session = await self._acquire_new_locked(
        chno=chno,
        eff_cid=eff_cid,
        channel_name=channel_name,
        mode=mode,
        client_id=client_id,
        tune_token=tune_token,
        lease_ttl_sec=lease_ttl_sec,
        task=task,
        my_ticket=my_ticket,
        is_disconnected=is_disconnected,
        pre_check=on_preempt,
      )
      if session is None:
        return self._cancelled_dummy(
          chno=chno,
          channel_id=eff_cid,
          channel_name=channel_name,
          mode=mode,
          client_id=client_id,
          now=self._clock(),
        )
      return session

  async def acquire_or_renew_hls(
    self,
    *,
    chno: int,
    channel_name: str,
    channel_id: str = "",
    client_id: str = "",
    tune_token: str = "",
    lease_ttl_sec: float = HLS_SESSION_LEASE_SEC,
    task: asyncio.Task[Any] | None = None,
    is_disconnected: Callable[[], bool] | None = None,
    on_preempt: Callable[[str], None] | None = None,
  ) -> tuple[ActiveTunerSession | None, bool]:
    """Acquire or renew an HLS lease without preempting a newer viewer."""
    eff_cid = channel_id or f"ch-{chno}"
    if tune_token:
      exp = self._preempted_hls_tunes.get((client_id, eff_cid, tune_token))
      if exp is not None and exp > self._clock():
        return None, False
    self._wait_ticket += 1
    my_ticket = self._wait_ticket
    async with self._lock:
      now = self._clock()
      self._prune_preempted_locked(now)
      if (
        tune_token
        and (client_id, eff_cid, tune_token) in self._preempted_hls_tunes
      ):
        return None, False
      cur = self._active
      if (
        cur is not None
        and not cur.is_expired(now)
        and cur.mode == "hls"
        and cur.channel_id == eff_cid
        and cur.client_id == client_id
        and cur.tune_token == tune_token
      ):
        cur.lease_expires_at = now + lease_ttl_sec
        cur.task = task
        return cur, False

      session = await self._acquire_new_locked(
        chno=chno,
        eff_cid=eff_cid,
        channel_name=channel_name,
        mode="hls",
        client_id=client_id,
        tune_token=tune_token,
        lease_ttl_sec=lease_ttl_sec,
        task=task,
        my_ticket=my_ticket,
        is_disconnected=is_disconnected,
        pre_check=(lambda: on_preempt(eff_cid)) if on_preempt else None,
      )
      if session is None:
        return None, False
      return session, True

  def active_session_id(
    self, *, mode: str | None = None, channel_id: str | None = None
  ) -> str:
    """Return active session ID matching optional mode/channel, or `''`."""
    s = self._active
    if s is None or s.is_expired(self._clock()):
      return ""
    if mode is not None and s.mode != mode:
      return ""
    if channel_id is not None and s.channel_id != channel_id:
      return ""
    return str(s.session_id)

  def touch_hls_lease(
    self,
    channel_id: str | int,
    *,
    lease_ttl_sec: float = HLS_SESSION_LEASE_SEC,
  ) -> bool:
    """Extend active HLS lease; return `False` if expired or preempted."""
    s = self._active
    now = self._clock()
    if s is None or s.is_expired(now):
      return False
    eff_cid = f"ch-{channel_id}" if isinstance(channel_id, int) else channel_id
    if s.mode != "hls" or s.channel_id != eff_cid:
      return False
    s.lease_expires_at = now + lease_ttl_sec
    return True

  async def release_all(self, *, client_id: str | None = None) -> bool:
    async with self._lock:
      now = self._clock()
      if (
        client_id
        and self._active is not None
        and not self._active.is_expired(now)
        and self._active.client_id
        and self._active.client_id != client_id
      ):
        return False
      return await self._close_active_locked()

  async def mark_closed(self, session: ActiveTunerSession) -> None:
    session.closed_event.set()
    if self._active is session:
      self._active = None

  async def _close_active_locked(self) -> bool:
    now = self._clock()
    self._prune_preempted_locked(now)
    prev = self._active
    if prev is None or prev.closed_event.is_set():
      self._active = None
      return False
    if prev.lease_expires_at is not None and now >= prev.lease_expires_at:
      prev.cancel_event.set()
      if prev.task is not None and not prev.task.done():
        prev.task.cancel()
      prev.closed_event.set()
      self._active = None
      return False

    if prev.mode == "hls" and prev.tune_token:
      self._preempted_hls_tunes[
        (prev.client_id, prev.channel_id, prev.tune_token)
      ] = now + _PREEMPTED_HLS_TTL_SEC
    prev.cancel_event.set()
    if prev.task is not None and not prev.task.done():
      prev.task.cancel()
    if prev.mode == "hls" and (prev.task is None or prev.task.done()):
      prev.closed_event.set()
    else:
      with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(prev.closed_event.wait(), timeout=1.5)
    self._active = None
    self._pending_settle = True
    return True


class HlsRelayState:
  """Per-account HLS edge-URL affinity cache and opaque segment token store."""

  def __init__(
    self,
    *,
    clock: Callable[[], float] = time.time,
    asset_ttl_sec: float = HLS_ASSET_TTL_SEC,
    max_assets: int = HLS_MAX_ASSETS,
  ) -> None:
    self._clock = clock
    self._asset_ttl_sec = asset_ttl_sec
    self._max_assets = max_assets
    # Per-account HLS edge cache: (account_id, channel_id) -> (url, ts)
    self._edge_urls: dict[tuple[str, str], tuple[str, float]] = {}
    self._owner_clients: dict[str, str] = {}
    self._secret: bytes = secrets.token_bytes(32)
    # token -> (account_id, channel_id, resolved_url, expires_at)
    self._assets: dict[str, tuple[str, str, str, float]] = {}

  def set_owner_client(self, account_id: str, client_id: str) -> None:
    self._owner_clients[account_id] = client_id

  def owner_client(self, account_id: str) -> str:
    return self._owner_clients.get(account_id, "")

  def peek_edge_url(self, account_id: str, channel_id: str) -> str | None:
    edge = self._edge_urls.get((account_id, channel_id))
    return edge[0] if edge is not None else None

  def get_edge_url(
    self, account_id: str, channel_id: str, *, max_age_sec: float = 60.0
  ) -> str | None:
    cached = self._edge_urls.get((account_id, channel_id))
    if cached is None:
      return None
    edge_url, ts = cached
    if self._clock() - ts < max_age_sec:
      return edge_url
    self._edge_urls.pop((account_id, channel_id), None)
    return None

  def set_edge_url(self, account_id: str, channel_id: str, url: str) -> None:
    self._edge_urls[(account_id, channel_id)] = (url, self._clock())

  def pop_edge_url(self, account_id: str, channel_id: str) -> None:
    self._edge_urls.pop((account_id, channel_id), None)

  def clear_account(self, account_id: str) -> None:
    for aid, cid in list(self._edge_urls):
      if aid == account_id:
        self._edge_urls.pop((aid, cid), None)
    for tok, (asset_aid, _cid, _u, _exp) in list(self._assets.items()):
      if asset_aid == account_id:
        self._assets.pop(tok, None)
    self._owner_clients.pop(account_id, None)

  def prune_other_channels(self, account_id: str, channel_id: str) -> None:
    for aid, other_cid in list(self._edge_urls):
      if aid == account_id and other_cid != channel_id:
        self._edge_urls.pop((aid, other_cid), None)
    for tok, (asset_aid, asset_cid, _u, _exp) in list(self._assets.items()):
      if asset_aid == account_id and asset_cid != channel_id:
        self._assets.pop(tok, None)

  def register_asset(
    self,
    account_id: str,
    channel_id: str,
    resolved_url: str,
    *,
    allowed_private_origins: Collection[tuple[str, int]],
  ) -> str:
    """Register an HTTP(S) HLS URL and return its opaque relay token."""
    try:
      validate_upstream_url(
        resolved_url, allowed_private_origins=allowed_private_origins
      )
    except (UpstreamTargetBlockedError, ValueError):
      return ""
    now = self._clock()
    if len(self._assets) >= self._max_assets:
      for k, (_aid, _cid, _u, exp) in list(self._assets.items()):
        if exp <= now:
          self._assets.pop(k, None)
      if len(self._assets) >= self._max_assets:
        oldest_k = next(iter(self._assets))
        self._assets.pop(oldest_k, None)
    tok = hmac.new(
      self._secret,
      f"{account_id}:{channel_id}:{resolved_url}".encode(),
      hashlib.sha256,
    ).hexdigest()[:24]
    self._assets[tok] = (
      account_id,
      channel_id,
      resolved_url,
      now + self._asset_ttl_sec,
    )
    return tok

  def resolve_asset(
    self,
    account_id: str,
    channel_id: str,
    token: str,
  ) -> str | None:
    """Resolve an opaque HLS asset token scoped to `(account, channel_id)`."""
    entry = self._assets.get(token)
    if entry is None:
      return None
    entry_aid, entry_cid, resolved_url, exp = entry
    now = self._clock()
    if exp <= now:
      self._assets.pop(token, None)
      return None
    if entry_aid != account_id or entry_cid != channel_id:
      return None
    self._assets[token] = (
      account_id,
      channel_id,
      resolved_url,
      now + self._asset_ttl_sec,
    )
    return resolved_url

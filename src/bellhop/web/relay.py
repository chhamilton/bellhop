"""Single-tuner MPEG-TS/HLS relay, claim tracking, and `/black.ts` failover."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Protocol

import aiohttp
from aiohttp import web

from bellhop.common.accounts import UserAccount, build_upstream_stream_url
from bellhop.common.export_bundle import ExportMissingChannelRecord
from bellhop.common.http_utils import (
  UPSTREAM_ERRORS,
  UpstreamTargetBlockedError,
  bytes_response,
  extract_explicit_private_origins,
  json_response,
  open_upstream_url,
  redact_url_secrets,
)
from bellhop.common.text_utils import (
  has_account_error_marker,
  has_channel_offline_marker,
  is_account_error_placeholder_url,
  is_channel_offline_placeholder_url,
)
from bellhop.common.tuner_usage import (
  DEFAULT_BELLHOP_CLAIM_TTL_SEC,
  TunerUsageTracker,
)
from bellhop.web.auth import WebAuthManager
from bellhop.web.http_helpers import (
  Handler,
  bind_route,
  require_request_context,
)
from bellhop.web.store import LineupGuideStore, LineupSnapshot, WebChannel
from bellhop.web.tuner import (
  HLS_SESSION_LEASE_SEC,
  HlsRelayState,
  TunerSessionManager,
  rewrite_hls_manifest,
)
from bellhop.web.tuner import to_hls_url as _to_hls_url

logger = logging.getLogger("bellhop.web")

HLS_TUNER_CLAIM_TTL_SEC = max(
  DEFAULT_BELLHOP_CLAIM_TTL_SEC, HLS_SESSION_LEASE_SEC + 10.0
)
PLAYBACK_FAILOVER_MAX_CANDIDATES = 5
PLAYBACK_FAILOVER_TIME_BUDGET_SEC = 12.0
PLAYBACK_OFFLINE_WAIT_TIMEOUT_SEC = 5.0


@dataclass(slots=True)
class FailoverLoopState:
  """Tracks candidate errors and offline placeholder observations per batch."""

  last_err: str
  black_ts_failed_sids: list[int] = field(default_factory=list)
  saw_black_ts: bool = False
  non_black_failed: bool = False
  tried_count: int = 0

  def record_black(self, cand_sid: int, err: str) -> None:
    self.saw_black_ts = True
    if cand_sid > 0 and cand_sid not in self.black_ts_failed_sids:
      self.black_ts_failed_sids.append(cand_sid)
    self.last_err = err

  def record_non_black(self, err: str) -> None:
    self.non_black_failed = True
    self.last_err = err


class RelayRouteHost(Protocol):
  """Minimal `WebGuideApp` surface required by stream relay routes."""

  auth: WebAuthManager
  store: LineupGuideStore
  write_timeout_sec: float
  _clock: Callable[[], float]
  _hls: HlsRelayState
  _tuner_usage: TunerUsageTracker | None
  _upstream_server_url: str
  _upstream_stream_format: str
  _upstream_config_provider: Callable[[], tuple[str, str]] | None
  _active_web_accounts: dict[str, UserAccount]
  _last_claim_renew_at: dict[str, float]
  _playback_failover_handler: (
    Callable[[str, tuple[int, ...], int | None], Awaitable[tuple[bool, bool]]]
    | None
  )
  _failover_cursor: dict[tuple[str, str, str], int]
  _failover_batch_failed_sids: dict[tuple[str, str, str], list[int]]
  _failover_cursor_loaded_at: dict[str, float]

  @property
  def client(self) -> aiohttp.ClientSession: ...

  def tuner_for(self, account_id: str) -> TunerSessionManager: ...
  def _requested_lineup_key(self, request: web.Request) -> str: ...
  async def _resolve_web_channel(
    self, raw_ref: str, lineup_key: str
  ) -> WebChannel | None: ...
  def _spawn_failover_task(
    self, awaitable: Awaitable[object]
  ) -> asyncio.Task[object]: ...


def upstream_settings(host: RelayRouteHost) -> tuple[str, str]:
  """Return active upstream `(server_url, stream_format)` settings."""
  if host._upstream_config_provider is not None:
    return host._upstream_config_provider()
  return host._upstream_server_url, host._upstream_stream_format


def record_web_claim(
  host: RelayRouteHost,
  account: UserAccount,
  *,
  session_token: str,
  ttl_sec: float | None = None,
) -> None:
  """Record a `web_relay` claim in `TunerUsageTracker` when configured."""
  if host._tuner_usage is None:
    return
  server_url, _ = upstream_settings(host)
  try:
    cid = host._tuner_usage.record_web_relay(
      server_url,
      account,
      session_token=session_token,
      ttl_sec=ttl_sec,
    )
    if cid:
      host._active_web_accounts[account.account_id] = account
      host._last_claim_renew_at[account.account_id] = host._clock()
  except OSError as exc:
    logger.warning("Failed recording web tuner claim: %s", exc)


def renew_web_claim(
  host: RelayRouteHost,
  account: UserAccount,
  *,
  session_token: str = "",
  ttl_sec: float | None = None,
  min_interval_sec: float = 0.0,
) -> None:
  """Renew an active `web_relay` claim, re-recording if missing."""
  if host._tuner_usage is None:
    return
  now = host._clock()
  if min_interval_sec > 0.0:
    last = host._last_claim_renew_at.get(account.account_id, 0.0)
    if (now - last) < min_interval_sec:
      return
  server_url, _ = upstream_settings(host)
  try:
    renewed = host._tuner_usage.renew_web_relay(
      server_url,
      account,
      session_token=session_token,
      ttl_sec=ttl_sec,
    )
    if not renewed and session_token:
      cid = host._tuner_usage.record_web_relay(
        server_url,
        account,
        session_token=session_token,
        ttl_sec=ttl_sec,
      )
      renewed = bool(cid)
    if renewed:
      host._active_web_accounts[account.account_id] = account
      host._last_claim_renew_at[account.account_id] = now
  except OSError as exc:
    logger.warning("Failed renewing web tuner claim: %s", exc)


def release_web_claim(
  host: RelayRouteHost,
  account: UserAccount,
  *,
  session_token: str = "",
  schedule_teardown: bool = True,
) -> None:
  """Release a `web_relay` claim in `TunerUsageTracker` when configured."""
  if host._tuner_usage is None:
    return
  server_url, _ = upstream_settings(host)
  try:
    released = host._tuner_usage.release_web_relay(
      server_url,
      account,
      session_token=session_token,
      schedule_teardown=schedule_teardown,
    )
    if released or not session_token:
      host._active_web_accounts.pop(account.account_id, None)
      host._last_claim_renew_at.pop(account.account_id, None)
  except OSError as exc:
    logger.warning("Failed releasing web tuner claim: %s", exc)


def candidate_entries_for(
  host: RelayRouteHost,
  ch: WebChannel,
  account: UserAccount | None = None,
) -> list[tuple[int, str]]:
  """Build deduplicated `(stream_id, url)` candidates for a channel."""
  entries: list[tuple[int, str]] = []
  seen_urls: set[str] = set()
  server_url, stream_format = upstream_settings(host)
  if (
    server_url
    and account is not None
    and account.upstream_username
    and account.upstream_password
  ):
    seen_ids: set[int] = set()
    for sid in (ch.stream_id, *ch.fallback_stream_ids):
      if sid <= 0 or sid in seen_ids:
        continue
      seen_ids.add(sid)
      built = build_upstream_stream_url(
        server_url,
        account.upstream_username,
        account.upstream_password,
        sid,
        ext=stream_format,
      )
      if built and built not in seen_urls:
        seen_urls.add(built)
        entries.append((sid, built))
  raw_pairs: list[tuple[int, str]] = [(ch.stream_id, ch.direct_source)]
  for idx, u in enumerate(ch.fallback_sources):
    fb_sid = (
      ch.fallback_stream_ids[idx] if idx < len(ch.fallback_stream_ids) else 0
    )
    raw_pairs.append((fb_sid, u))
  for sid, u in raw_pairs:
    if u and "***" not in u and u not in seen_urls:
      seen_urls.add(u)
      entries.append((sid if sid > 0 else 0, u))
  return entries


def is_cached_account_inactive(
  host: RelayRouteHost, server_url: str, account: UserAccount | None
) -> bool:
  """Return `True` when local tuner cache reports an inactive account."""
  if host._tuner_usage is None or account is None or not server_url:
    return False
  snap = host._tuner_usage.get_local_usage(server_url, account)
  if snap.upstream is None:
    return False
  return snap.upstream.status.strip().lower() not in {
    "active",
    "unknown",
    "",
  }


def sync_failover_cursor_snapshot(
  host: RelayRouteHost, lkey: str, loaded_at: float
) -> None:
  """Clear per-lineup failover rotation state when a new bundle loads."""
  prev = host._failover_cursor_loaded_at.get(lkey)
  if prev != loaded_at:
    host._failover_cursor_loaded_at[lkey] = loaded_at
    if prev is not None:
      stale = [
        k
        for k in (
          *host._failover_cursor,
          *host._failover_batch_failed_sids,
        )
        if k[0] == lkey
      ]
      for k in stale:
        host._failover_cursor.pop(k, None)
        host._failover_batch_failed_sids.pop(k, None)


def _merge_pending_failed_sids(
  host: RelayRouteHost,
  cursor_key: tuple[str, str, str],
  current_sids: Sequence[int],
  *,
  clear: bool,
) -> list[int]:
  prior = (
    host._failover_batch_failed_sids.pop(cursor_key, ())
    if clear
    else host._failover_batch_failed_sids.get(cursor_key, ())
  )
  merged: list[int] = []
  for sid in (*prior, *current_sids):
    if sid > 0 and sid not in merged:
      merged.append(sid)
  if not clear:
    if merged:
      host._failover_batch_failed_sids[cursor_key] = merged
    else:
      host._failover_batch_failed_sids.pop(cursor_key, None)
  return merged


def _select_failover_batch(
  host: RelayRouteHost,
  lkey: str,
  account_id: str,
  cid: str,
  cand_entries: Sequence[tuple[int, str]],
) -> tuple[int, list[tuple[int, str]]]:
  total = len(cand_entries)
  if total == 0:
    return 0, []
  key = (lkey, account_id, cid)
  start_idx = host._failover_cursor.get(key, 0)
  if start_idx < 0 or start_idx >= total:
    start_idx = 0
  return start_idx, list(
    cand_entries[start_idx : start_idx + PLAYBACK_FAILOVER_MAX_CANDIDATES]
  )


def _match_missing_offline_in_snapshot(
  snap: LineupSnapshot,
  refs: Sequence[str],
  *,
  allow_chno: bool = True,
) -> ExportMissingChannelRecord | None:
  for ref in refs:
    cleaned = ref.strip()
    if not cleaned:
      continue
    for item in snap.missing_channels:
      if item.status != "failed_validation":
        continue
      if item.channel_id and item.channel_id == cleaned:
        return item
      if allow_chno and cleaned.isdigit() and item.chno == int(cleaned):
        return item
  return None


async def _find_missing_offline_channel(
  host: RelayRouteHost,
  lkey: str,
  primary_snap: LineupSnapshot,
  refs: Sequence[str],
) -> ExportMissingChannelRecord | None:
  direct = _match_missing_offline_in_snapshot(primary_snap, refs)
  if direct is not None:
    return direct
  all_snaps = await asyncio.to_thread(host.store.get_all_snapshots)
  for opt_key, other_snap in all_snaps.items():
    if not opt_key or opt_key == lkey:
      continue
    matched = _match_missing_offline_in_snapshot(
      other_snap, refs, allow_chno=False
    )
    if matched is not None:
      return matched
  return None


def _offline_stream_response(
  message: str,
  *,
  chno: int,
  channel_offline: bool,
  status: HTTPStatus,
) -> web.Response:
  return json_response(
    {
      "error": message,
      "code": "stream_offline",
      "channel_offline": channel_offline,
      "chno": chno,
    },
    status=status,
    headers={"X-Bellhop-Error": "stream_offline"},
  )


async def _resolve_stream_target(
  host: RelayRouteHost,
  refs: Sequence[str],
  lkey: str,
  account: UserAccount,
  *,
  not_found_error: str,
) -> tuple[WebChannel, list[tuple[int, str]]] | web.Response:
  snap = await host.store.async_get_snapshot(lineup_key=lkey)
  sync_failover_cursor_snapshot(host, lkey, snap.loaded_at)
  ch: WebChannel | None = None
  for ref in refs:
    ch = await host._resolve_web_channel(ref, lkey)
    if ch is not None:
      break
  if ch is None:
    missing_match = await _find_missing_offline_channel(host, lkey, snap, refs)
    if missing_match is not None:
      return _offline_stream_response(
        "Channel is currently offline",
        chno=missing_match.chno,
        channel_offline=True,
        status=HTTPStatus.GONE,
      )
    return json_response(
      {"error": not_found_error}, status=HTTPStatus.NOT_FOUND
    )
  cand_entries = candidate_entries_for(host, ch, account)
  if not cand_entries:
    return json_response(
      {"error": not_found_error}, status=HTTPStatus.NOT_FOUND
    )
  return ch, cand_entries


def _schedule_failover_persist(
  host: RelayRouteHost,
  channel_id: str,
  account: UserAccount | None,
  failed_sids: Sequence[int],
  active_sid: int | None,
) -> None:
  server_url, _ = upstream_settings(host)
  if (
    not failed_sids
    or host._playback_failover_handler is None
    or is_cached_account_inactive(host, server_url, account)
  ):
    return
  host._spawn_failover_task(
    host._playback_failover_handler(
      channel_id,
      tuple(failed_sids),
      active_sid if (active_sid and active_sid > 0) else None,
    )
  )


async def _finalize_stream_failover(
  host: RelayRouteHost,
  lkey: str,
  account_id: str,
  ch: WebChannel,
  account: UserAccount | None,
  *,
  cand_entries: Sequence[tuple[int, str]],
  start_idx: int,
  loop_state: FailoverLoopState,
) -> web.Response:
  all_tried_black = loop_state.saw_black_ts and not loop_state.non_black_failed
  next_idx = start_idx + loop_state.tried_count
  exhausted_all = next_idx >= len(cand_entries)
  cursor_key = (lkey, account_id, ch.channel_id)
  server_url, _ = upstream_settings(host)
  handler = host._playback_failover_handler
  merged_failed = _merge_pending_failed_sids(
    host, cursor_key, loop_state.black_ts_failed_sids, clear=exhausted_all
  )
  can_persist = (
    bool(merged_failed)
    and handler is not None
    and not is_cached_account_inactive(host, server_url, account)
  )
  if exhausted_all:
    host._failover_cursor.pop(cursor_key, None)
  else:
    host._failover_cursor[cursor_key] = next_idx

  if can_persist and handler is not None and exhausted_all and all_tried_black:
    task = host._spawn_failover_task(
      handler(ch.channel_id, tuple(merged_failed), None)
    )
    try:
      raw_res = await asyncio.wait_for(
        asyncio.shield(task),
        timeout=PLAYBACK_OFFLINE_WAIT_TIMEOUT_SEC,
      )
      if isinstance(raw_res, tuple) and len(raw_res) == 2:
        ok, channel_offline = bool(raw_res[0]), bool(raw_res[1])
      else:
        ok, channel_offline = False, False
    except Exception as exc:
      logger.warning(
        "Inline offline failover check failed for %s: %s",
        ch.channel_id,
        exc,
      )
      ok, channel_offline = False, False
    if ok and channel_offline:
      return _offline_stream_response(
        "Channel is currently offline",
        chno=ch.chno,
        channel_offline=True,
        status=HTTPStatus.GONE,
      )
    return _offline_stream_response(
      "Channel appears offline (black.ts placeholder)",
      chno=ch.chno,
      channel_offline=False,
      status=HTTPStatus.BAD_GATEWAY,
    )

  if exhausted_all and can_persist and handler is not None:
    host._spawn_failover_task(
      handler(ch.channel_id, tuple(merged_failed), None)
    )
  if not exhausted_all:
    return json_response(
      {
        "error": loop_state.last_err,
        "code": "failover_batch_exhausted",
        "chno": ch.chno,
      },
      status=HTTPStatus.BAD_GATEWAY,
    )
  if all_tried_black:
    return _offline_stream_response(
      "Channel appears offline (black.ts placeholder)",
      chno=ch.chno,
      channel_offline=False,
      status=HTTPStatus.BAD_GATEWAY,
    )
  return json_response(
    {"error": loop_state.last_err, "chno": ch.chno},
    status=HTTPStatus.BAD_GATEWAY,
  )


def _is_channel_offline_placeholder(
  final_url: str, headers: Mapping[str, str]
) -> bool:
  if is_account_error_placeholder_url(final_url):
    return False
  if is_channel_offline_placeholder_url(final_url):
    return True
  path_lower = final_url.split("?", 1)[0].lower()
  return bool(
    not path_lower.endswith(".m3u8")
    and headers.get("last-modified") is not None
    and headers.get("etag") is not None
    and headers.get("content-length") is not None
  )


def _is_request_disconnected(request: web.Request) -> bool:
  return request.transport is None or request.transport.is_closing()


def _allowed_private_origins_for(
  host: RelayRouteHost,
  ch: WebChannel | None,
  account: UserAccount | None = None,
) -> frozenset[tuple[str, int]]:
  if ch is None:
    return frozenset()
  urls = [url for _, url in candidate_entries_for(host, ch, account)]
  if account is not None and (
    edge_url := host._hls.peek_edge_url(account.account_id, ch.channel_id)
  ):
    urls.append(edge_url)
  return extract_explicit_private_origins(urls)


def register_hls_asset(
  host: RelayRouteHost,
  ch: WebChannel,
  account: UserAccount,
  resolved_url: str,
) -> str:
  """Register an HTTP(S) HLS URL and return its opaque relay token."""
  return host._hls.register_asset(
    account.account_id,
    ch.channel_id,
    resolved_url,
    allowed_private_origins=_allowed_private_origins_for(host, ch, account),
  )


async def _stream_chunked_response(
  host: RelayRouteHost,
  request: web.Request,
  upstream_resp: aiohttp.ClientResponse,
  *,
  headers: Mapping[str, str],
  chunk_size: int,
  cancel_event: asyncio.Event | None = None,
  on_started: Callable[[web.StreamResponse], None] | None = None,
  on_heartbeat: Callable[[], None] | None = None,
) -> web.StreamResponse:
  response = web.StreamResponse(status=HTTPStatus.OK, headers=headers)
  response.enable_chunked_encoding()
  if on_started is not None:
    on_started(response)
  await asyncio.wait_for(
    response.prepare(request), timeout=host.write_timeout_sec
  )
  last_hb = host._clock()
  async for chunk in upstream_resp.content.iter_chunked(chunk_size):
    if cancel_event is not None and cancel_event.is_set():
      break
    await asyncio.wait_for(
      response.write(chunk), timeout=host.write_timeout_sec
    )
    if on_heartbeat is not None:
      now = host._clock()
      if (now - last_hb) >= 10.0:
        last_hb = now
        on_heartbeat()
  await asyncio.wait_for(response.write_eof(), timeout=host.write_timeout_sec)
  return response


async def _fetch_text(
  host: RelayRouteHost,
  url: str,
  *,
  allowed_private_origins: Collection[tuple[str, int]] = (),
) -> tuple[int, str, str]:
  """GET `url`, returning `(status, final_url, decoded_body)`."""
  async with open_upstream_url(
    host.client,
    url,
    allowed_private_origins=allowed_private_origins,
  ) as resp:
    body = await resp.read()
    return resp.status, str(resp.url), body.decode("utf-8", errors="replace")


def _manifest_response(manifest: str) -> web.Response:
  return bytes_response(
    manifest.encode("utf-8"), "application/vnd.apple.mpegurl; charset=utf-8"
  )


async def handle_tuner_release(
  host: RelayRouteHost, request: web.Request
) -> web.StreamResponse:
  """Release active relay sessions matching the caller and client ID."""
  session, account = require_request_context(request)
  account_id = session.account_id
  tuner = host.tuner_for(account_id)
  client_id = request.query.get("client", "").strip() or None
  released = await tuner.release_all(client_id=client_id)
  owner_client = host._hls.owner_client(account_id)
  if released or (
    tuner.active_info is None
    and (not client_id or not owner_client or owner_client == client_id)
  ):
    host._hls.clear_account(account_id)
    release_web_claim(host, account)
  return json_response({"released": released})


async def handle_mpegts_stream(
  host: RelayRouteHost, request: web.Request
) -> web.StreamResponse:
  """Proxy a live MPEG-TS stream with rotating offline-placeholder failover."""
  session_ctx, account = require_request_context(request)
  account_id = session_ctx.account_id
  tuner = host.tuner_for(account_id)
  raw_ref = request.match_info["channel_ref"]
  stripped_ref = raw_ref[:-3] if raw_ref.lower().endswith(".ts") else raw_ref
  lkey = host._requested_lineup_key(request)
  client_id = request.query.get("client", "").strip()
  refs = (stripped_ref, raw_ref) if stripped_ref != raw_ref else (stripped_ref,)
  resolved = await _resolve_stream_target(
    host,
    refs,
    lkey,
    account,
    not_found_error=f"Channel {raw_ref} has no playable stream URL",
  )
  if isinstance(resolved, web.Response):
    return resolved
  ch, cand_entries = resolved

  if request.method == "HEAD":
    return bytes_response(b"", "video/mp2t")

  start_idx, batch_entries = _select_failover_batch(
    host, lkey, account_id, ch.channel_id, cand_entries
  )
  cursor_key = (lkey, account_id, ch.channel_id)
  allowed_origins = _allowed_private_origins_for(host, ch, account)
  session = await tuner.preempt_and_acquire(
    chno=ch.chno,
    channel_name=ch.name,
    mode="mpegts",
    task=asyncio.current_task(),
    client_id=client_id,
    channel_id=ch.channel_id,
    is_disconnected=lambda: _is_request_disconnected(request),
    on_preempt=lambda: host._hls.clear_account(account_id),
  )
  if session.cancel_event.is_set():
    if tuner.active_info is None:
      release_web_claim(host, account)
    return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)
  if host.auth.account_by_id(account_id) is None:
    await tuner.release_all()
    release_web_claim(host, account, schedule_teardown=False)
    return json_response(
      {"error": "Account removed"}, status=HTTPStatus.UNAUTHORIZED
    )

  session_tok = str(session.session_id)
  response: web.StreamResponse | None = None

  def _on_started(resp_obj: web.StreamResponse) -> None:
    nonlocal response
    response = resp_obj

  loop_state = FailoverLoopState(last_err="No candidate stream succeeded")
  preempted = False
  loop_t0 = host._clock()
  try:
    record_web_claim(host, account, session_token=session_tok)
    for idx, (cand_sid, target_url) in enumerate(batch_entries):
      if session.cancel_event.is_set():
        preempted = True
        break
      if (
        idx > 0
        and (host._clock() - loop_t0) >= PLAYBACK_FAILOVER_TIME_BUDGET_SEC
      ):
        break
      if idx > 0 and tuner.settle_sec > 0:
        await asyncio.sleep(tuner.settle_sec)
        if session.cancel_event.is_set():
          preempted = True
          break

      loop_state.tried_count += 1
      try:
        async with open_upstream_url(
          host.client,
          target_url,
          allowed_private_origins=allowed_origins,
        ) as resp:
          if session.cancel_event.is_set():
            preempted = True
            break
          final_url = str(resp.url)
          if resp.status not in (200, 206):
            loop_state.record_non_black(f"Upstream HTTP {resp.status}")
            continue
          if is_account_error_placeholder_url(final_url):
            loop_state.record_non_black(
              "Upstream returned account/connection error placeholder"
            )
            continue
          if _is_channel_offline_placeholder(final_url, resp.headers):
            loop_state.record_black(
              cand_sid, "Stream redirected to offline placeholder"
            )
            continue

          host._failover_cursor.pop(cursor_key, None)
          all_failed = _merge_pending_failed_sids(
            host, cursor_key, loop_state.black_ts_failed_sids, clear=True
          )
          if all_failed:
            _schedule_failover_persist(
              host,
              ch.channel_id,
              account,
              all_failed,
              cand_sid or None,
            )

          ctype = resp.headers.get("Content-Type") or "video/mp2t"
          if "mpegurl" in ctype.lower():
            ctype = "application/vnd.apple.mpegurl"
          elif "octet-stream" in ctype.lower():
            ctype = "video/mp2t"

          return await _stream_chunked_response(
            host,
            request,
            resp,
            headers={
              "Content-Type": ctype,
              "Cache-Control": "no-store, no-cache, must-revalidate",
              "Pragma": "no-cache",
              "X-Accel-Buffering": "no",
            },
            chunk_size=16384,
            cancel_event=session.cancel_event,
            on_started=_on_started,
            on_heartbeat=lambda: renew_web_claim(
              host, account, session_token=session_tok
            ),
          )
      except UpstreamTargetBlockedError as exc:
        logger.warning(
          "Blocked upstream stream target on ch %s: %s", ch.channel_id, exc
        )
        loop_state.record_non_black("Upstream target blocked by SSRF policy")
        if response is not None:
          return response
        continue
      except UPSTREAM_ERRORS as exc:
        logger.debug(
          "MPEG-TS candidate failed on ch %s: %s",
          ch.channel_id,
          redact_url_secrets(str(exc), secret=account.upstream_password),
        )
        loop_state.record_non_black("Upstream connection failed")
        if response is not None:
          return response
        continue

    if response is not None:
      return response
    if preempted or session.cancel_event.is_set():
      return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)
    return await _finalize_stream_failover(
      host,
      lkey,
      account_id,
      ch,
      account,
      cand_entries=cand_entries,
      start_idx=start_idx,
      loop_state=loop_state,
    )
  except (
    asyncio.CancelledError,
    asyncio.TimeoutError,
    ConnectionResetError,
    BrokenPipeError,
  ):
    # Preempted by another viewer (tuner handoff) or stalled/dead client.
    return response or web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)
  finally:
    try:
      release_web_claim(host, account, session_token=session_tok)
    finally:
      await tuner.mark_closed(session)


async def handle_hls_index(
  host: RelayRouteHost, request: web.Request
) -> web.StreamResponse:
  """Fetch, validate, and rewrite an HLS playlist with edge affinity."""
  session_ctx, account = require_request_context(request)
  account_id = session_ctx.account_id
  tuner = host.tuner_for(account_id)
  req_ref = request.match_info["channel_ref"]
  lkey = host._requested_lineup_key(request)
  client_id = request.query.get("client", "").strip()
  tune_token = request.query.get("t", "").strip()
  resolved = await _resolve_stream_target(
    host,
    (req_ref,),
    lkey,
    account,
    not_found_error=f"Channel {req_ref} not found",
  )
  if isinstance(resolved, web.Response):
    return resolved
  ch, cand_entries = resolved

  start_idx, batch_entries = _select_failover_batch(
    host, lkey, account_id, ch.channel_id, cand_entries
  )
  cursor_key = (lkey, account_id, ch.channel_id)
  allowed_origins = _allowed_private_origins_for(host, ch, account)
  session, is_new = await tuner.acquire_or_renew_hls(
    chno=ch.chno,
    channel_name=ch.name,
    channel_id=ch.channel_id,
    client_id=client_id,
    tune_token=tune_token,
    task=asyncio.current_task(),
    is_disconnected=lambda: _is_request_disconnected(request),
    on_preempt=lambda active_cid: host._hls.prune_other_channels(
      account_id, active_cid
    ),
  )
  if session is None or session.cancel_event.is_set():
    if tuner.active_info is None:
      release_web_claim(host, account)
    return json_response(
      {"error": "Stream preempted by another viewer"},
      status=HTTPStatus.SERVICE_UNAVAILABLE,
    )
  if host.auth.account_by_id(account_id) is None:
    await tuner.release_all()
    release_web_claim(host, account, schedule_teardown=False)
    return json_response(
      {"error": "Account removed"}, status=HTTPStatus.UNAUTHORIZED
    )
  session_tok = str(session.session_id)

  def _reg_asset(resolved_u: str) -> str:
    return register_hls_asset(host, ch, account, resolved_u)

  served_manifest = False
  channel_taken_offline = False
  try:
    if is_new:
      record_web_claim(
        host,
        account,
        session_token=session_tok,
        ttl_sec=HLS_TUNER_CLAIM_TTL_SEC,
      )
    else:
      renew_web_claim(
        host,
        account,
        session_token=session_tok,
        ttl_sec=HLS_TUNER_CLAIM_TTL_SEC,
        min_interval_sec=5.0,
      )
    if client_id:
      host._hls.set_owner_client(account_id, client_id)

    # 1. Reuse the cached edge playlist URL so 5s hls.js polls stay on one
    #    edge session for this account & station.
    edge_url = host._hls.get_edge_url(account_id, ch.channel_id)
    if edge_url is not None:
      try:
        status, final_url, text = await _fetch_text(
          host, edge_url, allowed_private_origins=allowed_origins
        )
        if session.cancel_event.is_set():
          return json_response(
            {"error": "Stream preempted by another viewer"},
            status=HTTPStatus.SERVICE_UNAVAILABLE,
          )
        if (
          status == 200
          and "#EXTM3U" in text
          and not is_account_error_placeholder_url(final_url)
          and not has_account_error_marker(text)
          and not is_channel_offline_placeholder_url(final_url)
          and not has_channel_offline_marker(text)
        ):
          host._hls.set_edge_url(account_id, ch.channel_id, final_url)
          tuner.touch_hls_lease(ch.channel_id)
          served_manifest = True
          return _manifest_response(
            rewrite_hls_manifest(
              text,
              final_url,
              ch.channel_id,
              register_asset=_reg_asset,
            )
          )
      except UPSTREAM_ERRORS:
        pass
      if not session.cancel_event.is_set():
        host._hls.pop_edge_url(account_id, ch.channel_id)

    # 2. Acquire a fresh HLS session across candidate URLs (skipping
    #    channel-offline placeholders before #EXTM3U validation).
    loop_state = FailoverLoopState(last_err="Upstream HLS unavailable")
    loop_t0 = host._clock()
    for idx, (cand_sid, raw_src) in enumerate(batch_entries):
      if session.cancel_event.is_set():
        return json_response(
          {"error": "Stream preempted by another viewer"},
          status=HTTPStatus.SERVICE_UNAVAILABLE,
        )
      if (
        idx > 0
        and (host._clock() - loop_t0) >= PLAYBACK_FAILOVER_TIME_BUDGET_SEC
      ):
        break
      if idx > 0 and tuner.settle_sec > 0:
        await asyncio.sleep(tuner.settle_sec)
      loop_state.tried_count += 1
      hls_url = _to_hls_url(raw_src)
      try:
        status, final_url, manifest_text = await _fetch_text(
          host, hls_url, allowed_private_origins=allowed_origins
        )
      except UpstreamTargetBlockedError as exc:
        logger.warning("Blocked HLS target on ch %s: %s", ch.channel_id, exc)
        loop_state.record_non_black("HLS target blocked by SSRF policy")
        continue
      except UPSTREAM_ERRORS as exc:
        logger.debug(
          "HLS candidate failed on ch %s: %s",
          ch.channel_id,
          redact_url_secrets(str(exc), secret=account.upstream_password),
        )
        loop_state.record_non_black("HLS upstream connection failed")
        continue
      if session.cancel_event.is_set():
        return json_response(
          {"error": "Stream preempted by another viewer"},
          status=HTTPStatus.SERVICE_UNAVAILABLE,
        )
      if status != 200:
        loop_state.record_non_black(f"Upstream HLS returned HTTP {status}")
        continue
      if is_account_error_placeholder_url(
        final_url
      ) or has_account_error_marker(manifest_text):
        loop_state.record_non_black(
          "Upstream returned account/connection error placeholder"
        )
        continue
      if is_channel_offline_placeholder_url(
        final_url
      ) or has_channel_offline_marker(manifest_text):
        loop_state.record_black(
          cand_sid, "Stream redirected to offline placeholder"
        )
        continue
      if "#EXTM3U" not in manifest_text:
        loop_state.record_non_black("Invalid M3U8 response")
        continue
      host._failover_cursor.pop(cursor_key, None)
      all_failed = _merge_pending_failed_sids(
        host, cursor_key, loop_state.black_ts_failed_sids, clear=True
      )
      if all_failed:
        _schedule_failover_persist(
          host,
          ch.channel_id,
          account,
          all_failed,
          cand_sid or None,
        )
      if final_url != hls_url:
        host._hls.set_edge_url(account_id, ch.channel_id, final_url)
      tuner.touch_hls_lease(ch.channel_id)
      served_manifest = True
      return _manifest_response(
        rewrite_hls_manifest(
          manifest_text,
          final_url,
          ch.channel_id,
          register_asset=_reg_asset,
        )
      )

    resp = await _finalize_stream_failover(
      host,
      lkey,
      account_id,
      ch,
      account,
      cand_entries=cand_entries,
      start_idx=start_idx,
      loop_state=loop_state,
    )
    if resp.status == HTTPStatus.GONE:
      channel_taken_offline = True
    return resp
  except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError):
    return json_response(
      {"error": "Stream preempted by another viewer"},
      status=HTTPStatus.SERVICE_UNAVAILABLE,
    )
  finally:
    if session.task is asyncio.current_task():
      session.task = None
    if (
      session.cancel_event.is_set()
      or channel_taken_offline
      or (is_new and not served_manifest)
    ):
      try:
        release_web_claim(host, account, session_token=session_tok)
      finally:
        await tuner.mark_closed(session)


async def handle_hls_asset(
  host: RelayRouteHost, request: web.Request
) -> web.StreamResponse:
  """Relay a station-scoped tokenized HLS playlist or segment asset."""
  session_ctx, account = require_request_context(request)
  account_id = session_ctx.account_id
  tuner = host.tuner_for(account_id)
  req_ref = request.match_info["channel_ref"]
  lkey = host._requested_lineup_key(request)
  token = request.query.get("u", "").strip()
  if not token:
    return json_response(
      {"error": "Missing asset token"}, status=HTTPStatus.BAD_REQUEST
    )
  ch = await host._resolve_web_channel(req_ref, lkey)
  if ch is None:
    return json_response(
      {"error": "Invalid or expired HLS asset token"},
      status=HTTPStatus.FORBIDDEN,
    )
  asset_url = host._hls.resolve_asset(account_id, ch.channel_id, token)
  if asset_url is None:
    return json_response(
      {"error": "Invalid or expired HLS asset token"},
      status=HTTPStatus.FORBIDDEN,
    )
  if not tuner.touch_hls_lease(ch.channel_id):
    return json_response(
      {"error": "HLS session preempted"},
      status=HTTPStatus.SERVICE_UNAVAILABLE,
    )
  active_tok = tuner.active_session_id(mode="hls", channel_id=ch.channel_id)
  renew_web_claim(
    host,
    account,
    session_token=active_tok,
    ttl_sec=HLS_TUNER_CLAIM_TTL_SEC,
    min_interval_sec=5.0,
  )

  allowed_origins = _allowed_private_origins_for(host, ch, account)
  response: web.StreamResponse | None = None

  def _on_started(resp_obj: web.StreamResponse) -> None:
    nonlocal response
    response = resp_obj

  try:
    async with open_upstream_url(
      host.client,
      asset_url,
      allowed_private_origins=allowed_origins,
    ) as resp:
      if resp.status not in (200, 206):
        return json_response(
          {"error": f"HLS asset HTTP {resp.status}"},
          status=HTTPStatus.BAD_GATEWAY,
        )
      ctype = resp.headers.get("Content-Type", "").lower()
      is_playlist = "mpegurl" in ctype or asset_url.split("?", 1)[
        0
      ].lower().endswith(".m3u8")
      if is_playlist:
        body = await resp.read()
        text = body.decode("utf-8", errors="replace")
        if "#EXTM3U" in text:
          return _manifest_response(
            rewrite_hls_manifest(
              text,
              str(resp.url),
              ch.channel_id,
              register_asset=lambda resolved_u: register_hls_asset(
                host, ch, account, resolved_u
              ),
            )
          )
        return bytes_response(body, ctype or "application/octet-stream")

      # Stream binary TS/fMP4 HLS segment via HTTP/1.1 chunked encoding.
      return await _stream_chunked_response(
        host,
        request,
        resp,
        headers={
          "Content-Type": resp.headers.get("Content-Type") or "video/mp2t",
          "Cache-Control": "no-store",
        },
        chunk_size=32768,
        on_started=_on_started,
      )
  except (
    asyncio.TimeoutError,
    ConnectionResetError,
    BrokenPipeError,
    asyncio.CancelledError,
  ):
    return response or web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)
  except UpstreamTargetBlockedError as exc:
    logger.warning(
      "Blocked HLS segment redirect on ch %s: %s", ch.channel_id, exc
    )
    if response is not None:
      return response
    return json_response(
      {"error": "HLS segment blocked by SSRF policy"},
      status=HTTPStatus.BAD_GATEWAY,
    )
  except UPSTREAM_ERRORS as exc:
    logger.debug(
      "HLS segment error on ch %s: %s",
      ch.channel_id,
      redact_url_secrets(str(exc), secret=account.upstream_password),
    )
    if response is not None:
      return response
    return json_response(
      {"error": "HLS segment fetch failed"}, status=HTTPStatus.BAD_GATEWAY
    )


def register_relay_routes(
  app: web.Application,
  host: RelayRouteHost,
  *,
  protect: Callable[[Handler], Handler],
) -> None:
  """Register protected tuner-release, MPEG-TS, and HLS relay routes."""
  r = app.router
  r.add_post(
    "/api/tuner/release", protect(bind_route(host, handle_tuner_release))
  )
  r.add_get(
    r"/api/stream/{channel_ref:[A-Za-z0-9._-]+}",
    protect(bind_route(host, handle_mpegts_stream)),
  )
  r.add_get(
    r"/api/hls/{channel_ref:[A-Za-z0-9._-]+}/index.m3u8",
    protect(bind_route(host, handle_hls_index)),
  )
  r.add_get(
    r"/api/hls/{channel_ref:[A-Za-z0-9._-]+}/asset",
    protect(bind_route(host, handle_hls_asset)),
  )

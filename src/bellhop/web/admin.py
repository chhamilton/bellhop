"""Admin pipeline status, sync, rescan, and server-log route handlers."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from http import HTTPStatus
from typing import Protocol

from aiohttp import web

from bellhop import __version__
from bellhop.common.accounts import UserAccount, select_pipeline_accounts
from bellhop.common.api_contracts import (
  AdminChannelRescanResponseDict,
  AdminHealthCheckResponseDict,
  AdminLogResponseDict,
  AdminLogStreamInfoDict,
  AdminStatusResponseDict,
  AdminSyncTriggerResponseDict,
  AdminTunerAccountDict,
  AdminUpstreamHealthDict,
  TunerActiveInfoDict,
)
from bellhop.common.dial import validate_safe_channel_id
from bellhop.common.http_utils import json_response
from bellhop.common.ipc import (
  empty_admin_global_coverage,
  empty_admin_last_run,
  empty_admin_upstream_health,
)
from bellhop.common.logging_utils import (
  DEFAULT_LOG_TAIL_BYTES,
  LOG_STREAM_NAMES,
  LogSnapshot,
  LogStreamName,
  StreamDestination,
  emit_audit_event,
  inspect_log_streams,
  read_log_snapshot,
)
from bellhop.common.tuner_usage import summarize_tuner_usage
from bellhop.web.auth import WebAuthManager
from bellhop.web.http_helpers import (
  Handler,
  bind_route,
  format_active_web_channel,
  is_json_content_type,
  require_admin_request,
)
from bellhop.web.tuner import HlsRelayState, TunerSessionManager

logger = logging.getLogger("bellhop.web")

ADMIN_HEALTH_CHECK_COOLDOWN_SEC = 10.0


class AdminRouteHost(Protocol):
  """Minimal `WebGuideApp` surface required by `/api/admin/*` routes."""

  auth: WebAuthManager
  _clock: Callable[[], float]
  _hls: HlsRelayState
  _log_sources_provider: (
    Callable[[], Mapping[LogStreamName, StreamDestination]] | None
  )
  _admin_status_provider: (
    Callable[[bool], Awaitable[AdminStatusResponseDict]] | None
  )
  _admin_sync_trigger: Callable[[], Awaitable[tuple[bool, str]]] | None
  _admin_rescan_failed_trigger: (
    Callable[
      [Callable[[], Awaitable[None]] | None], Awaitable[tuple[bool, str]]
    ]
    | None
  )
  _admin_rescan_handler: (
    Callable[
      [str, Callable[[], Awaitable[None]] | None],
      Awaitable[AdminChannelRescanResponseDict],
    ]
    | None
  )
  _admin_health_check_handler: (
    Callable[[], Awaitable[AdminUpstreamHealthDict]] | None
  )
  _last_admin_refresh_at: dict[str, float]
  _last_admin_health_check_at: dict[str, float]

  def resolve_client_ip(self, request: web.Request) -> str: ...
  def tuner_for(self, account_id: str) -> TunerSessionManager: ...
  def active_tuner_for(self, account_id: str) -> TunerActiveInfoDict | None: ...
  def _is_admin_account(self, account: UserAccount) -> bool: ...
  def _consume_refresh_cooldown(
    self,
    request: web.Request,
    *,
    cache: dict[str, float],
    key: str,
  ) -> bool: ...
  def _release_web_claim(
    self,
    account: UserAccount,
    *,
    session_token: str = "",
    schedule_teardown: bool = True,
  ) -> None: ...


def _resolve_log_sources(
  host: AdminRouteHost,
) -> dict[LogStreamName, StreamDestination]:
  sources: dict[LogStreamName, StreamDestination] = {
    name: "none" for name in LOG_STREAM_NAMES
  }
  if host._log_sources_provider is not None:
    for name, dest in host._log_sources_provider().items():
      if name in LOG_STREAM_NAMES:
        sources[name] = dest
  return sources


def _build_fallback_admin_status(
  host: AdminRouteHost,
  *,
  logs: list[AdminLogStreamInfoDict],
) -> AdminStatusResponseDict:
  accounts = host.auth.accounts()
  pipeline_ids = {a.account_id for a in select_pipeline_accounts(accounts)}
  tuners: list[AdminTunerAccountDict] = []
  for acct in accounts:
    active_web = host.active_tuner_for(acct.account_id)
    metrics = summarize_tuner_usage(
      None, web_active_fallback=active_web is not None
    )
    web_channel, web_mode = format_active_web_channel(active_web)
    tuners.append(
      {
        "account_id": acct.account_id,
        "email": acct.email,
        "is_pipeline": acct.account_id in pipeline_ids,
        "status": metrics.status,
        "active_connections": metrics.active_connections,
        "max_connections": metrics.max_connections,
        "free_slots": metrics.free_slots,
        "bellhop_web_active": metrics.bellhop_web_active,
        "validator_active": metrics.validator_active,
        "xtream_redirect_pending": metrics.xtream_redirect_pending,
        "external_active": metrics.external_active,
        "releasing": metrics.releasing,
        "web_channel": web_channel,
        "web_mode": web_mode,
        "upstream_fetched_at": metrics.fetched_at,
        "upstream_error": metrics.upstream_error,
      }
    )
  return {
    "server_timestamp": int(host._clock()),
    "version": __version__,
    "pipeline_lock": {
      "locked": False,
      "pid": None,
      "started_at": None,
      "phases": [],
    },
    "schedule": {
      "enabled": False,
      "time": "",
      "timezone": None,
      "next_run_at": None,
      "due_reasons": [],
      "sync_in_progress": False,
    },
    "last_run": empty_admin_last_run(),
    "coverage": empty_admin_global_coverage(),
    "lineups": [],
    "probing": {
      "validation_enabled": False,
      "total_candidate_streams": 0,
      "validated_ok": 0,
      "validated_failed": 0,
      "unprobed": 0,
      "due_now": 0,
    },
    "tuners": tuners,
    "upstream_health": empty_admin_upstream_health(),
    "logs": logs,
    "sync_supported": host._admin_sync_trigger is not None,
  }


def _should_release_tuner_for_pipeline(
  host: AdminRouteHost, account: UserAccount
) -> bool:
  pipe_accounts = select_pipeline_accounts(host.auth.accounts())
  return bool(
    pipe_accounts and pipe_accounts[0].account_id == account.account_id
  )


async def _release_account_tuner(
  host: AdminRouteHost, account: UserAccount
) -> None:
  if not _should_release_tuner_for_pipeline(host, account):
    return
  tuner = host.tuner_for(account.account_id)
  released = await tuner.release_all()
  if released or tuner.active_info is None:
    host._hls.clear_account(account.account_id)
    host._release_web_claim(account)
  if released and tuner.settle_sec > 0:
    await asyncio.sleep(tuner.settle_sec)


async def _run_admin_background_trigger(
  host: AdminRouteHost,
  request: web.Request,
  *,
  available: bool,
  disabled_msg: str,
  audit_event: str,
  invoke: Callable[[UserAccount], Awaitable[tuple[bool, str]]],
) -> web.StreamResponse:
  session, account, denied = require_admin_request(host, request)
  if denied is not None:
    return denied
  if not is_json_content_type(request):
    return json_response(
      {"error": "Expected application/json"},
      status=HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
    )
  if not available:
    unsupported: AdminSyncTriggerResponseDict = {
      "ok": False,
      "started": False,
      "message": disabled_msg,
    }
    return json_response(unsupported, status=HTTPStatus.NOT_IMPLEMENTED)

  started, message = await invoke(account)
  if started:
    emit_audit_event(
      outcome="ok",
      event=audit_event,
      surface="web_admin",
      ip=host.resolve_client_ip(request),
      account_id=session.account_id,
    )
    accepted: AdminSyncTriggerResponseDict = {
      "ok": True,
      "started": True,
      "message": message,
    }
    return json_response(accepted, status=HTTPStatus.ACCEPTED)

  conflict: AdminSyncTriggerResponseDict = {
    "ok": False,
    "started": False,
    "message": message,
  }
  return json_response(conflict, status=HTTPStatus.CONFLICT)


async def handle_admin_status(
  host: AdminRouteHost, request: web.Request
) -> web.StreamResponse:
  """Return pipeline health, tuner allocations, and log stream metadata."""
  session, _account, denied = require_admin_request(host, request)
  if denied is not None:
    return denied

  force_refresh = host._consume_refresh_cooldown(
    request,
    cache=host._last_admin_refresh_at,
    key=session.account_id,
  )

  if host._admin_status_provider is not None:
    payload = await host._admin_status_provider(force_refresh)
    return json_response(payload)

  logs = await asyncio.to_thread(
    lambda: inspect_log_streams(_resolve_log_sources(host))
  )
  return json_response(_build_fallback_admin_status(host, logs=logs))


async def handle_admin_sync(
  host: AdminRouteHost, request: web.Request
) -> web.StreamResponse:
  """Trigger immediate background sync (`application/json` CSRF-guarded)."""
  trigger = host._admin_sync_trigger

  async def _invoke(_account: UserAccount) -> tuple[bool, str]:
    assert trigger is not None
    return await trigger()

  return await _run_admin_background_trigger(
    host,
    request,
    available=trigger is not None,
    disabled_msg="Background scheduler is not enabled in this server configuration.",
    audit_event="admin_sync_triggered",
    invoke=_invoke,
  )


async def handle_admin_rescan_failed(
  host: AdminRouteHost, request: web.Request
) -> web.StreamResponse:
  """Trigger background rescan of all failed channels (JSON CSRF-guarded)."""
  trigger = host._admin_rescan_failed_trigger

  async def _invoke(account: UserAccount) -> tuple[bool, str]:
    assert trigger is not None

    async def _release_before_start() -> None:
      await _release_account_tuner(host, account)

    return await trigger(_release_before_start)

  return await _run_admin_background_trigger(
    host,
    request,
    available=trigger is not None,
    disabled_msg="Failed-channel rescan is not enabled in this server configuration.",
    audit_event="admin_rescan_failed_triggered",
    invoke=_invoke,
  )


async def handle_admin_rescan(
  host: AdminRouteHost, request: web.Request
) -> web.StreamResponse:
  """Probe all candidates for one channel (JSON CSRF-guarded)."""
  session, account, denied = require_admin_request(host, request)
  if denied is not None:
    return denied
  if not is_json_content_type(request):
    return json_response(
      {"error": "Expected application/json"},
      status=HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
    )
  channel_id = validate_safe_channel_id(
    request.match_info.get("channel_id", "")
  )
  if not channel_id:
    return json_response(
      {"error": "Invalid channel identifier."},
      status=HTTPStatus.BAD_REQUEST,
    )
  if host._admin_rescan_handler is None:
    unsupported: AdminChannelRescanResponseDict = {
      "ok": False,
      "channel_id": channel_id,
      "started": False,
      "status": "error",
      "probed_streams": 0,
      "probed_ok": 0,
      "probed_failed": 0,
      "previous_stream_id": None,
      "selected_stream_id": None,
      "changed": False,
      "message": "Single-channel rescan is not enabled in this server configuration.",
    }
    return json_response(unsupported, status=HTTPStatus.NOT_IMPLEMENTED)

  async def _release_before_start() -> None:
    await _release_account_tuner(host, account)

  res = await host._admin_rescan_handler(channel_id, _release_before_start)
  emit_audit_event(
    outcome="ok" if res["ok"] else "fail",
    event="admin_channel_rescan",
    surface="web_admin",
    ip=host.resolve_client_ip(request),
    account_id=session.account_id,
  )
  status_map = {
    "not_found": HTTPStatus.NOT_FOUND,
    "busy": HTTPStatus.CONFLICT,
    "error": HTTPStatus.SERVICE_UNAVAILABLE,
  }
  return json_response(res, status=status_map.get(res["status"], HTTPStatus.OK))


async def handle_admin_log(
  host: AdminRouteHost, request: web.Request
) -> web.StreamResponse:
  """Serve bounded log tail snapshots for `error`, `audit`, or `access`."""
  _session, _account, denied = require_admin_request(host, request)
  if denied is not None:
    return denied

  raw_stream = request.match_info.get("stream", "").strip().lower()
  stream_name: LogStreamName | None = next(
    (name for name in LOG_STREAM_NAMES if name == raw_stream), None
  )
  if stream_name is None:
    return json_response(
      {"error": "Unsupported log stream."},
      status=HTTPStatus.BAD_REQUEST,
    )

  raw_max = request.query.get("max_bytes", "").strip()
  if raw_max:
    try:
      max_bytes = int(raw_max)
    except ValueError:
      max_bytes = 0
    if max_bytes <= 0:
      return json_response(
        {"error": "`max_bytes` must be a positive integer."},
        status=HTTPStatus.BAD_REQUEST,
      )
  else:
    max_bytes = DEFAULT_LOG_TAIL_BYTES

  def _read_snapshot_and_streams() -> tuple[
    LogSnapshot, list[AdminLogStreamInfoDict]
  ]:
    sources = _resolve_log_sources(host)
    dest = sources.get(stream_name, "none")
    snap = read_log_snapshot(stream_name, dest, max_bytes=max_bytes)
    streams = inspect_log_streams(sources)
    return snap, streams

  try:
    snap, streams = await asyncio.to_thread(_read_snapshot_and_streams)
  except OSError as exc:
    logger.warning("Failed reading %s log: %s", stream_name, exc)
    return json_response(
      {"error": f"Unable to read {stream_name} log."},
      status=HTTPStatus.INTERNAL_SERVER_ERROR,
    )

  payload: AdminLogResponseDict = {
    "stream": stream_name,
    "streams": streams,
    "available": snap.available,
    "source": snap.source,
    "label": snap.label,
    "content": snap.content,
    "truncated": snap.truncated,
    "total_bytes": snap.total_bytes,
    "returned_bytes": snap.returned_bytes,
    "line_count": snap.line_count,
    "modified_at": snap.modified_at,
    "message": snap.message,
  }
  return json_response(payload)


async def handle_admin_health_check(
  host: AdminRouteHost, request: web.Request
) -> web.StreamResponse:
  """Run immediate upstream health check (`application/json` CSRF-guarded)."""
  session, _account, denied = require_admin_request(host, request)
  if denied is not None:
    return denied
  if not is_json_content_type(request):
    return json_response(
      {"error": "Expected application/json"},
      status=HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
    )
  handler = host._admin_health_check_handler
  if handler is None:
    unsupported: AdminHealthCheckResponseDict = {
      "ok": False,
      "upstream_health": empty_admin_upstream_health(),
      "message": "Upstream health monitor is not enabled in this server configuration.",
    }
    return json_response(unsupported, status=HTTPStatus.NOT_IMPLEMENTED)

  now = host._clock()
  last_at = host._last_admin_health_check_at.get(session.account_id, 0.0)
  if last_at > 0.0 and (now - last_at) < ADMIN_HEALTH_CHECK_COOLDOWN_SEC:
    remaining = max(1, int(ADMIN_HEALTH_CHECK_COOLDOWN_SEC - (now - last_at)))
    return json_response(
      {
        "error": (
          f"Health check ran recently; wait {remaining}s before retrying."
        ),
        "message": (
          f"Health check ran recently; wait {remaining}s before retrying."
        ),
      },
      status=HTTPStatus.TOO_MANY_REQUESTS,
    )
  host._last_admin_health_check_at[session.account_id] = now

  health = await handler()
  emit_audit_event(
    outcome="ok",
    event="admin_health_check",
    surface="web_admin",
    ip=host.resolve_client_ip(request),
    account_id=session.account_id,
  )
  resp_payload: AdminHealthCheckResponseDict = {
    "ok": True,
    "upstream_health": health,
    "message": "Upstream health check completed.",
  }
  return json_response(resp_payload)


def register_admin_routes(
  app: web.Application,
  host: AdminRouteHost,
  *,
  protect: Callable[[Handler], Handler],
) -> None:
  """Register protected `/api/admin/*` routes on `app`."""
  r = app.router
  r.add_get("/api/admin/status", protect(bind_route(host, handle_admin_status)))
  r.add_post("/api/admin/sync", protect(bind_route(host, handle_admin_sync)))
  r.add_post(
    "/api/admin/health-check",
    protect(bind_route(host, handle_admin_health_check)),
  )
  r.add_post(
    "/api/admin/rescan-failed",
    protect(bind_route(host, handle_admin_rescan_failed)),
  )
  r.add_post(
    r"/api/admin/rescan/{channel_id}",
    protect(bind_route(host, handle_admin_rescan)),
  )
  r.add_get(
    r"/api/admin/logs/{stream}", protect(bind_route(host, handle_admin_log))
  )

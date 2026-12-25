"""Shared HTTP request helpers, constants, and CSRF guards for `bellhop.web`."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from http import HTTPStatus
from typing import Any, Protocol, TypeVar
from urllib.parse import urlsplit

from aiohttp import web

from bellhop.common.accounts import UserAccount
from bellhop.common.api_contracts import TunerActiveInfoDict
from bellhop.common.dial import default_channel_number
from bellhop.common.http_utils import json_response, parse_origin_identity
from bellhop.common.logging_utils import emit_audit_event
from bellhop.web.auth import SessionInfo

MANUAL_REFRESH_COOLDOWN_SEC = 5.0
EPG_MANUAL_REFRESH_COOLDOWN_SEC = 30.0

REQ_SESSION_KEY: web.RequestKey[SessionInfo] = web.RequestKey(
  "bellhop_session", SessionInfo
)
REQ_ACCOUNT_KEY: web.RequestKey[UserAccount] = web.RequestKey(
  "bellhop_account", UserAccount
)
REQ_COOKIE_ROTATED_KEY: web.RequestKey[bool] = web.RequestKey(
  "bellhop_cookie_rotated", bool
)

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]
_HostT = TypeVar("_HostT")


def bind_route(
  host: _HostT,
  handler: Callable[[_HostT, web.Request], Awaitable[web.StreamResponse]],
) -> Handler:
  """Bind a host object onto a standalone async `aiohttp` route handler."""

  async def _bound(request: web.Request) -> web.StreamResponse:
    return await handler(host, request)

  return _bound


def require_request_context(
  request: web.Request,
) -> tuple[SessionInfo, UserAccount]:
  """Return the authenticated `(SessionInfo, UserAccount)` from `request`."""
  return request[REQ_SESSION_KEY], request[REQ_ACCOUNT_KEY]


class AdminAuthHost(Protocol):
  """Minimal host surface needed by `require_admin_request`."""

  def resolve_client_ip(self, request: web.Request) -> str: ...
  def _is_admin_account(self, account: UserAccount) -> bool: ...


def require_admin_request(
  host: AdminAuthHost,
  request: web.Request,
) -> tuple[SessionInfo, UserAccount, web.Response | None]:
  """Enforce authenticated `pipeline` account ownership (`403` + audit)."""
  session, account = require_request_context(request)
  if host._is_admin_account(account):
    return session, account, None
  emit_audit_event(
    outcome="fail",
    event="admin_forbidden",
    surface="web_admin",
    ip=host.resolve_client_ip(request),
    account_id=session.account_id,
  )
  return (
    session,
    account,
    json_response(
      {"error": "Administrator privileges required."},
      status=HTTPStatus.FORBIDDEN,
    ),
  )


def is_json_content_type(request: web.Request) -> bool:
  """Return `True` when `request` declares `application/json` content type."""
  ctype = (
    (request.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
  )
  return ctype == "application/json"


def reject_simple_content_type(request: web.Request) -> web.Response | None:
  """Reject CORS-simple form/text content types on JSON-intended endpoints."""
  ctype = (
    (request.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
  )
  if ctype in {
    "application/x-www-form-urlencoded",
    "multipart/form-data",
    "text/plain",
  }:
    return json_response(
      {"error": "Expected application/json"},
      status=HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
    )
  return None


async def read_json_object(
  request: web.Request,
) -> tuple[dict[str, Any] | None, web.Response | None]:
  """Parse a JSON object request body, returning `(payload, error_response)`."""
  if not is_json_content_type(request):
    return None, json_response(
      {"error": "Content-Type must be application/json."},
      status=HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
    )
  body = await request.read()
  try:
    payload = json.loads(body.decode("utf-8", errors="replace")) if body else {}
  except json.JSONDecodeError as exc:
    return None, json_response(
      {"error": str(exc)}, status=HTTPStatus.BAD_REQUEST
    )
  if not isinstance(payload, dict):
    return None, json_response(
      {"error": "Request body must be a JSON object."},
      status=HTTPStatus.BAD_REQUEST,
    )
  return payload, None


def throttled_response(
  *,
  client_ip: str,
  retry_after: int,
  event: str,
  surface: str,
  message: str,
  account_id: str = "",
  extra: Mapping[str, Any] | None = None,
) -> web.Response:
  """Emit a fail audit event and return a JSON `429` with `Retry-After`."""
  emit_audit_event(
    outcome="fail",
    event=event,
    surface=surface,
    ip=client_ip,
    account_id=account_id,
  )
  payload: dict[str, Any] = dict(extra) if extra is not None else {}
  payload["error"] = message
  return json_response(
    payload,
    status=HTTPStatus.TOO_MANY_REQUESTS,
    headers={"Retry-After": str(retry_after)},
  )


def is_cross_site_mutation(
  request: web.Request,
  *,
  allowed_origins: Sequence[str] = (),
  req_scheme: str | None = None,
) -> bool:
  """Reject cross-site state-changing requests via fetch/origin headers.

  Validates `Sec-Fetch-Site`, `Origin`, and `Referer` against same-origin
  or the configured `public_base_urls` allowlist.
  """
  sec_site = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
  if sec_site and sec_site not in {"same-origin", "none"}:
    return True
  allowed_ids = {
    ident
    for ident in (parse_origin_identity(u) for u in allowed_origins)
    if ident is not None
  }
  raw_url = getattr(request, "url", None)
  eff_scheme = (
    req_scheme
    or (urlsplit(str(raw_url)).scheme if raw_url is not None else "")
    or "http"
  ).lower()
  req_host = (request.headers.get("Host") or "").strip().lower()
  origin = (request.headers.get("Origin") or "").strip()
  if origin:
    if origin.lower() == "null":
      return True
    parsed_origin = urlsplit(origin)
    origin_scheme = parsed_origin.scheme.strip().lower()
    origin_host = parsed_origin.netloc.strip().lower()
    if (
      origin_host
      and req_host
      and origin_host == req_host
      and (not origin_scheme or origin_scheme == eff_scheme)
    ):
      return False
    origin_id = parse_origin_identity(origin)
    return not (origin_id is not None and origin_id in allowed_ids)
  referer = (request.headers.get("Referer") or "").strip()
  if referer:
    parsed_ref = urlsplit(referer)
    ref_scheme = parsed_ref.scheme.strip().lower()
    ref_host = parsed_ref.netloc.strip().lower()
    if (
      ref_host
      and req_host
      and ref_host == req_host
      and (not ref_scheme or ref_scheme == eff_scheme)
    ):
      return False
    ref_id = parse_origin_identity(referer)
    return not (ref_id is not None and ref_id in allowed_ids)
  return False


def format_active_web_channel(
  active_web: TunerActiveInfoDict | None,
) -> tuple[str | None, str | None]:
  """Return display `(channel_label, mode)` for an active Web relay."""
  if active_web is None:
    return None, None
  dial_label = default_channel_number(active_web["chno"])
  return f"{dial_label} - {active_web['channel_name']}", active_web["mode"]

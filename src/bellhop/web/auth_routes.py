"""Authentication, email password-reset, and self-service account routes."""

from __future__ import annotations

import asyncio
import html as _html
import json
import logging
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from http import HTTPStatus
from typing import Any, Protocol, TypeVar
from urllib.parse import parse_qs, quote

from aiohttp import web

from bellhop.common.account_activity import AccountActivityStore
from bellhop.common.accounts import (
  UserAccount,
  effective_logo_theme,
  effective_prefix_channel_numbers,
  validate_logo_theme,
  validate_new_web_password,
  validate_prefix_channel_numbers,
)
from bellhop.common.api_contracts import (
  AccountInfoResponseDict,
  AuthStatusResponseDict,
  ForgotPasswordResponseDict,
  PasswordChangeResponseDict,
  PlayerUrlsDict,
  ResetPasswordResponseDict,
  UpstreamSubscriptionDict,
)
from bellhop.common.http_utils import (
  IpNetwork,
  LoginRateLimiter,
  bytes_response,
  detect_device_ip,
  format_advertised_base_url,
  is_trusted_proxy_peer,
  json_response,
  match_public_base_url,
  redact_url_secrets,
  redirect_response,
)
from bellhop.common.logging_utils import emit_audit_event
from bellhop.common.mailer import EmailSenderProtocol
from bellhop.web.auth import (
  GENERIC_PASSWORD_RESET_MESSAGE,
  PasswordResetTokenInfo,
  SessionInfo,
  WebAuthManager,
  render_accept_invite_page_html,
  render_login_page_html,
  render_reset_password_page_html,
  sanitize_next_url,
)
from bellhop.web.http_helpers import (
  REQ_COOKIE_ROTATED_KEY,
  Handler,
  bind_route,
  read_json_object,
  reject_simple_content_type,
  require_request_context,
  throttled_response,
)
from bellhop.web.store import LineupGuideStore
from bellhop.web.tuner import HlsRelayState, TunerSessionManager

logger = logging.getLogger("bellhop.web")

RESET_REQUEST_IP_MAX = 5
RESET_REQUEST_IP_WINDOW_SEC = 300.0
RESET_ACCOUNT_COOLDOWN_SEC = 60.0
RESET_ACCOUNT_WINDOW_MAX = 3
RESET_ACCOUNT_WINDOW_SEC = 900.0
_MAX_ACCOUNT_RESET_TRACKED = 1024
_SettingT = TypeVar("_SettingT")


class AuthRouteHost(Protocol):
  """Minimal `WebGuideApp` surface required by auth and account routes."""

  auth: WebAuthManager
  store: LineupGuideStore
  login_limiter: LoginRateLimiter
  reset_request_limiter: LoginRateLimiter
  trust_proxy_headers: bool
  _trusted_proxy_networks: tuple[IpNetwork, ...]
  _clock: Callable[[], float]
  _hls: HlsRelayState
  _xtream_api_enabled: bool
  _player_base_url_provider: Callable[[Mapping[str, str]], str] | None
  _password_changer: Callable[[str, str, str], UserAccount] | None
  _password_resetter: Callable[[str, str], UserAccount] | None
  _stream_creds_regenerator: Callable[[str], UserAccount] | None
  _account_lineup_setter: Callable[[str, str | None], UserAccount] | None
  _account_logo_theme_setter: Callable[[str, str | None], UserAccount] | None
  _account_prefix_setter: Callable[[str, bool | None], UserAccount] | None
  _activity_store: AccountActivityStore
  _upstream_account_provider: (
    Callable[[UserAccount, bool], Awaitable[UpstreamSubscriptionDict | None]]
    | None
  )
  _last_manual_refresh_at: dict[str, float]
  _server_protocol: str
  _password_reset_ttl_sec: int
  _account_reset_sends: dict[str, list[float]]
  _inflight_reset_jtis: set[str]
  _inflight_account_pw_ops: set[str]

  @property
  def password_reset_enabled(self) -> bool: ...

  def resolve_client_ip(self, request: web.Request) -> str: ...
  def tuner_for(self, account_id: str) -> TunerSessionManager: ...
  def _is_https_request(self, request: web.Request) -> bool: ...
  def _reject_cross_site(self, request: web.Request) -> bool: ...
  def _session_for(
    self, request: web.Request, *, now_ts: int | None = None
  ) -> SessionInfo | None: ...
  def _configured_public_base_urls(self) -> tuple[str, ...]: ...
  def _active_email_sender(self) -> EmailSenderProtocol | None: ...
  def _is_admin_account(self, account: UserAccount) -> bool: ...
  def _consume_refresh_cooldown(
    self,
    request: web.Request,
    *,
    cache: dict[str, float],
    key: str,
  ) -> bool: ...
  def _issue_session_cookie(
    self,
    request: web.Request,
    account: UserAccount,
    *,
    now_ts: int | None = None,
    revoke_existing: bool = False,
  ) -> tuple[SessionInfo, dict[str, str]]: ...
  def _spawn_background_task(
    self, coro: Coroutine[Any, Any, Any]
  ) -> asyncio.Task[Any]: ...
  def _release_web_claim(
    self,
    account: UserAccount,
    *,
    session_token: str = "",
  ) -> None: ...


def resolve_reset_base_url(host: AuthRouteHost, request: web.Request) -> str:
  """Resolve an allowlisted or socket-derived origin for reset links."""
  allowed = host._configured_public_base_urls()
  if allowed:
    matched = match_public_base_url(
      allowed,
      origin_header=request.headers.get("Origin"),
      host_header=request.headers.get("Host"),
      forwarded_host_header=request.headers.get("X-Forwarded-Host"),
      trust_forwarded_host=is_trusted_proxy_peer(
        request.remote,
        trust_proxy_headers=host.trust_proxy_headers,
        trusted_networks=host._trusted_proxy_networks,
      ),
      is_https=host._is_https_request(request),
    )
    assert matched is not None
    return matched

  sock_host = ""
  sock_port: int | None = None
  transport = request.transport
  if transport is not None:
    sockname = transport.get_extra_info("sockname")
    if isinstance(sockname, tuple) and len(sockname) >= 2:
      sock_host = str(sockname[0]).strip("[]").split("%", 1)[0]
      try:
        sock_port = int(sockname[1])
      except (TypeError, ValueError):
        sock_port = None

  if not sock_host or sock_host in ("0.0.0.0", "::"):
    adv_host = detect_device_ip() or "127.0.0.1"
  else:
    adv_host = sock_host
  host_fmt = f"[{adv_host}]" if ":" in adv_host else adv_host
  proto = host._server_protocol
  default_port = 443 if proto == "https" else 80
  if sock_port is None:
    sock_port = 443 if proto == "https" else 8080
  port_suffix = "" if sock_port == default_port else f":{sock_port}"
  return f"{proto}://{host_fmt}{port_suffix}"


def _allow_account_reset_send(
  host: AuthRouteHost, account_id: str, now: float
) -> bool:
  cutoff = now - RESET_ACCOUNT_WINDOW_SEC
  prev = host._account_reset_sends.get(account_id)
  fresh = [ts for ts in prev if ts > cutoff] if prev else []
  if fresh:
    host._account_reset_sends[account_id] = fresh
  else:
    host._account_reset_sends.pop(account_id, None)

  if fresh and (now - fresh[-1]) < RESET_ACCOUNT_COOLDOWN_SEC:
    return False
  if len(fresh) >= RESET_ACCOUNT_WINDOW_MAX:
    return False

  if (
    account_id not in host._account_reset_sends
    and len(host._account_reset_sends) >= _MAX_ACCOUNT_RESET_TRACKED
  ):
    for key in list(host._account_reset_sends):
      kept = [ts for ts in host._account_reset_sends[key] if ts > cutoff]
      if kept:
        host._account_reset_sends[key] = kept
      else:
        host._account_reset_sends.pop(key, None)
    if len(host._account_reset_sends) >= _MAX_ACCOUNT_RESET_TRACKED:
      oldest = next(iter(host._account_reset_sends))
      host._account_reset_sends.pop(oldest, None)

  fresh.append(now)
  host._account_reset_sends[account_id] = fresh
  return True


def _format_expiry_label(ttl_sec: int) -> str:
  if ttl_sec >= 3600 and ttl_sec % 3600 == 0:
    hrs = ttl_sec // 3600
    return "1 hour" if hrs == 1 else f"{hrs} hours"
  if ttl_sec >= 60:
    mins = max(1, round(ttl_sec / 60))
    return f"{mins} minute" if mins == 1 else f"{mins} minutes"
  return f"{ttl_sec} second" if ttl_sec == 1 else f"{ttl_sec} seconds"


def build_action_link(
  host: AuthRouteHost, request: web.Request, path: str, token: str
) -> str:
  """Build an allowlisted absolute link for reset or invite actions."""
  base_url = resolve_reset_base_url(host, request).rstrip("/")
  clean_path = path if path.startswith("/") else f"/{path}"
  return f"{base_url}{clean_path}?token={quote(token, safe='')}"


async def _deliver_templated_email(
  *,
  sender: EmailSenderProtocol | None,
  to_address: str,
  subject: str,
  text_body: str,
  html_body: str,
  failure_label: str,
) -> tuple[str, str | None]:
  if sender is None:
    return "not_configured", None
  try:
    await asyncio.wait_for(
      sender.send(
        to_address=to_address,
        subject=subject,
        text_body=text_body,
        html_body=html_body,
      ),
      timeout=15.0,
    )
    return "sent", None
  except Exception as exc:
    redacted = redact_url_secrets(str(exc))
    logger.warning("%s email delivery failed: %s", failure_label, redacted)
    return "failed", redacted


async def send_password_reset_email_result(
  *,
  sender: EmailSenderProtocol | None,
  to_address: str,
  reset_url: str,
  ttl_sec: int,
) -> tuple[str, str | None]:
  """Deliver a password reset email and return `(email_status, error)`."""
  expiry_label = _format_expiry_label(ttl_sec)
  text_body = (
    "You requested a password reset for your Bellhop account.\n\n"
    f"Open the link below within {expiry_label} to choose a new password:\n"
    f"{reset_url}\n\n"
    "If you did not request this, you can safely ignore this email — your "
    "current password will continue working unless you open the link and "
    "submit a new password.\n"
  )
  esc_url = _html.escape(reset_url, quote=True)
  html_body = (
    "<p>You requested a password reset for your Bellhop account.</p>"
    f'<p><a href="{esc_url}">Reset your Bellhop password</a> '
    f"(expires in {expiry_label}).</p>"
    "<p>If you did not request this, you can safely ignore this email "
    "&mdash; your current password will keep working unless you open the "
    "link and submit a new password.</p>"
  )
  return await _deliver_templated_email(
    sender=sender,
    to_address=to_address,
    subject="Bellhop password reset",
    text_body=text_body,
    html_body=html_body,
    failure_label="Password reset",
  )


async def send_invite_email(
  *,
  sender: EmailSenderProtocol | None,
  to_address: str,
  invite_url: str,
  ttl_sec: int,
) -> tuple[str, str | None]:
  """Deliver a single-use account invite email and return `(status, error)`."""
  expiry_label = _format_expiry_label(ttl_sec)
  text_body = (
    "You've been invited to Bellhop.\n\n"
    f"Open the link below within {expiry_label} to create your password and "
    "sign in:\n"
    f"{invite_url}\n\n"
    "This link can only be used once. If you were not expecting an invite, "
    "you can safely ignore this email.\n"
  )
  esc_url = _html.escape(invite_url, quote=True)
  html_body = (
    "<p>You&rsquo;ve been invited to <strong>Bellhop</strong>.</p>"
    f'<p><a href="{esc_url}">Create your Bellhop password</a> '
    f"(expires in {expiry_label}).</p>"
    "<p>This link can only be used once. If you were not expecting an invite, "
    "you can safely ignore this email.</p>"
  )
  return await _deliver_templated_email(
    sender=sender,
    to_address=to_address,
    subject="Welcome to Bellhop — create your password",
    text_body=text_body,
    html_body=html_body,
    failure_label="Invite",
  )


async def handle_login_page(
  host: AuthRouteHost, request: web.Request
) -> web.StreamResponse:
  """Render the Web Guide login page or redirect signed-in viewers."""
  next_url = sanitize_next_url(request.query.get("next", "/"))
  if host._session_for(request) is not None:
    return redirect_response(next_url)
  return bytes_response(
    render_login_page_html(
      next_url=next_url,
      password_reset_enabled=host.password_reset_enabled,
    ),
    "text/html; charset=utf-8",
  )


async def handle_reset_password_page(
  host: AuthRouteHost, request: web.Request
) -> web.StreamResponse:
  """Render the password-reset form after verifying the reset token."""
  no_ref = {
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
  }
  token = request.query.get("token", "").strip()
  now_ts = int(host._clock())
  info = (
    host.auth.verify_password_reset_token(token, now_ts=now_ts)
    if host.password_reset_enabled and token
    else None
  )
  if info is None:
    return bytes_response(
      render_reset_password_page_html(
        error_message="This password reset link is invalid or has expired."
      ),
      "text/html; charset=utf-8",
      status=HTTPStatus.BAD_REQUEST,
      headers=no_ref,
    )
  return bytes_response(
    render_reset_password_page_html(token=token, email=info.email),
    "text/html; charset=utf-8",
    headers=no_ref,
  )


async def handle_accept_invite_page(
  host: AuthRouteHost, request: web.Request
) -> web.StreamResponse:
  """Render the account-invite password creation page (`GET /accept-invite`)."""
  no_ref = {
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
  }
  token = request.query.get("token", "").strip()
  now_ts = int(host._clock())
  info = (
    host.auth.verify_invite_token(token, now_ts=now_ts)
    if host._password_resetter is not None and token
    else None
  )
  if info is None:
    return bytes_response(
      render_accept_invite_page_html(
        error_message="This invite link is invalid or has expired."
      ),
      "text/html; charset=utf-8",
      status=HTTPStatus.BAD_REQUEST,
      headers=no_ref,
    )
  return bytes_response(
    render_accept_invite_page_html(
      token=token,
      email=info.email,
      expires_at=info.expires_at,
    ),
    "text/html; charset=utf-8",
    headers=no_ref,
  )


async def handle_auth_status(
  host: AuthRouteHost, request: web.Request
) -> web.StreamResponse:
  """Return current session authentication state for the browser UI."""
  session = host._session_for(request)
  payload: AuthStatusResponseDict = {
    "auth_required": True,
    "authenticated": session is not None,
    "account_id": session.account_id if session is not None else None,
    "email": session.email if session is not None else None,
    "expires_at": session.expires_at if session is not None else None,
  }
  return json_response(payload)


async def handle_auth_login(
  host: AuthRouteHost, request: web.Request
) -> web.StreamResponse:
  """Authenticate a user via JSON or form POST and issue a session cookie."""
  if host._reject_cross_site(request):
    return json_response(
      {"authenticated": False, "error": "Cross-site login is forbidden"},
      status=HTTPStatus.FORBIDDEN,
    )
  is_json = "application/json" in request.content_type.lower()
  client_ip = host.resolve_client_ip(request)
  body = await request.read()
  email = ""
  password = ""
  next_url = request.query.get("next", "/")

  if is_json and body:
    try:
      payload = json.loads(body.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
      return json_response(
        {"error": "Invalid JSON body"}, status=HTTPStatus.BAD_REQUEST
      )
    if isinstance(payload, dict):
      email = str(payload.get("email") or "")
      password = str(payload.get("password") or "")
      if payload.get("next"):
        next_url = str(payload["next"])
  else:
    form = parse_qs(body.decode("utf-8", errors="replace")) if body else {}
    email = (form.get("email") or [""])[0]
    password = (form.get("password") or [""])[0]
    if form.get("next"):
      next_url = form["next"][0]

  retry_after = host.login_limiter.check(client_ip)
  if retry_after > 0:
    msg = f"Too many failed sign-in attempts. Retry in {retry_after}s."
    if is_json:
      return throttled_response(
        client_ip=client_ip,
        retry_after=retry_after,
        event="auth_throttled",
        surface="web_login",
        message=msg,
        extra={"authenticated": False},
      )
    emit_audit_event(
      outcome="fail",
      event="auth_throttled",
      surface="web_login",
      ip=client_ip,
    )
    return bytes_response(
      render_login_page_html(
        next_url=next_url,
        error_message=msg,
        password_reset_enabled=host.password_reset_enabled,
      ),
      "text/html; charset=utf-8",
      status=HTTPStatus.TOO_MANY_REQUESTS,
      headers={"Retry-After": str(retry_after)},
    )

  acct = await asyncio.to_thread(host.auth.authenticate, email, password)
  if acct is None:
    host.login_limiter.record_failure(client_ip)
    emit_audit_event(
      outcome="fail",
      event="auth_failed",
      surface="web_login",
      ip=client_ip,
    )
    if is_json:
      return json_response(
        {"authenticated": False, "error": "Invalid email or password"},
        status=HTTPStatus.UNAUTHORIZED,
      )
    return bytes_response(
      render_login_page_html(
        next_url=next_url,
        error_message="Invalid email or password.",
        password_reset_enabled=host.password_reset_enabled,
      ),
      "text/html; charset=utf-8",
      status=HTTPStatus.UNAUTHORIZED,
    )

  host.login_limiter.record_success(client_ip)
  await asyncio.to_thread(
    host._activity_store.record_login,
    acct.account_id,
    now_ts=int(host._clock()),
  )
  emit_audit_event(
    outcome="ok",
    event="auth_ok",
    surface="web_login",
    ip=client_ip,
    account_id=acct.account_id,
  )

  session, set_cookie = host._issue_session_cookie(
    request, acct, revoke_existing=True
  )
  if is_json:
    return json_response(
      {
        "authenticated": True,
        "account_id": session.account_id,
        "email": session.email,
        "expires_at": session.expires_at,
      },
      headers=set_cookie,
    )
  return redirect_response(sanitize_next_url(next_url), headers=set_cookie)


async def handle_auth_logout(
  host: AuthRouteHost, request: web.Request
) -> web.StreamResponse:
  """Revoke the session cookie and release any matching client tuner slot."""
  if host._reject_cross_site(request):
    return json_response(
      {"error": "Cross-site logout is forbidden"},
      status=HTTPStatus.FORBIDDEN,
    )
  session = host._session_for(request)
  host.auth.revoke_session_from_headers(
    request.headers, now_ts=int(host._clock())
  )
  if session is not None:
    emit_audit_event(
      outcome="ok",
      event="logout",
      surface="web_logout",
      ip=host.resolve_client_ip(request),
      account_id=session.account_id,
    )
  client_id = request.query.get("client", "").strip() or None
  if client_id and session is not None:
    released = await host.tuner_for(session.account_id).release_all(
      client_id=client_id
    )
    if released:
      host._hls.clear_account(session.account_id)
      acct = host.auth.account_by_id(session.account_id)
      if acct is not None:
        host._release_web_claim(acct)
  extra = {
    "Set-Cookie": host.auth.build_clear_cookie_header(
      secure=host._is_https_request(request)
    )
  }
  return json_response({"authenticated": False}, headers=extra)


async def handle_auth_forgot_password(
  host: AuthRouteHost, request: web.Request
) -> web.StreamResponse:
  """Queue a rate-limited, enumeration-safe password reset email."""
  if host._reject_cross_site(request):
    return json_response(
      {"error": "Cross-site password reset is forbidden"},
      status=HTTPStatus.FORBIDDEN,
    )
  if not host.password_reset_enabled:
    return json_response(
      {"error": "Password reset via email is not enabled."},
      status=HTTPStatus.NOT_FOUND,
    )
  payload, err_resp = await read_json_object(request)
  if err_resp is not None:
    return err_resp
  assert payload is not None
  raw_email = payload.get("email")
  if not isinstance(raw_email, str):
    return json_response(
      {"error": "`email` must be a string."}, status=HTTPStatus.BAD_REQUEST
    )

  client_ip = host.resolve_client_ip(request)
  now_mono = float(host._clock())
  retry_after = host.reset_request_limiter.check(client_ip, now=now_mono)
  if retry_after > 0:
    return throttled_response(
      client_ip=client_ip,
      retry_after=retry_after,
      event="reset_throttled",
      surface="web_forgot_password",
      message=f"Too many password reset requests. Retry in {retry_after}s.",
    )
  host.reset_request_limiter.record_failure(client_ip, now=now_mono)

  acct = host.auth.account_by_email(raw_email)
  sender = host._active_email_sender()
  if (
    acct is not None
    and sender is not None
    and _allow_account_reset_send(host, acct.account_id, now_mono)
  ):
    reset_tok, _info = host.auth.create_password_reset_token(
      acct,
      ttl_sec=host._password_reset_ttl_sec,
      now_ts=int(now_mono),
    )
    reset_url = build_action_link(host, request, "/reset-password", reset_tok)
    host._spawn_background_task(
      send_password_reset_email_result(
        sender=sender,
        to_address=acct.email,
        reset_url=reset_url,
        ttl_sec=host._password_reset_ttl_sec,
      )
    )
  else:
    host.auth.run_dummy_reset_token_work()

  emit_audit_event(
    outcome="ok",
    event="reset_requested",
    surface="web_forgot_password",
    ip=client_ip,
    account_id=acct.account_id if acct is not None else "",
  )
  res_payload: ForgotPasswordResponseDict = {
    "ok": True,
    "message": GENERIC_PASSWORD_RESET_MESSAGE,
  }
  return json_response(res_payload)


async def _consume_password_token(
  host: AuthRouteHost,
  request: web.Request,
  *,
  verify_token: Callable[[str, int], PasswordResetTokenInfo | None],
  scope: str,
  surface: str,
  invalid_event: str,
  success_event: str,
  invalid_message: str,
  forbidden_message: str,
  disabled_message: str,
  require_email_enabled: bool,
) -> web.StreamResponse:
  if host._reject_cross_site(request):
    return json_response(
      {"error": forbidden_message},
      status=HTTPStatus.FORBIDDEN,
    )
  if require_email_enabled and not host.password_reset_enabled:
    return json_response(
      {"error": disabled_message},
      status=HTTPStatus.NOT_FOUND,
    )
  if not require_email_enabled and host._password_resetter is None:
    return json_response(
      {"error": disabled_message},
      status=HTTPStatus.NOT_IMPLEMENTED,
    )
  payload, err_resp = await read_json_object(request)
  if err_resp is not None:
    return err_resp
  assert payload is not None
  raw_token = payload.get("token")
  new_pw = payload.get("new_password")
  if not isinstance(raw_token, str) or not isinstance(new_pw, str):
    return json_response(
      {"error": "`token` and `new_password` must be strings."},
      status=HTTPStatus.BAD_REQUEST,
    )

  client_ip = host.resolve_client_ip(request)
  retry_after = host.login_limiter.check(client_ip, scope=scope)
  if retry_after > 0:
    return throttled_response(
      client_ip=client_ip,
      retry_after=retry_after,
      event="auth_throttled",
      surface=surface,
      message=f"Too many password attempts. Retry in {retry_after}s.",
    )

  clean_token = raw_token.strip()
  now_ts = int(host._clock())
  info = verify_token(clean_token, now_ts)
  if (
    info is None
    or info.jti in host._inflight_reset_jtis
    or info.account_id in host._inflight_account_pw_ops
  ):
    host.login_limiter.record_failure(client_ip, scope=scope)
    emit_audit_event(
      outcome="fail",
      event=invalid_event,
      surface=surface,
      ip=client_ip,
    )
    return json_response(
      {"error": invalid_message},
      status=HTTPStatus.BAD_REQUEST,
    )

  try:
    validate_new_web_password(new_pw)
  except ValueError as exc:
    return json_response({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)

  assert host._password_resetter is not None
  host._inflight_reset_jtis.add(info.jti)
  host._inflight_account_pw_ops.add(info.account_id)
  try:
    updated = await asyncio.to_thread(
      host._password_resetter, info.account_id, new_pw
    )
  except RuntimeError as exc:
    return json_response({"error": str(exc)}, status=HTTPStatus.CONFLICT)
  except (ValueError, KeyError) as exc:
    return json_response({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
  finally:
    host._inflight_reset_jtis.discard(info.jti)
    host._inflight_account_pw_ops.discard(info.account_id)

  await asyncio.to_thread(
    host.auth.revoke_reset_token_info,
    info,
    raw_token=clean_token,
    now_ts=now_ts,
  )
  await asyncio.to_thread(
    host._activity_store.record_login, updated.account_id, now_ts=now_ts
  )
  host.login_limiter.record_success(client_ip, scope=scope)
  emit_audit_event(
    outcome="ok",
    event=success_event,
    surface=surface,
    ip=client_ip,
    account_id=updated.account_id,
  )
  new_session, set_cookie = host._issue_session_cookie(
    request, updated, now_ts=now_ts, revoke_existing=True
  )
  res_payload: ResetPasswordResponseDict = {
    "ok": True,
    "authenticated": True,
    "account_id": new_session.account_id,
    "email": new_session.email,
    "expires_at": new_session.expires_at,
  }
  return json_response(res_payload, headers=set_cookie)


async def handle_auth_reset_password(
  host: AuthRouteHost, request: web.Request
) -> web.StreamResponse:
  """Consume a single-use reset token, update password, and sign in."""
  return await _consume_password_token(
    host,
    request,
    verify_token=lambda tok, now_ts: host.auth.verify_password_reset_token(
      tok, now_ts=now_ts
    ),
    scope="rst",
    surface="web_reset",
    invalid_event="reset_invalid_token",
    success_event="password_reset",
    invalid_message="This password reset link is invalid or has expired.",
    forbidden_message="Cross-site password reset is forbidden",
    disabled_message="Password reset via email is not enabled.",
    require_email_enabled=True,
  )


async def handle_auth_accept_invite(
  host: AuthRouteHost, request: web.Request
) -> web.StreamResponse:
  """Consume a single-use invite token, create password, and sign in."""
  return await _consume_password_token(
    host,
    request,
    verify_token=lambda tok, now_ts: host.auth.verify_invite_token(
      tok, now_ts=now_ts
    ),
    scope="inv",
    surface="web_invite",
    invalid_event="invite_invalid_token",
    success_event="invite_accepted",
    invalid_message="This invite link is invalid or has expired.",
    forbidden_message="Cross-site invite acceptance is forbidden",
    disabled_message="Account invites are not writable in this mode.",
    require_email_enabled=False,
  )


def _build_player_urls(
  host: AuthRouteHost, request: web.Request, account: UserAccount
) -> PlayerUrlsDict:
  if not host._xtream_api_enabled:
    return {
      "xtream_server_url": "",
      "m3u_url": "",
      "m3u_hls_url": "",
      "xmltv_url": "",
    }
  if host._player_base_url_provider is not None:
    base = host._player_base_url_provider(request.headers).rstrip("/")
  else:
    default_port = request.url.port or (
      443 if request.scheme == "https" else 80
    )
    base = format_advertised_base_url(
      request.headers,
      bind_host="127.0.0.1",
      bound_port=default_port,
      server_protocol=request.scheme or "http",
    ).rstrip("/")
  user_q = quote(account.xtream_username, safe="")
  pass_q = quote(account.xtream_password, safe="")
  return {
    "xtream_server_url": base,
    "m3u_url": f"{base}/get.php?username={user_q}&password={pass_q}&type=m3u_plus&output=ts",
    "m3u_hls_url": f"{base}/get.php?username={user_q}&password={pass_q}&type=m3u_plus&output=hls",
    "xmltv_url": f"{base}/xmltv.php?username={user_q}&password={pass_q}",
  }


async def _account_info_payload(
  host: AuthRouteHost,
  request: web.Request,
  account: UserAccount,
  *,
  force_refresh: bool = False,
  include_subscription: bool = True,
) -> AccountInfoResponseDict:
  options = await host.store.async_list_lineup_options()
  upstream_sub = (
    await host._upstream_account_provider(account, force_refresh)
    if (include_subscription and host._upstream_account_provider is not None)
    else None
  )
  return {
    "account_id": account.account_id,
    "email": account.email,
    "is_admin": host._is_admin_account(account),
    "xtream_username": account.xtream_username,
    "xtream_password": account.xtream_password,
    "xtream_lineup": account.lineup_id,
    "effective_xtream_lineup": host.store.resolve_lineup_key(account.lineup_id),
    "xtream_logo_theme": account.logo_theme,
    "effective_xtream_logo_theme": effective_logo_theme(account.logo_theme),
    "xtream_prefix_channel_numbers": account.prefix_channel_numbers,
    "effective_xtream_prefix_channel_numbers": effective_prefix_channel_numbers(
      account.prefix_channel_numbers
    ),
    "available_lineups": options,
    "player_urls": _build_player_urls(host, request, account),
    "upstream_subscription": upstream_sub,
  }


async def handle_account_get(
  host: AuthRouteHost, request: web.Request
) -> web.StreamResponse:
  """Return account settings, player URLs, and optional subscription info."""
  _session, account = require_request_context(request)
  include_raw = request.query.get("include_subscription", "").strip().lower()
  include_subscription = include_raw not in {"0", "false", "no"}
  force_refresh = (
    host._consume_refresh_cooldown(
      request,
      cache=host._last_manual_refresh_at,
      key=account.account_id,
    )
    if include_subscription
    else False
  )
  return json_response(
    await _account_info_payload(
      host,
      request,
      account,
      force_refresh=force_refresh,
      include_subscription=include_subscription,
    )
  )


async def handle_account_password(
  host: AuthRouteHost, request: web.Request
) -> web.StreamResponse:
  """Change the authenticated account's Web password and rotate cookies."""
  if host._password_changer is None:
    return json_response(
      {"error": "Password updates are not enabled in this mode."},
      status=HTTPStatus.NOT_IMPLEMENTED,
    )
  payload, err_resp = await read_json_object(request)
  if err_resp is not None:
    return err_resp
  assert payload is not None
  current_pw = payload.get("current_password")
  new_pw = payload.get("new_password")
  if not isinstance(current_pw, str) or not isinstance(new_pw, str):
    return json_response(
      {"error": "`current_password` and `new_password` must be strings."},
      status=HTTPStatus.BAD_REQUEST,
    )

  session, _account = require_request_context(request)
  client_ip = host.resolve_client_ip(request)
  pwd_scope = f"pwd:{session.account_id}"
  retry_after = host.login_limiter.check(client_ip, scope=pwd_scope)
  if retry_after > 0:
    return throttled_response(
      client_ip=client_ip,
      retry_after=retry_after,
      event="auth_throttled",
      surface="web_password",
      account_id=session.account_id,
      message=f"Too many failed password attempts. Retry in {retry_after}s.",
    )

  if session.account_id in host._inflight_account_pw_ops:
    return json_response(
      {"error": "Password update already in progress; please retry."},
      status=HTTPStatus.CONFLICT,
    )
  host._inflight_account_pw_ops.add(session.account_id)
  try:
    updated = await asyncio.to_thread(
      host._password_changer, session.account_id, current_pw, new_pw
    )
  except PermissionError as exc:
    host.login_limiter.record_failure(client_ip, scope=pwd_scope)
    emit_audit_event(
      outcome="fail",
      event="password_mismatch",
      surface="web_password",
      ip=client_ip,
      account_id=session.account_id,
    )
    return json_response({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
  except RuntimeError as exc:
    return json_response({"error": str(exc)}, status=HTTPStatus.CONFLICT)
  except (ValueError, KeyError) as exc:
    return json_response({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
  finally:
    host._inflight_account_pw_ops.discard(session.account_id)

  host.login_limiter.record_success(client_ip, scope=pwd_scope)
  emit_audit_event(
    outcome="ok",
    event="password_changed",
    surface="web_password",
    ip=client_ip,
    account_id=updated.account_id,
  )
  now_ts = int(host._clock())
  _new_session, set_cookie = host._issue_session_cookie(
    request, updated, now_ts=now_ts, revoke_existing=True
  )
  request[REQ_COOKIE_ROTATED_KEY] = True
  res_payload: PasswordChangeResponseDict = {
    "ok": True,
    "email": updated.email,
  }
  return json_response(res_payload, headers=set_cookie)


async def handle_account_regenerate_creds(
  host: AuthRouteHost, request: web.Request
) -> web.StreamResponse:
  """Rotate the caller's Bellhop Xtream API username and password."""
  if (rejected := reject_simple_content_type(request)) is not None:
    return rejected
  if host._stream_creds_regenerator is None:
    return json_response(
      {"error": "Credential regeneration is not enabled in this mode."},
      status=HTTPStatus.NOT_IMPLEMENTED,
    )
  session, _account = require_request_context(request)
  try:
    updated = await asyncio.to_thread(
      host._stream_creds_regenerator, session.account_id
    )
  except (ValueError, KeyError) as exc:
    return json_response({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
  emit_audit_event(
    outcome="ok",
    event="stream_creds_rotated",
    surface="web_account",
    ip=host.resolve_client_ip(request),
    account_id=updated.account_id,
  )
  return json_response(await _account_info_payload(host, request, updated))


async def _handle_account_setting_update(
  host: AuthRouteHost,
  request: web.Request,
  *,
  field: str,
  setter: Callable[[str, _SettingT], UserAccount] | None,
  disabled_msg: str,
  validate: Callable[[str], _SettingT] | None = None,
  parse_raw: Callable[[object], _SettingT] | None = None,
) -> web.StreamResponse:
  if setter is None:
    return json_response(
      {"error": disabled_msg}, status=HTTPStatus.NOT_IMPLEMENTED
    )
  payload, err_resp = await read_json_object(request)
  if err_resp is not None:
    return err_resp
  assert payload is not None
  raw_val = payload.get(field)
  try:
    if parse_raw is not None:
      target = parse_raw(raw_val)
    else:
      assert validate is not None
      if raw_val is not None and not isinstance(raw_val, str):
        return json_response(
          {"error": f"`{field}` must be a string or null."},
          status=HTTPStatus.BAD_REQUEST,
        )
      cleaned = raw_val.strip() if isinstance(raw_val, str) else ""
      target = validate(cleaned)
  except ValueError as exc:
    return json_response({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
  session, _account = require_request_context(request)
  try:
    updated = await asyncio.to_thread(setter, session.account_id, target)
  except (ValueError, KeyError) as exc:
    return json_response({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
  return json_response(await _account_info_payload(host, request, updated))


async def handle_account_lineup(
  host: AuthRouteHost, request: web.Request
) -> web.StreamResponse:
  """Persist the account's active Xtream API lineup selection."""
  options = await host.store.async_list_lineup_options()
  valid_keys = {opt["key"] for opt in options}

  def _validate_lineup(cleaned: str) -> str | None:
    if cleaned and cleaned not in valid_keys:
      raise ValueError(f"Unknown lineup {cleaned!r}.")
    return cleaned or None

  return await _handle_account_setting_update(
    host,
    request,
    field="lineup",
    setter=host._account_lineup_setter,
    disabled_msg="Lineup selection is not writable in this mode.",
    validate=_validate_lineup,
  )


async def handle_account_logo_theme(
  host: AuthRouteHost, request: web.Request
) -> web.StreamResponse:
  """Persist the account's preferred Xtream API logo theme."""
  return await _handle_account_setting_update(
    host,
    request,
    field="logo_theme",
    setter=host._account_logo_theme_setter,
    disabled_msg="Logo style selection is not writable in this mode.",
    validate=validate_logo_theme,
  )


async def handle_account_channel_prefix(
  host: AuthRouteHost, request: web.Request
) -> web.StreamResponse:
  """Persist the account's channel-number prefix preference."""
  return await _handle_account_setting_update(
    host,
    request,
    field="prefix_channel_numbers",
    setter=host._account_prefix_setter,
    disabled_msg="Channel number prefix selection is not writable in this mode.",
    parse_raw=validate_prefix_channel_numbers,
  )


def register_auth_and_account_routes(
  app: web.Application,
  host: AuthRouteHost,
  *,
  protect: Callable[[Handler], Handler],
) -> None:
  """Register public `/login`/`/api/auth/*` and protected `/api/account*`."""
  r = app.router
  r.add_get("/login", bind_route(host, handle_login_page))
  r.add_get("/reset-password", bind_route(host, handle_reset_password_page))
  r.add_get("/accept-invite", bind_route(host, handle_accept_invite_page))
  r.add_get("/api/auth/status", bind_route(host, handle_auth_status))
  r.add_post("/api/auth/login", bind_route(host, handle_auth_login))
  r.add_post("/api/auth/logout", bind_route(host, handle_auth_logout))
  r.add_post(
    "/api/auth/forgot-password",
    bind_route(host, handle_auth_forgot_password),
  )
  r.add_post(
    "/api/auth/reset-password",
    bind_route(host, handle_auth_reset_password),
  )
  r.add_post(
    "/api/auth/accept-invite",
    bind_route(host, handle_auth_accept_invite),
  )

  r.add_get("/api/account", protect(bind_route(host, handle_account_get)))
  r.add_post(
    "/api/account/password",
    protect(bind_route(host, handle_account_password)),
  )
  r.add_post(
    "/api/account/stream-credentials/regenerate",
    protect(bind_route(host, handle_account_regenerate_creds)),
  )
  r.add_post(
    "/api/account/lineup", protect(bind_route(host, handle_account_lineup))
  )
  r.add_post(
    "/api/account/logo-theme",
    protect(bind_route(host, handle_account_logo_theme)),
  )
  r.add_post(
    "/api/account/channel-prefix",
    protect(bind_route(host, handle_account_channel_prefix)),
  )

"""Admin account, invite, reveal, and upstream validation route handlers."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from http import HTTPStatus
from typing import Any, Literal, Protocol

from aiohttp import web

from bellhop.common.account_activity import (
  AccountActivityRecord,
  AccountActivityStore,
)
from bellhop.common.accounts import (
  UpstreamValidity,
  UserAccount,
  classify_upstream_validity,
  effective_logo_theme,
  effective_prefix_channel_numbers,
  is_last_admin,
  select_pipeline_accounts,
  validate_account_id,
  validate_email,
  validate_logo_theme,
)
from bellhop.common.api_contracts import (
  AdminAccountCreateResponseDict,
  AdminAccountDeleteResponseDict,
  AdminAccountDict,
  AdminAccountMutationResponseDict,
  AdminAccountResendInviteResponseDict,
  AdminAccountResetEmailResponseDict,
  AdminAccountRevealResponseDict,
  AdminAccountsListResponseDict,
  AdminInviteDeliveryDict,
  AdminValidateUpstreamResponseDict,
  TunerActiveInfoDict,
)
from bellhop.common.http_utils import IpNetwork, LoginRateLimiter, json_response
from bellhop.common.logging_utils import emit_audit_event
from bellhop.common.mailer import EmailSenderProtocol
from bellhop.common.tuner_usage import (
  TunerUsageSnapshot,
  TunerUsageTracker,
  UpstreamTunerInfo,
  summarize_tuner_usage,
)
from bellhop.web.auth import SessionInfo
from bellhop.web.auth_routes import (
  AuthRouteHost,
  build_action_link,
  send_invite_email,
  send_password_reset_email_result,
)
from bellhop.web.http_helpers import (
  REQ_COOKIE_ROTATED_KEY,
  Handler,
  format_active_web_channel,
  is_json_content_type,
  read_json_object,
  require_admin_request,
  throttled_response,
)
from bellhop.web.store import LineupGuideStore
from bellhop.web.tuner import TunerSessionManager

_NO_STORE_HEADERS = {
  "Cache-Control": "no-store",
  "Pragma": "no-cache",
}
_VALID_REVEAL_FIELDS: frozenset[str] = frozenset(
  {"xtream_password", "upstream_password"}
)

AdminUpstreamValidator = Callable[
  [str, str], Awaitable[tuple[bool, UpstreamTunerInfo | None, str]]
]
AdminAccountCreator = Callable[..., UserAccount]
AdminAccountUpdater = Callable[..., tuple[UserAccount, bool]]
AdminAccountDeleter = Callable[..., UserAccount]
_AdminHandler = Callable[
  ["AdminAccountsHost", web.Request, SessionInfo],
  Awaitable[web.StreamResponse],
]


class AdminAccountsHost(AuthRouteHost, Protocol):
  """Minimal `WebGuideApp` surface required by `/api/admin/accounts*`."""

  store: LineupGuideStore
  trust_proxy_headers: bool
  _trusted_proxy_networks: tuple[IpNetwork, ...]
  _upstream_server_url: str
  _upstream_config_provider: Callable[[], tuple[str, str]] | None
  _tuner_usage: TunerUsageTracker | None
  _tuners: dict[str, TunerSessionManager]
  _active_web_accounts: dict[str, UserAccount]
  _activity_store: AccountActivityStore
  _server_protocol: str
  _password_reset_ttl_sec: int
  _invite_ttl_sec: int
  _last_admin_accounts_refresh_at: dict[str, float]
  _admin_validate_sem: asyncio.Semaphore
  _admin_action_limiter: LoginRateLimiter
  _admin_account_creator: AdminAccountCreator | None
  _admin_account_updater: AdminAccountUpdater | None
  _admin_account_deleter: AdminAccountDeleter | None
  _admin_invite_lock_rotator: Callable[..., UserAccount] | None
  _admin_upstream_validator: AdminUpstreamValidator | None
  _stream_creds_regenerator: Callable[[str], UserAccount] | None

  def active_tuner_for(self, account_id: str) -> TunerActiveInfoDict | None: ...
  def _is_https_request(self, request: web.Request) -> bool: ...
  def _configured_public_base_urls(self) -> tuple[str, ...]: ...
  def _active_email_sender(self) -> EmailSenderProtocol | None: ...
  def _release_web_claim(
    self,
    account: UserAccount,
    *,
    session_token: str = "",
    schedule_teardown: bool = True,
  ) -> None: ...


def _resolve_upstream_server_url(host: AdminAccountsHost) -> str:
  if host._upstream_config_provider is not None:
    server_url, _fmt = host._upstream_config_provider()
    return server_url
  return host._upstream_server_url


def _admin_accounts_writable(host: AdminAccountsHost) -> bool:
  return (
    host._admin_account_creator is not None
    and host._admin_account_updater is not None
    and host._admin_account_deleter is not None
    and host._admin_invite_lock_rotator is not None
    and host._stream_creds_regenerator is not None
  )


def _conflict_status(message: str) -> HTTPStatus:
  low = message.lower()
  if "collision" in low or "already" in low or "duplicate" in low:
    return HTTPStatus.CONFLICT
  return HTTPStatus.BAD_REQUEST


def _not_found(account_id: str) -> web.Response:
  return json_response(
    {"error": f"Account {account_id!r} not found."},
    status=HTTPStatus.NOT_FOUND,
  )


def _audit_admin(
  host: AdminAccountsHost,
  request: web.Request,
  *,
  event: str,
  target: str,
  outcome: Literal["ok", "fail"] = "ok",
) -> None:
  emit_audit_event(
    outcome=outcome,
    event=event,
    surface="web_admin",
    ip=host.resolve_client_ip(request),
    account_id=target,
  )


def _check_admin_rate_limit(
  host: AdminAccountsHost,
  request: web.Request,
  session: SessionInfo,
  *,
  action: str,
) -> web.Response | None:
  client_ip = host.resolve_client_ip(request)
  scope = f"{action}:{session.account_id}"
  retry_after = host._admin_action_limiter.check(client_ip, scope=scope)
  if retry_after > 0:
    return throttled_response(
      client_ip=client_ip,
      retry_after=retry_after,
      event="auth_throttled",
      surface="web_admin",
      account_id=session.account_id,
      message=f"Too many {action} requests. Retry in {retry_after}s.",
    )
  host._admin_action_limiter.record_failure(client_ip, scope=scope)
  return None


def _admin_route(
  host: AdminAccountsHost,
  handler: _AdminHandler,
  *,
  require_json: bool = False,
) -> Handler:
  async def _bound(request: web.Request) -> web.StreamResponse:
    session, _account, denied = require_admin_request(host, request)
    if denied is not None:
      return denied
    if require_json and not is_json_content_type(request):
      return json_response(
        {"error": "Content-Type must be application/json."},
        status=HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
      )
    return await handler(host, request, session)

  return _bound


def _validation_payload(
  *,
  ok: bool,
  valid: bool,
  duplicate: bool,
  duplicate_account_id: str | None,
  validity: UpstreamValidity,
  message: str,
  status: str = "Unknown",
  exp_date: str | None = None,
  is_trial: bool = False,
  active_connections: int = 0,
  max_connections: int = 1,
) -> AdminValidateUpstreamResponseDict:
  return {
    "ok": ok,
    "valid": valid,
    "duplicate": duplicate,
    "duplicate_account_id": duplicate_account_id,
    "status": status,
    "validity": validity,
    "exp_date": exp_date,
    "is_trial": is_trial,
    "active_connections": active_connections,
    "max_connections": max_connections,
    "message": message,
  }


def _build_admin_account_dict(
  host: AdminAccountsHost,
  acct: UserAccount,
  *,
  all_accounts: Sequence[UserAccount],
  acting_account_id: str,
  snap: TunerUsageSnapshot | None,
  activity: AccountActivityRecord,
  now_ts: int,
) -> AdminAccountDict:
  pipeline_ids = {a.account_id for a in select_pipeline_accounts(all_accounts)}
  is_admin = acct.account_id in pipeline_ids
  is_self = acct.account_id == acting_account_id
  delete_blocked_reason = (
    "Cannot delete your own active account." if is_self else None
  )

  active_web = host.active_tuner_for(acct.account_id)
  web_channel, web_mode = format_active_web_channel(active_web)
  metrics = summarize_tuner_usage(
    snap, web_active_fallback=active_web is not None
  )
  validity = classify_upstream_validity(
    status=metrics.status,
    exp_date=metrics.exp_date,
    upstream_error=metrics.upstream_error,
    now_ts=now_ts,
  )
  invite_expired = bool(
    activity.invite_pending
    and activity.invite_expires_at is not None
    and now_ts >= activity.invite_expires_at
  )
  return {
    "account_id": acct.account_id,
    "email": acct.email,
    "is_admin": is_admin,
    "is_self": is_self,
    "can_delete": delete_blocked_reason is None,
    "delete_blocked_reason": delete_blocked_reason,
    "can_demote": not is_last_admin(acct, all_accounts),
    "xtream_username": acct.xtream_username,
    "upstream_username": acct.upstream_username,
    "xtream_lineup": acct.lineup_id,
    "effective_xtream_lineup": host.store.resolve_lineup_key(acct.lineup_id),
    "xtream_logo_theme": acct.logo_theme,
    "effective_xtream_logo_theme": effective_logo_theme(acct.logo_theme),
    "xtream_prefix_channel_numbers": acct.prefix_channel_numbers,
    "effective_xtream_prefix_channel_numbers": effective_prefix_channel_numbers(
      acct.prefix_channel_numbers
    ),
    "upstream_status": metrics.status,
    "upstream_validity": validity,
    "upstream_exp_date": metrics.exp_date,
    "upstream_is_trial": metrics.is_trial,
    "upstream_fetched_at": metrics.fetched_at,
    "upstream_error": metrics.upstream_error,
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
    "last_login_at": activity.last_login_at,
    "invite_pending": activity.invite_pending,
    "invite_sent_at": activity.invite_sent_at,
    "invite_expires_at": activity.invite_expires_at,
    "invite_expired": invite_expired,
    "last_xtream_channel": activity.last_xtream_channel,
    "last_xtream_at": activity.last_xtream_at,
  }


async def _fetch_tuner_snapshot(
  host: AdminAccountsHost,
  acct: UserAccount,
  *,
  force_refresh: bool,
) -> TunerUsageSnapshot | None:
  if host._tuner_usage is None:
    return None
  server_url = _resolve_upstream_server_url(host)
  return await host._tuner_usage.get_usage(
    server_url,
    acct,
    purpose="status",
    force_refresh=force_refresh,
  )


async def _build_single_account_dict(
  host: AdminAccountsHost,
  acct: UserAccount,
  *,
  acting_account_id: str,
  force_refresh: bool = False,
) -> AdminAccountDict:
  all_accounts = host.auth.accounts()
  snap = await _fetch_tuner_snapshot(host, acct, force_refresh=force_refresh)
  activity = await asyncio.to_thread(host._activity_store.get, acct.account_id)
  return _build_admin_account_dict(
    host,
    acct,
    all_accounts=all_accounts,
    acting_account_id=acting_account_id,
    snap=snap,
    activity=activity,
    now_ts=int(host._clock()),
  )


async def _teardown_account_runtime(
  host: AdminAccountsHost,
  account: UserAccount,
  *,
  remove_tuner: bool,
  schedule_teardown: bool,
  extra_claim_account: UserAccount | None = None,
) -> None:
  tuner = host._tuners.get(account.account_id)
  if tuner is not None:
    await tuner.release_all()
  host._hls.clear_account(account.account_id)
  host._release_web_claim(account, schedule_teardown=schedule_teardown)
  if (
    extra_claim_account is not None
    and extra_claim_account.upstream_username != account.upstream_username
  ):
    host._release_web_claim(
      extra_claim_account, schedule_teardown=schedule_teardown
    )
  if remove_tuner:
    host._tuners.pop(account.account_id, None)
  if host._tuner_usage is not None:
    server_url = _resolve_upstream_server_url(host)
    host._tuner_usage.invalidate_upstream_for(server_url, account)
    if (
      extra_claim_account is not None
      and extra_claim_account.upstream_username != account.upstream_username
    ):
      host._tuner_usage.invalidate_upstream_for(server_url, extra_claim_account)


async def _validate_candidate_upstream(
  host: AdminAccountsHost,
  username: str,
  password: str,
  *,
  exclude_account_id: str | None = None,
) -> AdminValidateUpstreamResponseDict:
  clean_user = username.strip()
  dup_acct = next(
    (
      a
      for a in host.auth.accounts()
      if a.upstream_username == clean_user
      and (exclude_account_id is None or a.account_id != exclude_account_id)
    ),
    None,
  )
  duplicate = dup_acct is not None
  dup_id = dup_acct.account_id if dup_acct is not None else None

  if not clean_user or not password:
    return _validation_payload(
      ok=False,
      valid=False,
      duplicate=duplicate,
      duplicate_account_id=dup_id,
      validity="invalid",
      message="Enter both upstream username and password.",
    )

  if host._admin_upstream_validator is None:
    return _validation_payload(
      ok=False,
      valid=False,
      duplicate=duplicate,
      duplicate_account_id=dup_id,
      validity="unreachable",
      message="Upstream validation is not configured in this mode.",
    )

  async with host._admin_validate_sem:
    if host._tuner_usage is not None:
      async with host._tuner_usage.pace_host_request(
        _resolve_upstream_server_url(host)
      ):
        ok, info, err_msg = await host._admin_upstream_validator(
          clean_user, password
        )
    else:
      ok, info, err_msg = await host._admin_upstream_validator(
        clean_user, password
      )
  now_ts = int(host._clock())
  if info is not None:
    validity = classify_upstream_validity(
      status=info.status,
      exp_date=info.exp_date,
      upstream_error=not ok,
      now_ts=now_ts,
    )
    status = info.status
    exp_date = info.exp_date
    is_trial = info.is_trial
    active_cons = info.active_connections
    max_cons = info.max_connections
  else:
    validity = "unreachable"
    status = "Unknown"
    exp_date = None
    is_trial = False
    active_cons = 0
    max_cons = 1

  valid = bool(ok and not duplicate and validity in {"ok", "expiring_soon"})
  if duplicate:
    message = (
      f"Upstream username {clean_user!r} is already assigned to account "
      f"{dup_id!r}."
    )
  elif not ok:
    message = err_msg or "Upstream credential validation failed."
  elif validity == "expired":
    message = "Upstream account is expired."
  elif validity == "expiring_soon":
    message = f"Valid active account ({max_cons} max conn) — expiring soon."
  elif validity == "ok":
    message = f"Valid active account ({max_cons} max conn)."
  else:
    message = f"Upstream account status is {status!r}."

  return _validation_payload(
    ok=ok,
    valid=valid,
    duplicate=duplicate,
    duplicate_account_id=dup_id,
    status=status,
    validity=validity,
    exp_date=exp_date,
    is_trial=is_trial,
    active_connections=active_cons,
    max_connections=max_cons,
    message=message,
  )


async def _mint_and_deliver_invite(
  host: AdminAccountsHost,
  request: web.Request,
  acct: UserAccount,
  *,
  now_ts: int,
  send_email: bool = True,
) -> AdminInviteDeliveryDict:
  invite_tok, info = host.auth.create_invite_token(
    acct, ttl_sec=host._invite_ttl_sec, now_ts=now_ts
  )
  if host.auth.account_by_id(acct.account_id) is not None:
    await asyncio.to_thread(
      host._activity_store.record_invite,
      acct.account_id,
      sent_at=info.issued_at,
      expires_at=info.expires_at,
    )
  invite_url = build_action_link(host, request, "/accept-invite", invite_tok)
  if send_email:
    email_status, email_error = await send_invite_email(
      sender=host._active_email_sender(),
      to_address=acct.email,
      invite_url=invite_url,
      ttl_sec=host._invite_ttl_sec,
    )
  else:
    email_status, email_error = "skipped", None
  return {
    "invite_url": invite_url,
    "invite_sent_at": info.issued_at,
    "invite_expires_at": info.expires_at,
    "email_status": email_status,
    "email_error": email_error,
  }


def _optional_str_or_none(
  payload: dict[str, Any], key: str
) -> tuple[str | None, web.Response | None]:
  raw = payload.get(key)
  if raw is None:
    return None, None
  if not isinstance(raw, str):
    return None, json_response(
      {"error": f"`{key}` must be a string or null."},
      status=HTTPStatus.BAD_REQUEST,
    )
  return raw.strip() or None, None


async def handle_admin_accounts_list(
  host: AdminAccountsHost, request: web.Request, session: SessionInfo
) -> web.StreamResponse:
  """List accounts joined with automatic upstream validity & activity state."""
  force_refresh = host._consume_refresh_cooldown(
    request,
    cache=host._last_admin_accounts_refresh_at,
    key=session.account_id,
  )
  accounts = host.auth.accounts()
  snaps = await asyncio.gather(
    *(
      _fetch_tuner_snapshot(host, acct, force_refresh=force_refresh)
      for acct in accounts
    )
  )
  activities = await asyncio.to_thread(host._activity_store.snapshot)
  options = await host.store.async_list_lineup_options()
  now_ts = int(host._clock())
  rows = [
    _build_admin_account_dict(
      host,
      acct,
      all_accounts=accounts,
      acting_account_id=session.account_id,
      snap=snap,
      activity=activities.get(acct.account_id, AccountActivityRecord()),
      now_ts=now_ts,
    )
    for acct, snap in zip(accounts, snaps, strict=True)
  ]
  payload: AdminAccountsListResponseDict = {
    "server_timestamp": now_ts,
    "writable": _admin_accounts_writable(host),
    "email_configured": host._active_email_sender() is not None,
    "invite_ttl_sec": host._invite_ttl_sec,
    "upstream_server_url": _resolve_upstream_server_url(host),
    "available_lineups": options,
    "accounts": rows,
  }
  return json_response(payload)


async def handle_admin_validate_upstream(
  host: AdminAccountsHost, request: web.Request, session: SessionInfo
) -> web.StreamResponse:
  """Validate candidate upstream credentials without consuming a tuner slot."""
  if (
    limited := _check_admin_rate_limit(
      host, request, session, action="validate_upstream"
    )
  ) is not None:
    return limited
  payload, err_resp = await read_json_object(request)
  if err_resp is not None:
    return err_resp
  assert payload is not None
  username = payload.get("upstream_username")
  password = payload.get("upstream_password")
  exclude_raw = payload.get("exclude_account_id")
  if not isinstance(username, str) or not isinstance(password, str):
    return json_response(
      {"error": "`upstream_username` and `upstream_password` must be strings."},
      status=HTTPStatus.BAD_REQUEST,
    )
  exclude_id = (
    exclude_raw.strip()
    if isinstance(exclude_raw, str) and exclude_raw.strip()
    else None
  )
  effective_password = password
  if not effective_password and exclude_id is not None:
    existing = host.auth.account_by_id(exclude_id)
    if existing is not None:
      effective_password = existing.upstream_password
  result = await _validate_candidate_upstream(
    host, username, effective_password, exclude_account_id=exclude_id
  )
  return json_response(result, headers=_NO_STORE_HEADERS)


def _preflight_local_account_fields(
  host: AdminAccountsHost,
  *,
  account_id: str,
  email: str,
  upstream_username: str,
  logo_theme: str | None,
) -> web.Response | None:
  try:
    aid = validate_account_id(account_id)
    norm_email = validate_email(email, account_id=aid)
    validate_logo_theme(logo_theme, account_id=aid)
  except ValueError as exc:
    return json_response({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)

  clean_up = upstream_username.strip()
  for existing in host.auth.accounts():
    if existing.account_id.lower() == aid:
      return json_response(
        {"error": f"Duplicate account identifier {aid!r}."},
        status=HTTPStatus.CONFLICT,
      )
    if existing.email == norm_email:
      return json_response(
        {"error": f"Account email collision for {norm_email!r}."},
        status=HTTPStatus.CONFLICT,
      )
    if existing.upstream_username == clean_up:
      return json_response(
        {
          "error": (
            f"Upstream Xtream credential collision for {clean_up!r} "
            f"(already assigned to {existing.account_id!r})."
          )
        },
        status=HTTPStatus.CONFLICT,
      )
  return None


async def handle_admin_account_create(
  host: AdminAccountsHost, request: web.Request, session: SessionInfo
) -> web.StreamResponse:
  """Create a new account (hard-gated on upstream validation) & mint invite."""
  if host._admin_account_creator is None:
    return json_response(
      {"error": "Account creation is not enabled in this mode."},
      status=HTTPStatus.NOT_IMPLEMENTED,
    )
  payload, err_resp = await read_json_object(request)
  if err_resp is not None:
    return err_resp
  assert payload is not None

  account_id = payload.get("account_id")
  email = payload.get("email")
  up_user = payload.get("upstream_username")
  up_pass = payload.get("upstream_password")
  pipeline_raw = payload.get("pipeline", False)
  prefix_raw = payload.get("prefix_channel_numbers")
  send_email_raw = payload.get("send_email", True)
  if (
    not isinstance(account_id, str)
    or not isinstance(email, str)
    or not isinstance(up_user, str)
    or not isinstance(up_pass, str)
  ):
    return json_response(
      {
        "error": (
          "`account_id`, `email`, `upstream_username`, and "
          "`upstream_password` must be strings."
        )
      },
      status=HTTPStatus.BAD_REQUEST,
    )
  if not isinstance(pipeline_raw, bool):
    return json_response(
      {"error": "`pipeline` must be a boolean."},
      status=HTTPStatus.BAD_REQUEST,
    )
  if not isinstance(send_email_raw, bool):
    return json_response(
      {"error": "`send_email` must be a boolean."},
      status=HTTPStatus.BAD_REQUEST,
    )
  if prefix_raw is not None and not isinstance(prefix_raw, bool):
    return json_response(
      {"error": "`prefix_channel_numbers` must be a boolean or null."},
      status=HTTPStatus.BAD_REQUEST,
    )
  lineup_id, lineup_err = _optional_str_or_none(payload, "lineup_id")
  if lineup_err is not None:
    return lineup_err
  logo_theme, logo_err = _optional_str_or_none(payload, "logo_theme")
  if logo_err is not None:
    return logo_err

  if (
    local_err := _preflight_local_account_fields(
      host,
      account_id=account_id,
      email=email,
      upstream_username=up_user,
      logo_theme=logo_theme,
    )
  ) is not None:
    return local_err

  validation = await _validate_candidate_upstream(host, up_user, up_pass)
  if not validation["valid"]:
    status = (
      HTTPStatus.CONFLICT if validation["duplicate"] else HTTPStatus.BAD_REQUEST
    )
    return json_response(
      {"error": validation["message"], "validation": validation},
      status=status,
      headers=_NO_STORE_HEADERS,
    )

  try:
    created = await asyncio.to_thread(
      host._admin_account_creator,
      account_id=account_id,
      email=email,
      upstream_username=up_user,
      upstream_password=up_pass,
      pipeline=pipeline_raw,
      lineup_id=lineup_id,
      logo_theme=logo_theme,
      prefix_channel_numbers=prefix_raw,
    )
  except ValueError as exc:
    msg = str(exc)
    return json_response({"error": msg}, status=_conflict_status(msg))

  if host._tuner_usage is not None:
    host._tuner_usage.invalidate_upstream_for(
      _resolve_upstream_server_url(host), created
    )

  now_ts = int(host._clock())
  invite = await _mint_and_deliver_invite(
    host, request, created, now_ts=now_ts, send_email=send_email_raw
  )
  _audit_admin(
    host,
    request,
    event="admin_account_created",
    target=f"{session.account_id}:{created.account_id}",
  )
  acct_dict = await _build_single_account_dict(
    host, created, acting_account_id=session.account_id
  )
  res: AdminAccountCreateResponseDict = {
    "ok": True,
    "account": acct_dict,
    "invite": invite,
  }
  return json_response(
    res, status=HTTPStatus.CREATED, headers=_NO_STORE_HEADERS
  )


async def handle_admin_account_update(
  host: AdminAccountsHost, request: web.Request, session: SessionInfo
) -> web.StreamResponse:
  """Update account identity, player defaults, role, or upstream credentials."""
  if host._admin_account_updater is None:
    return json_response(
      {"error": "Account updates are not enabled in this mode."},
      status=HTTPStatus.NOT_IMPLEMENTED,
    )
  target_id = request.match_info.get("account_id", "").strip()
  payload, err_resp = await read_json_object(request)
  if err_resp is not None:
    return err_resp
  assert payload is not None

  if (
    "prefix_channel_numbers" in payload
    and payload["prefix_channel_numbers"] is not None
    and not isinstance(payload["prefix_channel_numbers"], bool)
  ):
    return json_response(
      {"error": "`prefix_channel_numbers` must be a boolean or null."},
      status=HTTPStatus.BAD_REQUEST,
    )

  kwargs: dict[str, Any] = {}
  for key in (
    "email",
    "upstream_username",
    "upstream_password",
    "pipeline",
    "lineup_id",
    "logo_theme",
    "prefix_channel_numbers",
  ):
    if key in payload:
      kwargs[key] = payload[key]

  prev_acct = host._active_web_accounts.get(
    target_id
  ) or host.auth.account_by_id(target_id)
  try:
    updated, upstream_changed = await asyncio.to_thread(
      host._admin_account_updater, target_id, **kwargs
    )
  except KeyError:
    return _not_found(target_id)
  except ValueError as exc:
    msg = str(exc)
    return json_response({"error": msg}, status=_conflict_status(msg))

  if upstream_changed:
    teardown_primary = prev_acct if prev_acct is not None else updated
    await _teardown_account_runtime(
      host,
      teardown_primary,
      remove_tuner=False,
      schedule_teardown=True,
      extra_claim_account=updated,
    )

  cookie_headers: dict[str, str] | None = None
  if (
    updated.account_id == session.account_id
    and prev_acct is not None
    and updated.email != prev_acct.email
  ):
    _new_session, cookie_headers = host._issue_session_cookie(
      request,
      updated,
      now_ts=int(host._clock()),
      revoke_existing=True,
    )
    request[REQ_COOKIE_ROTATED_KEY] = True

  _audit_admin(
    host,
    request,
    event="admin_account_updated",
    target=f"{session.account_id}:{updated.account_id}",
  )
  acct_dict = await _build_single_account_dict(
    host,
    updated,
    acting_account_id=session.account_id,
    force_refresh=upstream_changed,
  )
  res: AdminAccountMutationResponseDict = {"ok": True, "account": acct_dict}
  return json_response(res, headers=cookie_headers)


async def handle_admin_account_delete(
  host: AdminAccountsHost, request: web.Request, session: SessionInfo
) -> web.StreamResponse:
  """Delete an account, tear down active relays, and remove activity state."""
  if host._admin_account_deleter is None:
    return json_response(
      {"error": "Account deletion is not enabled in this mode."},
      status=HTTPStatus.NOT_IMPLEMENTED,
    )
  target_id = request.match_info.get("account_id", "").strip()
  try:
    deleted = await asyncio.to_thread(
      host._admin_account_deleter,
      target_id,
      acting_account_id=session.account_id,
    )
  except KeyError:
    return _not_found(target_id)
  except ValueError as exc:
    return json_response({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)

  await _teardown_account_runtime(
    host, deleted, remove_tuner=True, schedule_teardown=False
  )
  await asyncio.to_thread(host._activity_store.delete, deleted.account_id)
  _audit_admin(
    host,
    request,
    event="admin_account_deleted",
    target=f"{session.account_id}:{deleted.account_id}",
  )
  res: AdminAccountDeleteResponseDict = {
    "ok": True,
    "account_id": deleted.account_id,
  }
  return json_response(res)


async def handle_admin_account_reveal(
  host: AdminAccountsHost, request: web.Request, session: SessionInfo
) -> web.StreamResponse:
  """Return one audited password field (`no-store`) for an account."""
  if (
    limited := _check_admin_rate_limit(host, request, session, action="reveal")
  ) is not None:
    return limited
  payload, err_resp = await read_json_object(request)
  if err_resp is not None:
    return err_resp
  assert payload is not None
  field_raw = payload.get("field")
  field = field_raw.strip() if isinstance(field_raw, str) else ""
  if field not in _VALID_REVEAL_FIELDS:
    return json_response(
      {"error": "`field` must be 'xtream_password' or 'upstream_password'."},
      status=HTTPStatus.BAD_REQUEST,
    )
  target_id = request.match_info.get("account_id", "").strip()
  acct = host.auth.account_by_id(target_id)
  if acct is None:
    return _not_found(target_id)
  value = (
    acct.xtream_password
    if field == "xtream_password"
    else acct.upstream_password
  )
  _audit_admin(
    host,
    request,
    event="admin_secret_revealed",
    target=f"{session.account_id}:{acct.account_id}:{field}",
  )
  res: AdminAccountRevealResponseDict = {
    "ok": True,
    "account_id": acct.account_id,
    "field": field,
    "value": value,
  }
  return json_response(res, headers=_NO_STORE_HEADERS)


async def handle_admin_account_resend_invite(
  host: AdminAccountsHost, request: web.Request, session: SessionInfo
) -> web.StreamResponse:
  """Invalidate older invite links, mint a fresh 48h token, and resend email."""
  if host._admin_invite_lock_rotator is None:
    return json_response(
      {"error": "Invite rotation is not enabled in this mode."},
      status=HTTPStatus.NOT_IMPLEMENTED,
    )
  if (
    limited := _check_admin_rate_limit(
      host, request, session, action="resend_invite"
    )
  ) is not None:
    return limited
  target_id = request.match_info.get("account_id", "").strip()
  acct = host.auth.account_by_id(target_id)
  if acct is None:
    return _not_found(target_id)
  activity = await asyncio.to_thread(host._activity_store.get, acct.account_id)
  if not activity.invite_pending:
    return json_response(
      {"error": "Account has already accepted its invite."},
      status=HTTPStatus.CONFLICT,
    )
  if acct.account_id in host._inflight_account_pw_ops:
    return json_response(
      {"error": "Account invite/password update already in progress."},
      status=HTTPStatus.CONFLICT,
    )
  host._inflight_account_pw_ops.add(acct.account_id)
  try:
    rotated = await asyncio.to_thread(
      host._admin_invite_lock_rotator,
      acct.account_id,
      expected_old_hash=acct.web_password_hash,
    )
  except KeyError:
    return _not_found(target_id)
  except RuntimeError as exc:
    return json_response({"error": str(exc)}, status=HTTPStatus.CONFLICT)
  finally:
    host._inflight_account_pw_ops.discard(acct.account_id)

  now_ts = int(host._clock())
  invite = await _mint_and_deliver_invite(host, request, rotated, now_ts=now_ts)
  _audit_admin(
    host,
    request,
    event="admin_invite_resent",
    target=f"{session.account_id}:{rotated.account_id}",
  )
  acct_dict = await _build_single_account_dict(
    host, rotated, acting_account_id=session.account_id
  )
  res: AdminAccountResendInviteResponseDict = {
    "ok": True,
    "account": acct_dict,
    "invite": invite,
  }
  return json_response(res, headers=_NO_STORE_HEADERS)


async def handle_admin_account_rotate_xtream(
  host: AdminAccountsHost, request: web.Request, session: SessionInfo
) -> web.StreamResponse:
  """Rotate an account's 8-char Bellhop Xtream API credentials."""
  if host._stream_creds_regenerator is None:
    return json_response(
      {"error": "Credential regeneration is not enabled in this mode."},
      status=HTTPStatus.NOT_IMPLEMENTED,
    )
  target_id = request.match_info.get("account_id", "").strip()
  try:
    updated = await asyncio.to_thread(host._stream_creds_regenerator, target_id)
  except KeyError:
    return _not_found(target_id)
  _audit_admin(
    host,
    request,
    event="admin_xtream_rotated",
    target=f"{session.account_id}:{updated.account_id}",
  )
  acct_dict = await _build_single_account_dict(
    host, updated, acting_account_id=session.account_id
  )
  res: AdminAccountMutationResponseDict = {"ok": True, "account": acct_dict}
  return json_response(res)


async def handle_admin_account_send_reset(
  host: AdminAccountsHost, request: web.Request, session: SessionInfo
) -> web.StreamResponse:
  """Send a password-reset email for an already-accepted account."""
  if host._password_resetter is None:
    return json_response(
      {"error": "Password reset is not enabled in this mode."},
      status=HTTPStatus.NOT_IMPLEMENTED,
    )
  if (
    limited := _check_admin_rate_limit(
      host, request, session, action="send_reset"
    )
  ) is not None:
    return limited
  target_id = request.match_info.get("account_id", "").strip()
  acct = host.auth.account_by_id(target_id)
  if acct is None:
    return _not_found(target_id)
  activity = await asyncio.to_thread(host._activity_store.get, acct.account_id)
  if activity.invite_pending:
    return json_response(
      {
        "error": (
          "Account invite is still pending. Use Resend Invite instead of "
          "Send Password Reset."
        )
      },
      status=HTTPStatus.CONFLICT,
    )
  sender = host._active_email_sender()
  if sender is None:
    not_cfg: AdminAccountResetEmailResponseDict = {
      "ok": False,
      "account_id": acct.account_id,
      "email": acct.email,
      "email_status": "not_configured",
      "message": "SMTP email is not configured on this server.",
    }
    return json_response(not_cfg, status=HTTPStatus.OK)

  now_ts = int(host._clock())
  reset_tok, _info = host.auth.create_password_reset_token(
    acct, ttl_sec=host._password_reset_ttl_sec, now_ts=now_ts
  )
  reset_url = build_action_link(host, request, "/reset-password", reset_tok)
  email_status, email_error = await send_password_reset_email_result(
    sender=sender,
    to_address=acct.email,
    reset_url=reset_url,
    ttl_sec=host._password_reset_ttl_sec,
  )
  _audit_admin(
    host,
    request,
    outcome="ok" if email_status == "sent" else "fail",
    event="admin_password_reset_sent",
    target=f"{session.account_id}:{acct.account_id}",
  )
  msg = (
    f"Password reset email sent to {acct.email}."
    if email_status == "sent"
    else f"Password reset email failed: {email_error or 'unknown error'}"
  )
  res: AdminAccountResetEmailResponseDict = {
    "ok": email_status == "sent",
    "account_id": acct.account_id,
    "email": acct.email,
    "email_status": email_status,
    "message": msg,
  }
  return json_response(res)


def register_admin_account_routes(
  app: web.Application,
  host: AdminAccountsHost,
  *,
  protect: Callable[[Handler], Handler],
) -> None:
  """Register protected `/api/admin/accounts*` routes on `app`."""
  r = app.router
  r.add_get(
    "/api/admin/accounts",
    protect(_admin_route(host, handle_admin_accounts_list)),
  )
  # Register static action path BEFORE `{account_id}` routes.
  r.add_post(
    "/api/admin/accounts/validate-upstream",
    protect(
      _admin_route(host, handle_admin_validate_upstream, require_json=True)
    ),
  )
  r.add_post(
    "/api/admin/accounts",
    protect(_admin_route(host, handle_admin_account_create, require_json=True)),
  )
  r.add_patch(
    r"/api/admin/accounts/{account_id}",
    protect(_admin_route(host, handle_admin_account_update, require_json=True)),
  )
  r.add_delete(
    r"/api/admin/accounts/{account_id}",
    protect(_admin_route(host, handle_admin_account_delete, require_json=True)),
  )
  r.add_post(
    r"/api/admin/accounts/{account_id}/reveal",
    protect(_admin_route(host, handle_admin_account_reveal, require_json=True)),
  )
  r.add_post(
    r"/api/admin/accounts/{account_id}/resend-invite",
    protect(
      _admin_route(host, handle_admin_account_resend_invite, require_json=True)
    ),
  )
  r.add_post(
    r"/api/admin/accounts/{account_id}/rotate-xtream",
    protect(
      _admin_route(host, handle_admin_account_rotate_xtream, require_json=True)
    ),
  )
  r.add_post(
    r"/api/admin/accounts/{account_id}/send-reset",
    protect(
      _admin_route(host, handle_admin_account_send_reset, require_json=True)
    ),
  )

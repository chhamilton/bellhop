"""aiohttp web app and single-tuner relay for the Bellhop Web Guide."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import mimetypes
import time
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from http import HTTPStatus
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web

from bellhop.common.account_activity import AccountActivityStore
from bellhop.common.accounts import UserAccount, is_pipeline_account
from bellhop.common.api_contracts import (
  AdminChannelRescanResponseDict,
  AdminStatusResponseDict,
  AdminUpstreamHealthDict,
  ChannelEpgResponseDict,
  EpgStatusDict,
  HealthApiResponseDict,
  LineupApiResponseDict,
  MissingChannelDict,
  TunerActiveInfoDict,
  UpstreamSubscriptionDict,
)
from bellhop.common.dial import default_channel_number, resolve_channel_id
from bellhop.common.http_utils import (
  DEFAULT_TRUSTED_PROXY_IPS,
  ClientSessionFactory,
  IpNetwork,
  LoginRateLimiter,
  bytes_response,
  create_web_app,
  default_session_factory,
  is_trusted_proxy_peer,
  json_response,
  normalize_public_base_urls,
  parse_trusted_proxy_networks,
  redirect_response,
  resolve_request_client_ip,
)
from bellhop.common.http_utils import (
  detect_device_ip as detect_device_ip,
)
from bellhop.common.logging_utils import (
  LogStreamName,
  StreamDestination,
  emit_audit_event,
)
from bellhop.common.mailer import EmailSenderProtocol
from bellhop.common.tuner_usage import TunerUsageTracker
from bellhop.epg.constants import EPG_RECENT_FLOOR_SEC
from bellhop.epg.refresh import EpgRefreshService, EpgRefreshStatus
from bellhop.logos import add_logo_routes
from bellhop.web.admin import register_admin_routes
from bellhop.web.admin_accounts import (
  AdminAccountCreator,
  AdminAccountDeleter,
  AdminAccountUpdater,
  AdminUpstreamValidator,
  register_admin_account_routes,
)
from bellhop.web.auth import (
  INVITE_TOKEN_TTL_SEC,
  PASSWORD_RESET_TTL_SEC,
  SESSION_COOKIE_NAME,
  SessionInfo,
  WebAuthManager,
)
from bellhop.web.auth_routes import (
  RESET_ACCOUNT_COOLDOWN_SEC as RESET_ACCOUNT_COOLDOWN_SEC,
)
from bellhop.web.auth_routes import (
  RESET_ACCOUNT_WINDOW_MAX as RESET_ACCOUNT_WINDOW_MAX,
)
from bellhop.web.auth_routes import (
  RESET_ACCOUNT_WINDOW_SEC as RESET_ACCOUNT_WINDOW_SEC,
)
from bellhop.web.auth_routes import (
  RESET_REQUEST_IP_MAX as RESET_REQUEST_IP_MAX,
)
from bellhop.web.auth_routes import (
  RESET_REQUEST_IP_WINDOW_SEC as RESET_REQUEST_IP_WINDOW_SEC,
)
from bellhop.web.auth_routes import (
  register_auth_and_account_routes,
  resolve_reset_base_url,
)
from bellhop.web.http_helpers import (
  EPG_MANUAL_REFRESH_COOLDOWN_SEC as EPG_MANUAL_REFRESH_COOLDOWN_SEC,
)
from bellhop.web.http_helpers import (
  MANUAL_REFRESH_COOLDOWN_SEC as MANUAL_REFRESH_COOLDOWN_SEC,
)
from bellhop.web.http_helpers import (
  REQ_ACCOUNT_KEY,
  REQ_COOKIE_ROTATED_KEY,
  REQ_SESSION_KEY,
  Handler,
  format_active_web_channel,
  is_cross_site_mutation,
  reject_simple_content_type,
  require_request_context,
)
from bellhop.web.relay import (
  HLS_TUNER_CLAIM_TTL_SEC as HLS_TUNER_CLAIM_TTL_SEC,
)
from bellhop.web.relay import (
  PLAYBACK_FAILOVER_MAX_CANDIDATES as PLAYBACK_FAILOVER_MAX_CANDIDATES,
)
from bellhop.web.relay import (
  PLAYBACK_FAILOVER_TIME_BUDGET_SEC as PLAYBACK_FAILOVER_TIME_BUDGET_SEC,
)
from bellhop.web.relay import (
  PLAYBACK_OFFLINE_WAIT_TIMEOUT_SEC as PLAYBACK_OFFLINE_WAIT_TIMEOUT_SEC,
)
from bellhop.web.relay import (
  is_cached_account_inactive,
  register_hls_asset,
  register_relay_routes,
  release_web_claim,
  renew_web_claim,
  sync_failover_cursor_snapshot,
)
from bellhop.web.store import (
  LineupGuideStore,
  ProgramItem,
  PublicChannelDict,
  WebChannel,
)
from bellhop.web.tuner import (
  ActiveTunerSession as ActiveTunerSession,
)
from bellhop.web.tuner import (
  HlsRelayState,
)
from bellhop.web.tuner import (
  TunerSessionManager as TunerSessionManager,
)
from bellhop.web.tuner import (
  rewrite_hls_manifest as rewrite_hls_manifest,
)

__all__ = [
  "ActiveTunerSession",
  "TunerActiveInfoDict",
  "TunerSessionManager",
  "WebGuideApp",
  "detect_device_ip",
  "rewrite_hls_manifest",
]

logger = logging.getLogger("bellhop.web")

UPSTREAM_USER_AGENT = "VLC/3.0.20 LibVLC/3.0.20"
STATIC_DIR = Path(__file__).resolve().parent / "static"
DEFAULT_WRITE_TIMEOUT_SEC = 10.0


class WebGuideApp:
  """aiohttp application serving the Web Guide UI, EPG APIs, and stream relay.

  Routes are registered on an `aiohttp.web.Application` via `add_routes()`
  (or `build_app()` for a standalone app). Public routes (login page, auth
  API, brand/favicon/prefs assets) bypass authentication; every other route
  is wrapped by `_protected()`, which enforces the mandatory
  `bellhop_session` cookie and slides the session expiry.
  """

  def __init__(
    self,
    store: LineupGuideStore,
    *,
    auth: WebAuthManager,
    settle_sec: float = 0.18,
    session_factory: ClientSessionFactory | None = None,
    static_dir: Path = STATIC_DIR,
    epg_refresher: EpgRefreshService | None = None,
    login_limiter: LoginRateLimiter | None = None,
    trust_proxy_headers: bool = False,
    trusted_proxy_ips: Sequence[str] = DEFAULT_TRUSTED_PROXY_IPS,
    upstream_server_url: str = "",
    upstream_stream_format: str = "ts",
    upstream_config_provider: Callable[[], tuple[str, str]] | None = None,
    xtream_api_enabled: bool = True,
    player_base_url_provider: Callable[[Mapping[str, str]], str] | None = None,
    password_changer: Callable[[str, str, str], UserAccount] | None = None,
    password_resetter: Callable[[str, str], UserAccount] | None = None,
    stream_creds_regenerator: Callable[[str], UserAccount] | None = None,
    account_lineup_setter: Callable[[str, str | None], UserAccount]
    | None = None,
    account_logo_theme_setter: Callable[[str, str | None], UserAccount]
    | None = None,
    account_prefix_setter: Callable[[str, bool | None], UserAccount]
    | None = None,
    upstream_account_provider: (
      Callable[[UserAccount, bool], Awaitable[UpstreamSubscriptionDict | None]]
      | None
    ) = None,
    tuner_usage: TunerUsageTracker | None = None,
    logos_dir: Path | None = None,
    email_sender: EmailSenderProtocol | None = None,
    email_sender_provider: Callable[[], EmailSenderProtocol | None]
    | None = None,
    public_base_urls: Sequence[str] = (),
    public_base_urls_provider: Callable[[], Sequence[str]] | None = None,
    server_protocol: str = "http",
    password_reset_ttl_sec: int = PASSWORD_RESET_TTL_SEC,
    invite_ttl_sec: int = INVITE_TOKEN_TTL_SEC,
    account_activity: AccountActivityStore | None = None,
    admin_account_creator: AdminAccountCreator | None = None,
    admin_account_updater: AdminAccountUpdater | None = None,
    admin_account_deleter: AdminAccountDeleter | None = None,
    admin_invite_lock_rotator: Callable[[str], UserAccount] | None = None,
    admin_upstream_validator: AdminUpstreamValidator | None = None,
    reset_request_limiter: LoginRateLimiter | None = None,
    log_sources_provider: (
      Callable[[], Mapping[LogStreamName, StreamDestination]] | None
    ) = None,
    admin_status_provider: (
      Callable[[bool], Awaitable[AdminStatusResponseDict]] | None
    ) = None,
    admin_sync_trigger: Callable[[], Awaitable[tuple[bool, str]]] | None = None,
    admin_rescan_failed_trigger: (
      Callable[
        [Callable[[], Awaitable[None]] | None], Awaitable[tuple[bool, str]]
      ]
      | None
    ) = None,
    playback_failover_handler: (
      Callable[[str, tuple[int, ...], int | None], Awaitable[tuple[bool, bool]]]
      | None
    ) = None,
    admin_rescan_handler: (
      Callable[
        [str, Callable[[], Awaitable[None]] | None],
        Awaitable[AdminChannelRescanResponseDict],
      ]
      | None
    ) = None,
    admin_health_check_handler: (
      Callable[[], Awaitable[AdminUpstreamHealthDict]] | None
    ) = None,
    clock: Callable[[], float] = time.time,
    write_timeout_sec: float = DEFAULT_WRITE_TIMEOUT_SEC,
  ) -> None:
    if not auth.has_credentials:
      raise ValueError(
        "WebGuideApp requires at least one configured account in credentials.yaml; "
        "Web Guide login cannot be disabled."
      )
    self.store = store
    self.static_dir = static_dir
    self._clock = clock
    self._settle_sec = max(0.0, float(settle_sec))
    self.write_timeout_sec = max(0.01, float(write_timeout_sec))
    self._tuners: dict[str, TunerSessionManager] = {}
    self.epg_refresher = epg_refresher
    self.auth: WebAuthManager = auth
    self.login_limiter: LoginRateLimiter = login_limiter or LoginRateLimiter(
      clock=clock
    )
    self.reset_request_limiter: LoginRateLimiter = (
      reset_request_limiter
      or LoginRateLimiter(
        max_failures=RESET_REQUEST_IP_MAX,
        window_sec=RESET_REQUEST_IP_WINDOW_SEC,
        clock=clock,
      )
    )
    self.trust_proxy_headers = bool(trust_proxy_headers)
    self._trusted_proxy_networks: tuple[IpNetwork, ...] = (
      parse_trusted_proxy_networks(trusted_proxy_ips)
    )
    self._upstream_server_url = upstream_server_url
    self._upstream_stream_format = upstream_stream_format or "ts"
    self._upstream_config_provider = upstream_config_provider
    self._xtream_api_enabled = bool(xtream_api_enabled)
    self._player_base_url_provider = player_base_url_provider
    self._password_changer = password_changer
    self._password_resetter = password_resetter
    self._stream_creds_regenerator = stream_creds_regenerator
    self._account_lineup_setter = account_lineup_setter
    self._account_logo_theme_setter = account_logo_theme_setter
    self._account_prefix_setter = account_prefix_setter
    self._upstream_account_provider = upstream_account_provider
    self._tuner_usage = tuner_usage
    self._active_web_accounts: dict[str, UserAccount] = {}
    self._last_claim_renew_at: dict[str, float] = {}
    self._last_manual_refresh_at: dict[str, float] = {}
    self._last_epg_refresh_ts: float = -1e9
    self.logos_dir = logos_dir
    self._email_sender = email_sender
    self._email_sender_provider = email_sender_provider
    self._public_base_urls: tuple[str, ...] = normalize_public_base_urls(
      public_base_urls
    )
    self._public_base_urls_provider = public_base_urls_provider
    self._server_protocol = (
      "https" if str(server_protocol).strip().lower() == "https" else "http"
    )
    self._password_reset_ttl_sec = max(1, int(password_reset_ttl_sec))
    self._invite_ttl_sec = max(1, int(invite_ttl_sec))
    self._activity_store: AccountActivityStore = (
      account_activity or AccountActivityStore()
    )
    self._admin_account_creator = admin_account_creator
    self._admin_account_updater = admin_account_updater
    self._admin_account_deleter = admin_account_deleter
    self._admin_invite_lock_rotator = admin_invite_lock_rotator
    self._admin_upstream_validator = admin_upstream_validator
    self._log_sources_provider = log_sources_provider
    self._admin_status_provider = admin_status_provider
    self._admin_sync_trigger = admin_sync_trigger
    self._admin_rescan_failed_trigger = admin_rescan_failed_trigger
    self._playback_failover_handler = playback_failover_handler
    self._admin_rescan_handler = admin_rescan_handler
    self._admin_health_check_handler = admin_health_check_handler
    self._failover_cursor: dict[tuple[str, str, str], int] = {}
    self._failover_batch_failed_sids: dict[tuple[str, str, str], list[int]] = {}
    self._failover_cursor_loaded_at: dict[str, float] = {}
    self._failover_tasks: set[asyncio.Task[object]] = set()
    self._last_admin_refresh_at: dict[str, float] = {}
    self._last_admin_health_check_at: dict[str, float] = {}
    self._last_admin_accounts_refresh_at: dict[str, float] = {}
    self._account_reset_sends: dict[str, list[float]] = {}
    self._inflight_reset_jtis: set[str] = set()
    self._inflight_account_pw_ops: set[str] = set()
    self._admin_validate_sem = asyncio.Semaphore(4)
    self._admin_action_limiter = LoginRateLimiter(
      max_failures=20,
      window_sec=60.0,
      clock=clock,
    )
    self._bg_tasks: set[asyncio.Task[Any]] = set()
    self._session_factory: ClientSessionFactory = (
      session_factory or default_session_factory
    )
    self._client: aiohttp.ClientSession | None = None
    self._hls = HlsRelayState(clock=clock)

  def tuner_for(self, account_id: str) -> TunerSessionManager:
    """Return the dedicated single-tuner coordinator for `account_id`."""
    tuner = self._tuners.get(account_id)
    if tuner is None:
      tuner = TunerSessionManager(
        settle_sec=self._settle_sec, clock=self._clock
      )
      self._tuners[account_id] = tuner
    return tuner

  def active_tuner_for(self, account_id: str) -> TunerActiveInfoDict | None:
    """Return active tuner status for `account_id`, or `None` when idle."""
    tuner = self._tuners.get(account_id)
    return tuner.active_info if tuner is not None else None

  # ---------------------------------------------------------------------------
  # Lifecycle
  # ---------------------------------------------------------------------------
  async def startup(self) -> None:
    """Create upstream HTTP client and start EPG refresher cleanly."""
    if self._client is None:
      self._client = self._session_factory(
        timeout=aiohttp.ClientTimeout(
          total=None, connect=8.0, sock_connect=8.0, sock_read=15.0
        ),
        headers={"User-Agent": UPSTREAM_USER_AGENT, "Icy-MetaData": "0"},
      )
    if self.epg_refresher is not None:
      await self.epg_refresher.start()

  async def wait_background_tasks(self) -> None:
    """Await any pending async tasks (e.g., outbound password-reset email)."""
    while self._bg_tasks:
      pending = list(self._bg_tasks)
      await asyncio.gather(*pending, return_exceptions=True)

  def _spawn_background_task(
    self, coro: Coroutine[Any, Any, Any]
  ) -> asyncio.Task[Any]:
    task = asyncio.create_task(coro)
    self._bg_tasks.add(task)
    task.add_done_callback(self._bg_tasks.discard)
    return task

  def _spawn_failover_task(
    self, awaitable: Awaitable[object]
  ) -> asyncio.Task[object]:
    async def _run() -> object:
      try:
        return await awaitable
      except Exception as exc:
        logger.warning("Background playback failover task failed: %s", exc)
        return None

    task = asyncio.create_task(_run())
    self._failover_tasks.add(task)
    task.add_done_callback(self._failover_tasks.discard)
    return task

  async def shutdown(self) -> None:
    """Stop EPG refresher, drain tasks, release tuners, and close client."""
    if self._failover_tasks:
      pending_fo = list(self._failover_tasks)
      for task in pending_fo:
        task.cancel()
      await asyncio.gather(*pending_fo, return_exceptions=True)
    await self.wait_background_tasks()
    if self.epg_refresher is not None:
      await self.epg_refresher.stop()
    for tuner in list(self._tuners.values()):
      await tuner.release_all()
    if self._tuner_usage is not None:
      for acct in list(self._active_web_accounts.values()):
        release_web_claim(self, acct)
      self._active_web_accounts.clear()
      self._last_claim_renew_at.clear()
    if self._client is not None:
      await self._client.close()
      self._client = None

  @property
  def client(self) -> aiohttp.ClientSession:
    assert self._client is not None, (
      "WebGuideApp.startup() must be called before serving."
    )
    return self._client

  def resolve_client_ip(self, request: web.Request) -> str:
    """Resolve the client IP respecting trusted reverse-proxy settings."""
    return resolve_request_client_ip(
      request,
      trust_proxy_headers=self.trust_proxy_headers,
      trusted_networks=self._trusted_proxy_networks,
    )

  def build_app(self) -> web.Application:
    """Return a standalone `aiohttp` application serving only the Web Guide."""
    app = create_web_app(client_ip_resolver=self.resolve_client_ip)
    self.add_routes(app)
    return app

  def add_routes(self, app: web.Application) -> None:
    """Register all Web Guide routes on `app`."""
    r = app.router
    protect = self._protected

    # Public brand, favicon, stylesheet & client-prefs/login assets (needed by
    # `/login`).
    for path, asset in (
      ("/favicon.ico", "favicon.ico"),
      ("/static/favicon.ico", "favicon.ico"),
      ("/favicon.svg", "bellhop-logo.svg"),
      ("/static/bellhop-logo.svg", "bellhop-logo.svg"),
      ("/static/styles.css", "styles.css"),
      ("/static/prefs.js", "prefs.js"),
      ("/static/login.js", "login.js"),
    ):
      r.add_get(path, self._public_asset_handler(asset))

    if self.logos_dir is not None:
      add_logo_routes(app, self.logos_dir)

    register_auth_and_account_routes(app, self, protect=protect)

    # Authenticated UI, guide/EPG APIs, admin routes & stream relay.
    r.add_get("/", protect(self._handle_index))
    r.add_get("/index.html", protect(self._handle_index))
    r.add_get("/admin", protect(self._handle_admin_page))
    r.add_get("/admin/", protect(self._handle_admin_page))
    r.add_get("/static/{path:.+}", protect(self._handle_static))
    register_admin_routes(app, self, protect=protect)
    register_admin_account_routes(app, self, protect=protect)
    r.add_get("/api/health", protect(self._handle_health))
    r.add_post("/api/epg/refresh", protect(self._handle_epg_refresh))
    r.add_get("/api/lineup", protect(self._handle_lineup))
    r.add_get(
      r"/api/epg/{channel_ref:[A-Za-z0-9._-]+}",
      protect(self._handle_channel_epg),
    )
    register_relay_routes(app, self, protect=protect)
    # Unknown `/api/*` paths: authenticate first, then JSON 404.
    r.add_route("*", "/api/{tail:.*}", protect(self._handle_api_not_found))

  # ---------------------------------------------------------------------------
  # Authentication, CSRF, and shared host helpers
  # ---------------------------------------------------------------------------
  @staticmethod
  def _is_cross_site_mutation(
    request: web.Request,
    *,
    allowed_origins: Sequence[str] = (),
    req_scheme: str | None = None,
  ) -> bool:
    return is_cross_site_mutation(
      request, allowed_origins=allowed_origins, req_scheme=req_scheme
    )

  @staticmethod
  def format_active_web_channel(
    active_web: TunerActiveInfoDict | None,
  ) -> tuple[str | None, str | None]:
    """Return display `(channel_label, mode)` for an active Web relay."""
    return format_active_web_channel(active_web)

  def _resolve_reset_base_url(self, request: web.Request) -> str:
    return resolve_reset_base_url(self, request)

  def _renew_web_claim(
    self,
    account: UserAccount,
    *,
    session_token: str = "",
    ttl_sec: float | None = None,
    min_interval_sec: float = 0.0,
  ) -> None:
    renew_web_claim(
      self,
      account,
      session_token=session_token,
      ttl_sec=ttl_sec,
      min_interval_sec=min_interval_sec,
    )

  def _release_web_claim(
    self,
    account: UserAccount,
    *,
    session_token: str = "",
    schedule_teardown: bool = True,
  ) -> None:
    release_web_claim(
      self,
      account,
      session_token=session_token,
      schedule_teardown=schedule_teardown,
    )

  def _sync_failover_cursor_snapshot(self, lkey: str, loaded_at: float) -> None:
    sync_failover_cursor_snapshot(self, lkey, loaded_at)

  def _is_cached_account_inactive(
    self, server_url: str, account: UserAccount | None
  ) -> bool:
    return is_cached_account_inactive(self, server_url, account)

  def _register_hls_asset(
    self,
    ch: WebChannel,
    account: UserAccount,
    resolved_url: str,
  ) -> str:
    return register_hls_asset(self, ch, account, resolved_url)

  def _reject_cross_site(self, request: web.Request) -> bool:
    return is_cross_site_mutation(
      request,
      allowed_origins=self._configured_public_base_urls(),
      req_scheme="https" if self._is_https_request(request) else "http",
    )

  def _is_https_request(self, request: web.Request) -> bool:
    """Return True when `request` used TLS or a trusted HTTPS proxy."""
    if request.secure:
      return True
    if not is_trusted_proxy_peer(
      request.remote,
      trust_proxy_headers=self.trust_proxy_headers,
      trusted_networks=self._trusted_proxy_networks,
    ):
      return False
    xf_proto = (
      (request.headers.get("X-Forwarded-Proto") or "")
      .split(",", 1)[0]
      .strip()
      .lower()
    )
    return xf_proto == "https"

  def session_for(
    self, request: web.Request, *, now_ts: int | None = None
  ) -> SessionInfo | None:
    """Extract and validate the signed `SessionInfo` on `request`."""
    return self._session_for(request, now_ts=now_ts)

  def _session_for(
    self, request: web.Request, *, now_ts: int | None = None
  ) -> SessionInfo | None:
    effective_now = int(self._clock()) if now_ts is None else now_ts
    return self.auth.extract_session_from_headers(
      {"cookie": request.headers.get("Cookie", "")},
      now_ts=effective_now,
    )

  def _protected(self, handler: Handler) -> Handler:
    """Wrap `handler` with Web Guide session auth and sliding renewal."""

    async def _wrapped(request: web.Request) -> web.StreamResponse:
      now_ts = int(self._clock())
      session = self._session_for(request, now_ts=now_ts)
      account = (
        self.auth.account_by_id(session.account_id)
        if session is not None
        else None
      )
      if session is None or account is None:
        is_https = self._is_https_request(request)
        clear_hdr = (
          {"Set-Cookie": self.auth.build_clear_cookie_header(secure=is_https)}
          if f"{SESSION_COOKIE_NAME}=" in request.headers.get("Cookie", "")
          else None
        )
        if request.path in ("/", "/index.html", "/admin", "/admin/"):
          return redirect_response(
            self.auth.login_redirect_location(request.raw_path),
            headers=clear_hdr,
          )
        return json_response(
          {"error": "Authentication required", "login_url": "/login"},
          status=HTTPStatus.UNAUTHORIZED,
          headers=clear_hdr,
        )

      if request.method in ("POST", "PUT", "DELETE", "PATCH") and (
        self._reject_cross_site(request)
      ):
        return json_response(
          {"error": "Cross-site state mutations are forbidden"},
          status=HTTPStatus.FORBIDDEN,
        )

      request[REQ_SESSION_KEY] = session
      request[REQ_ACCOUNT_KEY] = account
      response = await handler(request)
      if (
        not request.get(REQ_COOKIE_ROTATED_KEY, False)
        and session.needs_renewal(now_ts=now_ts)
        and not response.prepared
      ):
        latest_acct = self.auth.account_by_id(session.account_id) or account
        self.auth.revoke_session_from_headers(
          request.headers, now_ts=now_ts, grace_sec=30
        )
        new_tok, _ = self.auth.create_session_token(latest_acct, now_ts=now_ts)
        response.headers.add(
          "Set-Cookie",
          self.auth.build_set_cookie_header(
            new_tok, secure=self._is_https_request(request)
          ),
        )
      return response

    return _wrapped

  def _active_email_sender(self) -> EmailSenderProtocol | None:
    if self._email_sender_provider is not None:
      return self._email_sender_provider()
    return self._email_sender

  @property
  def password_reset_enabled(self) -> bool:
    """Return `True` when both password persistence and email sender exist."""
    return (
      self._password_resetter is not None
      and self._active_email_sender() is not None
    )

  def _configured_public_base_urls(self) -> tuple[str, ...]:
    raw = (
      self._public_base_urls_provider()
      if self._public_base_urls_provider is not None
      else self._public_base_urls
    )
    return normalize_public_base_urls(raw)

  def _issue_session_cookie(
    self,
    request: web.Request,
    account: UserAccount,
    *,
    now_ts: int | None = None,
    revoke_existing: bool = False,
  ) -> tuple[SessionInfo, dict[str, str]]:
    if revoke_existing:
      self.auth.revoke_session_from_headers(request.headers, now_ts=now_ts)
    if now_ts is not None:
      token, session = self.auth.create_session_token(account, now_ts=now_ts)
    else:
      token, session = self.auth.create_session_token(account)
    set_cookie = {
      "Set-Cookie": self.auth.build_set_cookie_header(
        token, secure=self._is_https_request(request)
      )
    }
    return session, set_cookie

  def _requested_lineup_key(self, request: web.Request) -> str:
    requested = request.query.get("lineup", "").strip()
    return self.store.resolve_lineup_key(requested or None)

  def _is_admin_account(self, account: UserAccount) -> bool:
    return is_pipeline_account(account, self.auth.accounts())

  def _consume_refresh_cooldown(
    self,
    request: web.Request,
    *,
    cache: dict[str, float],
    key: str,
  ) -> bool:
    """Return `True` when `?refresh=1` is honored and update cooldown cache."""
    raw_refresh = request.query.get("refresh", "").strip().lower()
    if raw_refresh not in {"1", "true", "yes"}:
      return False
    now = self._clock()
    last_manual = cache.get(key)
    if (
      last_manual is not None
      and (now - last_manual) < MANUAL_REFRESH_COOLDOWN_SEC
    ):
      return False
    cache[key] = now
    return True

  async def _resolve_web_channel(
    self, raw_ref: str, lineup_key: str
  ) -> WebChannel | None:
    return await self.store.async_resolve_channel(
      raw_ref, lineup_key=lineup_key
    )

  # ---------------------------------------------------------------------------
  # Core UI, static, health, and guide/EPG handlers
  # ---------------------------------------------------------------------------
  def _public_asset_handler(self, asset_name: str) -> Handler:
    async def _handler(_request: web.Request) -> web.StreamResponse:
      return self._static_file_response(self.static_dir / asset_name)

    return _handler

  async def _handle_index(self, _request: web.Request) -> web.StreamResponse:
    return self._static_file_response(self.static_dir / "index.html")

  async def _handle_admin_page(
    self, request: web.Request
  ) -> web.StreamResponse:
    session, account = require_request_context(request)
    if not self._is_admin_account(account):
      emit_audit_event(
        outcome="fail",
        event="admin_forbidden",
        surface="web_admin",
        ip=self.resolve_client_ip(request),
        account_id=session.account_id,
      )
      return redirect_response("/")
    return self._static_file_response(
      self.static_dir / "admin.html", cache_control="no-store"
    )

  async def _handle_static(self, request: web.Request) -> web.StreamResponse:
    root = self.static_dir.resolve()
    target = (root / request.match_info["path"]).resolve()
    if not target.is_relative_to(root):
      return json_response({"error": "Forbidden"}, status=HTTPStatus.FORBIDDEN)
    if target.name.lower() == "admin.html":
      session, account = require_request_context(request)
      if not self._is_admin_account(account):
        emit_audit_event(
          outcome="fail",
          event="admin_forbidden",
          surface="web_admin",
          ip=self.resolve_client_ip(request),
          account_id=session.account_id,
        )
        return json_response(
          {"error": "Administrator privileges required."},
          status=HTTPStatus.FORBIDDEN,
        )
      return self._static_file_response(target, cache_control="no-store")
    return self._static_file_response(target)

  async def _handle_api_not_found(
    self, request: web.Request
  ) -> web.StreamResponse:
    return json_response(
      {"error": f"Not found: {request.path}"}, status=HTTPStatus.NOT_FOUND
    )

  def epg_status(self, *, now_ts: int | None = None) -> EpgStatusDict:
    """Return current runtime EPG refresh and coverage status."""
    if self.epg_refresher is not None:
      return self.epg_refresher.status_dict(now_ts=now_ts)
    return EpgRefreshStatus.disabled().to_dict()

  async def _handle_health(self, request: web.Request) -> web.StreamResponse:
    session, _account = require_request_context(request)
    lkey = self._requested_lineup_key(request)
    now_ts = int(self._clock())
    if self.epg_refresher is not None:
      await asyncio.to_thread(
        self.epg_refresher.sync_external_if_needed, now_ts
      )
    snap = await self.store.async_get_snapshot(lineup_key=lkey)
    if self.epg_refresher is not None:
      self.epg_refresher.trigger_background_if_needed(reason_prefix="health")
    epg_status = self.epg_status(now_ts=now_ts)
    payload: HealthApiResponseDict = {
      "status": "ok",
      "active_lineup": lkey,
      "lineup_id": snap.lineup_id,
      "provider": snap.provider,
      "market": snap.market,
      "lineup_updated_at": snap.loaded_at,
      "channel_count": len(snap.channels),
      "category_count": len(snap.categories),
      "epg_program_count": epg_status["program_count"],
      "epg_active_program_count": epg_status["active_program_count"],
      "epg_status": epg_status,
      "active_tuner": self.active_tuner_for(session.account_id),
      "auth_required": True,
    }
    return json_response(payload)

  async def _handle_epg_refresh(
    self, request: web.Request
  ) -> web.StreamResponse:
    if (rejected := reject_simple_content_type(request)) is not None:
      return rejected
    if self.epg_refresher is None:
      await self.store.async_get_snapshot(force_reload=True)
      return json_response(
        {"refreshed": False, "epg_status": self.epg_status()}
      )
    now = self._clock()
    elapsed = now - self._last_epg_refresh_ts
    if elapsed < EPG_MANUAL_REFRESH_COOLDOWN_SEC:
      retry_after = max(1, math.ceil(EPG_MANUAL_REFRESH_COOLDOWN_SEC - elapsed))
      return json_response(
        {
          "refreshed": False,
          "error": "EPG refresh cooldown active.",
          "epg_status": self.epg_status(),
        },
        status=HTTPStatus.TOO_MANY_REQUESTS,
        headers={"Retry-After": str(retry_after)},
      )
    self._last_epg_refresh_ts = now
    status = await self.epg_refresher.refresh_now(force=True, reason="manual")
    http_status = (
      HTTPStatus.OK
      if status.get("state") != "error"
      else HTTPStatus.BAD_GATEWAY
    )
    return json_response(
      {"refreshed": status.get("state") == "ok", "epg_status": status},
      status=http_status,
    )

  async def _handle_lineup(self, request: web.Request) -> web.StreamResponse:
    lkey = self._requested_lineup_key(request)
    snap = await self.store.async_get_snapshot(lineup_key=lkey)
    options = await self.store.async_list_lineup_options()
    if self.epg_refresher is not None:
      self.epg_refresher.trigger_background_if_needed(reason_prefix="lineup")
    now_ts = int(self._clock())
    query = request.query

    cat_filter = query.get("category", "").strip()
    lang_filter = query.get("lang", "").strip().lower()
    epg_filter = (
      (query.get("has_epg") or query.get("epg") or "").strip().lower()
    )
    require_epg = epg_filter in {"1", "true", "yes", "only"}
    search_q = query.get("q", "").strip().lower()
    refresher = self.epg_refresher

    def _build_lineup_bytes() -> bytes:
      by_cid: dict[str, list[ProgramItem]] = {}
      if refresher is not None:
        refresher.sync_external_if_needed(now_ts)
        wanted_cids = list(
          dict.fromkeys(
            cand
            for ch in snap.channels
            for cand in (
              ch.channel_id,
              resolve_channel_id(epg_channel_id=ch.epg_channel_id)
              if ch.epg_channel_id
              else "",
              f"ch-{ch.chno}",
            )
            if cand
          )
        )
        by_cid = refresher.db.query_channels_window(
          wanted_cids,
          min_stop_ts=now_ts - EPG_RECENT_FLOOR_SEC,
          max_start_ts=now_ts + 172800,
          per_channel_limit=48,
        )

      channels_out: list[PublicChannelDict] = []
      category_channel_count = 0
      for ch in snap.channels:
        if cat_filter == "distinct":
          if ch.is_duplicate:
            continue
        elif (
          cat_filter
          and cat_filter != "all"
          and (
            ch.is_duplicate
            or (
              ch.category_id != cat_filter
              and ch.category_name.lower() != cat_filter.lower()
            )
          )
        ):
          continue
        category_channel_count += 1
        if (
          lang_filter
          and lang_filter != "all"
          and ch.language.lower() != lang_filter
        ):
          continue

        progs = (
          by_cid.get(ch.channel_id)
          or (
            by_cid.get(resolve_channel_id(epg_channel_id=ch.epg_channel_id))
            if ch.epg_channel_id
            else None
          )
          or by_cid.get(f"ch-{ch.chno}", [])
        )
        pub = ch.to_public_dict(progs, now_ts=now_ts, upcoming_limit=48)
        if require_epg and not (
          pub["now_playing"] or pub["up_next"] or pub["schedule"]
        ):
          continue

        if search_q:
          now_playing = pub["now_playing"]
          now_title = (
            (now_playing.get("title") or "").lower() if now_playing else ""
          )
          ch_label = default_channel_number(ch.chno, ch.channel_number).lower()
          haystack = (
            f"{ch_label} {ch.chno} {ch.sd_chno or ''} {ch.name.lower()} "
            f"{(ch.callsign or '').lower()} {ch.category_name.lower()} {now_title}"
          )
          if search_q not in haystack:
            continue

        channels_out.append(pub)

      missing_out: list[MissingChannelDict] = []
      for mch in snap.missing_channels:
        if search_q:
          ch_label = default_channel_number(
            mch.chno, mch.channel_number
          ).lower()
          hay = (
            f"{ch_label} {mch.chno} {mch.name.lower()} "
            f"{(mch.callsign or '').lower()} "
            f"{mch.status.lower()} {mch.status.replace('_', ' ').lower()} "
            f"{mch.reason.lower()}"
          )
          if search_q not in hay:
            continue
        missing_out.append(mch.to_dict())

      epg_st = (
        refresher.status_dict(now_ts=now_ts)
        if refresher is not None
        else EpgRefreshStatus.disabled().to_dict()
      )
      lineup_payload: LineupApiResponseDict = {
        "server_timestamp": now_ts,
        "active_lineup": lkey,
        "available_lineups": options,
        "lineup": {
          "lineup_id": snap.lineup_id,
          "provider": snap.provider,
          "market": snap.market,
          "postal_prefix": snap.postal_prefix,
          "timezone": snap.timezone,
          "lineup_updated_at": snap.loaded_at,
          "total_channels": len(snap.channels),
          "category_channels": category_channel_count,
          "filtered_channels": len(channels_out),
        },
        "epg_status": epg_st,
        "categories": [c.to_dict() for c in snap.categories],
        "channels": channels_out,
        "missing_channels": missing_out,
      }
      return json.dumps(lineup_payload, ensure_ascii=False).encode("utf-8")

    payload_bytes = await asyncio.to_thread(_build_lineup_bytes)
    return bytes_response(payload_bytes, "application/json; charset=utf-8")

  async def _handle_channel_epg(
    self, request: web.Request
  ) -> web.StreamResponse:
    req_ref = request.match_info["channel_ref"]
    lkey = self._requested_lineup_key(request)
    if self.epg_refresher is not None:
      self.epg_refresher.trigger_background_if_needed(
        reason_prefix="channel_epg"
      )
    ch = await self._resolve_web_channel(req_ref, lkey)
    if ch is None:
      return json_response(
        {"error": f"Unknown channel {req_ref}"}, status=HTTPStatus.NOT_FOUND
      )

    now_ts = int(self._clock())
    progs: list[ProgramItem] = []
    if self.epg_refresher is not None:
      progs = await asyncio.to_thread(
        self.epg_refresher.db.query_channel_schedule,
        ch.channel_id,
        ch.epg_channel_id,
        chno=ch.chno,
        min_stop_ts=now_ts - 1800,
        limit=120,
      )
    upcoming = [
      p.to_dict(now_ts=now_ts)
      for p in progs
      if p.stop_timestamp == 0 or p.stop_timestamp > now_ts - 1800
    ]
    epg_payload: ChannelEpgResponseDict = {
      "channel_id": ch.channel_id,
      "chno": ch.chno,
      "channel_number": default_channel_number(ch.chno, ch.channel_number),
      "name": ch.name,
      "epg_channel_id": ch.epg_channel_id,
      "programs": upcoming,
    }
    return json_response(epg_payload)

  # ---------------------------------------------------------------------------
  # Static files
  # ---------------------------------------------------------------------------
  @staticmethod
  def _static_file_response(
    file_path: Path, *, cache_control: str | None = None
  ) -> web.StreamResponse:
    if not file_path.is_file():
      return json_response(
        {"error": "Static file not found"}, status=HTTPStatus.NOT_FOUND
      )
    mime, _ = mimetypes.guess_type(str(file_path))
    content_type = mime or "application/octet-stream"
    if content_type.startswith("text/") or content_type in (
      "application/javascript",
      "application/json",
    ):
      content_type = f"{content_type}; charset=utf-8"
    if cache_control is not None:
      cache_hdr = cache_control
    elif "vendor" in file_path.parts or file_path.suffix in (".svg", ".ico"):
      cache_hdr = "public, max-age=3600"
    else:
      cache_hdr = "no-cache"
    return web.FileResponse(
      file_path,
      headers={"Content-Type": content_type, "Cache-Control": cache_hdr},
    )

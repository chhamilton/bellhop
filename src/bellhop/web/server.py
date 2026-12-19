"""aiohttp web app and single-tuner relay for the Bellhop Web Guide."""

from __future__ import annotations

import asyncio
import html as _html
import json
import logging
import math
import mimetypes
import time
from collections.abc import (
  Awaitable,
  Callable,
  Collection,
  Coroutine,
  Mapping,
  Sequence,
)
from dataclasses import dataclass, field
from http import HTTPStatus
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import parse_qs, quote, urlsplit

import aiohttp
from aiohttp import web

from bellhop import __version__
from bellhop.common.accounts import (
  UserAccount,
  build_upstream_stream_url,
  effective_logo_theme,
  effective_prefix_channel_numbers,
  is_pipeline_account,
  select_pipeline_accounts,
  validate_logo_theme,
  validate_new_web_password,
  validate_prefix_channel_numbers,
)
from bellhop.common.api_contracts import (
  AccountInfoResponseDict,
  AdminChannelRescanResponseDict,
  AdminLogResponseDict,
  AdminLogStreamInfoDict,
  AdminStatusResponseDict,
  AdminSyncTriggerResponseDict,
  AdminTunerAccountDict,
  AuthStatusResponseDict,
  ChannelEpgResponseDict,
  EpgStatusDict,
  ForgotPasswordResponseDict,
  HealthApiResponseDict,
  LineupApiResponseDict,
  MissingChannelDict,
  PasswordChangeResponseDict,
  PlayerUrlsDict,
  ResetPasswordResponseDict,
  TunerActiveInfoDict,
  UpstreamSubscriptionDict,
)
from bellhop.common.dial import (
  default_channel_number,
  resolve_channel_id,
  validate_safe_channel_id,
)
from bellhop.common.export_bundle import ExportMissingChannelRecord
from bellhop.common.http_utils import (
  DEFAULT_TRUSTED_PROXY_IPS,
  UPSTREAM_ERRORS,
  ClientSessionFactory,
  IpNetwork,
  LoginRateLimiter,
  UpstreamTargetBlockedError,
  bytes_response,
  create_web_app,
  default_session_factory,
  detect_device_ip,
  extract_explicit_private_origins,
  format_advertised_base_url,
  is_trusted_proxy_peer,
  json_response,
  match_public_base_url,
  normalize_public_base_urls,
  open_upstream_url,
  parse_origin_identity,
  parse_trusted_proxy_networks,
  redact_url_secrets,
  redirect_response,
  resolve_request_client_ip,
)
from bellhop.common.ipc import (
  empty_admin_global_coverage,
  empty_admin_last_run,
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
from bellhop.common.mailer import EmailSenderProtocol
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
from bellhop.epg.constants import EPG_RECENT_FLOOR_SEC
from bellhop.epg.refresh import (
  EpgRefreshService,
  EpgRefreshStatus,
)
from bellhop.logos import add_logo_routes
from bellhop.web.auth import (
  GENERIC_PASSWORD_RESET_MESSAGE,
  PASSWORD_RESET_TTL_SEC,
  SESSION_COOKIE_NAME,
  SessionInfo,
  WebAuthManager,
  render_login_page_html,
  render_reset_password_page_html,
  sanitize_next_url,
)
from bellhop.web.store import (
  LineupGuideStore,
  LineupSnapshot,
  ProgramItem,
  PublicChannelDict,
  WebChannel,
)
from bellhop.web.tuner import (
  HLS_SESSION_LEASE_SEC,
  HlsRelayState,
)
from bellhop.web.tuner import (
  ActiveTunerSession as ActiveTunerSession,
)
from bellhop.web.tuner import (
  TunerSessionManager as TunerSessionManager,
)
from bellhop.web.tuner import (
  rewrite_hls_manifest as rewrite_hls_manifest,
)
from bellhop.web.tuner import (
  to_hls_url as _to_hls_url,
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

_Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]

UPSTREAM_USER_AGENT = "VLC/3.0.20 LibVLC/3.0.20"
STATIC_DIR = Path(__file__).resolve().parent / "static"
DEFAULT_WRITE_TIMEOUT_SEC = 10.0
RESET_REQUEST_IP_MAX = 5
RESET_REQUEST_IP_WINDOW_SEC = 300.0
RESET_ACCOUNT_COOLDOWN_SEC = 60.0
RESET_ACCOUNT_WINDOW_MAX = 3
RESET_ACCOUNT_WINDOW_SEC = 900.0
_MAX_ACCOUNT_RESET_TRACKED = 1024
HLS_TUNER_CLAIM_TTL_SEC = max(
  DEFAULT_BELLHOP_CLAIM_TTL_SEC, HLS_SESSION_LEASE_SEC + 10.0
)
MANUAL_REFRESH_COOLDOWN_SEC = 5.0
EPG_MANUAL_REFRESH_COOLDOWN_SEC = 30.0
PLAYBACK_FAILOVER_MAX_CANDIDATES = 5
PLAYBACK_FAILOVER_TIME_BUDGET_SEC = 12.0
PLAYBACK_OFFLINE_WAIT_TIMEOUT_SEC = 5.0
_SettingT = TypeVar("_SettingT")


@dataclass(slots=True)
class _FailoverLoopState:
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


_REQ_SESSION_KEY: web.RequestKey[SessionInfo] = web.RequestKey(
  "bellhop_session", SessionInfo
)
_REQ_ACCOUNT_KEY: web.RequestKey[UserAccount] = web.RequestKey(
  "bellhop_account", UserAccount
)
_REQ_COOKIE_ROTATED_KEY: web.RequestKey[bool] = web.RequestKey(
  "bellhop_cookie_rotated", bool
)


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
    self._log_sources_provider = log_sources_provider
    self._admin_status_provider = admin_status_provider
    self._admin_sync_trigger = admin_sync_trigger
    self._admin_rescan_failed_trigger = admin_rescan_failed_trigger
    self._playback_failover_handler = playback_failover_handler
    self._admin_rescan_handler = admin_rescan_handler
    self._failover_cursor: dict[tuple[str, str, str], int] = {}
    self._failover_batch_failed_sids: dict[tuple[str, str, str], list[int]] = {}
    self._failover_cursor_loaded_at: dict[str, float] = {}
    self._failover_tasks: set[asyncio.Task[object]] = set()
    self._last_admin_refresh_at: dict[str, float] = {}
    self._account_reset_sends: dict[str, list[float]] = {}
    self._inflight_reset_jtis: set[str] = set()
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
        self._release_web_claim(acct)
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

    # Public authentication endpoints.
    r.add_get("/login", self._handle_login_page)
    r.add_get("/reset-password", self._handle_reset_password_page)
    r.add_get("/api/auth/status", self._handle_auth_status)
    r.add_post("/api/auth/login", self._handle_auth_login)
    r.add_post("/api/auth/logout", self._handle_auth_logout)
    r.add_post("/api/auth/forgot-password", self._handle_auth_forgot_password)
    r.add_post("/api/auth/reset-password", self._handle_auth_reset_password)

    # Authenticated UI, APIs & stream relay.
    r.add_get("/", protect(self._handle_index))
    r.add_get("/index.html", protect(self._handle_index))
    r.add_get("/static/{path:.+}", protect(self._handle_static))
    r.add_get("/api/account", protect(self._handle_account_get))
    r.add_post("/api/account/password", protect(self._handle_account_password))
    r.add_post(
      "/api/account/stream-credentials/regenerate",
      protect(self._handle_account_regenerate_creds),
    )
    r.add_post("/api/account/lineup", protect(self._handle_account_lineup))
    r.add_post(
      "/api/account/logo-theme", protect(self._handle_account_logo_theme)
    )
    r.add_post(
      "/api/account/channel-prefix",
      protect(self._handle_account_channel_prefix),
    )
    r.add_get("/api/admin/status", protect(self._handle_admin_status))
    r.add_post("/api/admin/sync", protect(self._handle_admin_sync))
    r.add_post(
      "/api/admin/rescan-failed", protect(self._handle_admin_rescan_failed)
    )
    r.add_post(
      r"/api/admin/rescan/{channel_id}", protect(self._handle_admin_rescan)
    )
    r.add_get(r"/api/admin/logs/{stream}", protect(self._handle_admin_log))
    r.add_get("/api/health", protect(self._handle_health))
    r.add_post("/api/epg/refresh", protect(self._handle_epg_refresh))
    r.add_post("/api/tuner/release", protect(self._handle_tuner_release))
    r.add_get("/api/lineup", protect(self._handle_lineup))
    r.add_get(
      r"/api/epg/{channel_ref:[A-Za-z0-9._-]+}",
      protect(self._handle_channel_epg),
    )
    r.add_get(
      r"/api/stream/{channel_ref:[A-Za-z0-9._-]+}",
      protect(self._handle_mpegts_stream),
    )
    r.add_get(
      r"/api/hls/{channel_ref:[A-Za-z0-9._-]+}/index.m3u8",
      protect(self._handle_hls_index),
    )
    r.add_get(
      r"/api/hls/{channel_ref:[A-Za-z0-9._-]+}/asset",
      protect(self._handle_hls_asset),
    )
    # Unknown `/api/*` paths: authenticate first, then JSON 404.
    r.add_route("*", "/api/{tail:.*}", protect(self._handle_api_not_found))

  # ---------------------------------------------------------------------------
  # Authentication & CSRF helpers
  # ---------------------------------------------------------------------------
  @staticmethod
  def _is_cross_site_mutation(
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

  def _reject_cross_site(self, request: web.Request) -> bool:
    return self._is_cross_site_mutation(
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

  @staticmethod
  def _require_request_context(
    request: web.Request,
  ) -> tuple[SessionInfo, UserAccount]:
    return request[_REQ_SESSION_KEY], request[_REQ_ACCOUNT_KEY]

  def _protected(self, handler: _Handler) -> _Handler:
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
        if request.path in ("/", "/index.html"):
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

      request[_REQ_SESSION_KEY] = session
      request[_REQ_ACCOUNT_KEY] = account
      response = await handler(request)
      if (
        not request.get(_REQ_COOKIE_ROTATED_KEY, False)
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

  # ---------------------------------------------------------------------------
  # Public & password-reset helpers/handlers
  # ---------------------------------------------------------------------------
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

  def _resolve_reset_base_url(self, request: web.Request) -> str:
    allowed = self._configured_public_base_urls()
    if allowed:
      matched = match_public_base_url(
        allowed,
        origin_header=request.headers.get("Origin"),
        host_header=request.headers.get("Host"),
        forwarded_host_header=request.headers.get("X-Forwarded-Host"),
        trust_forwarded_host=is_trusted_proxy_peer(
          request.remote,
          trust_proxy_headers=self.trust_proxy_headers,
          trusted_networks=self._trusted_proxy_networks,
        ),
        is_https=self._is_https_request(request),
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
    proto = self._server_protocol
    default_port = 443 if proto == "https" else 80
    if sock_port is None:
      sock_port = 443 if proto == "https" else 8080
    port_suffix = "" if sock_port == default_port else f":{sock_port}"
    return f"{proto}://{host_fmt}{port_suffix}"

  def _allow_account_reset_send(self, account_id: str, now: float) -> bool:
    cutoff = now - RESET_ACCOUNT_WINDOW_SEC
    prev = self._account_reset_sends.get(account_id)
    fresh = [ts for ts in prev if ts > cutoff] if prev else []
    if fresh:
      self._account_reset_sends[account_id] = fresh
    else:
      self._account_reset_sends.pop(account_id, None)

    if fresh and (now - fresh[-1]) < RESET_ACCOUNT_COOLDOWN_SEC:
      return False
    if len(fresh) >= RESET_ACCOUNT_WINDOW_MAX:
      return False

    if (
      account_id not in self._account_reset_sends
      and len(self._account_reset_sends) >= _MAX_ACCOUNT_RESET_TRACKED
    ):
      for key in list(self._account_reset_sends):
        kept = [ts for ts in self._account_reset_sends[key] if ts > cutoff]
        if kept:
          self._account_reset_sends[key] = kept
        else:
          self._account_reset_sends.pop(key, None)
      if len(self._account_reset_sends) >= _MAX_ACCOUNT_RESET_TRACKED:
        oldest = next(iter(self._account_reset_sends))
        self._account_reset_sends.pop(oldest, None)

    fresh.append(now)
    self._account_reset_sends[account_id] = fresh
    return True

  async def _send_password_reset_email(
    self,
    *,
    sender: EmailSenderProtocol,
    to_address: str,
    reset_url: str,
    ttl_sec: int,
  ) -> None:
    if ttl_sec >= 60:
      mins = max(1, round(ttl_sec / 60))
      expiry_label = f"{mins} minute" if mins == 1 else f"{mins} minutes"
    else:
      expiry_label = (
        f"{ttl_sec} second" if ttl_sec == 1 else f"{ttl_sec} seconds"
      )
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
    try:
      await sender.send(
        to_address=to_address,
        subject="Bellhop password reset",
        text_body=text_body,
        html_body=html_body,
      )
    except Exception as exc:
      logger.warning(
        "Password reset email delivery failed: %s",
        redact_url_secrets(str(exc)),
      )

  @staticmethod
  def _reject_simple_content_type(request: web.Request) -> web.Response | None:
    ctype = (
      (request.headers.get("Content-Type") or "")
      .split(";", 1)[0]
      .strip()
      .lower()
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

  @staticmethod
  def _throttled_response(
    *,
    client_ip: str,
    retry_after: int,
    event: str,
    surface: str,
    message: str,
    account_id: str = "",
    extra: Mapping[str, Any] | None = None,
  ) -> web.Response:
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

  @staticmethod
  async def _read_json_object(
    request: web.Request,
  ) -> tuple[dict[str, Any] | None, web.Response | None]:
    if not WebGuideApp._is_json_content_type(request):
      return None, json_response(
        {"error": "Content-Type must be application/json."},
        status=HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
      )
    body = await request.read()
    try:
      payload = (
        json.loads(body.decode("utf-8", errors="replace")) if body else {}
      )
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

  def _public_asset_handler(self, asset_name: str) -> _Handler:
    async def _handler(_request: web.Request) -> web.StreamResponse:
      return self._static_file_response(self.static_dir / asset_name)

    return _handler

  async def _handle_login_page(
    self, request: web.Request
  ) -> web.StreamResponse:
    next_url = sanitize_next_url(request.query.get("next", "/"))
    if self._session_for(request) is not None:
      return redirect_response(next_url)
    return bytes_response(
      render_login_page_html(
        next_url=next_url,
        password_reset_enabled=self.password_reset_enabled,
      ),
      "text/html; charset=utf-8",
    )

  async def _handle_reset_password_page(
    self, request: web.Request
  ) -> web.StreamResponse:
    no_ref = {"Referrer-Policy": "no-referrer"}
    token = request.query.get("token", "").strip()
    now_ts = int(self._clock())
    info = (
      self.auth.verify_password_reset_token(token, now_ts=now_ts)
      if self.password_reset_enabled and token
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

  async def _handle_auth_status(
    self, request: web.Request
  ) -> web.StreamResponse:
    session = self._session_for(request)
    payload: AuthStatusResponseDict = {
      "auth_required": True,
      "authenticated": session is not None,
      "account_id": session.account_id if session is not None else None,
      "email": session.email if session is not None else None,
      "expires_at": session.expires_at if session is not None else None,
    }
    return json_response(payload)

  async def _handle_auth_login(
    self, request: web.Request
  ) -> web.StreamResponse:
    if self._reject_cross_site(request):
      return json_response(
        {"authenticated": False, "error": "Cross-site login is forbidden"},
        status=HTTPStatus.FORBIDDEN,
      )
    is_json = "application/json" in request.content_type.lower()
    client_ip = self.resolve_client_ip(request)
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

    retry_after = self.login_limiter.check(client_ip)
    if retry_after > 0:
      msg = f"Too many failed sign-in attempts. Retry in {retry_after}s."
      if is_json:
        return self._throttled_response(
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
          password_reset_enabled=self.password_reset_enabled,
        ),
        "text/html; charset=utf-8",
        status=HTTPStatus.TOO_MANY_REQUESTS,
        headers={"Retry-After": str(retry_after)},
      )

    acct = await asyncio.to_thread(self.auth.authenticate, email, password)
    if acct is None:
      self.login_limiter.record_failure(client_ip)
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
          password_reset_enabled=self.password_reset_enabled,
        ),
        "text/html; charset=utf-8",
        status=HTTPStatus.UNAUTHORIZED,
      )

    self.login_limiter.record_success(client_ip)
    emit_audit_event(
      outcome="ok",
      event="auth_ok",
      surface="web_login",
      ip=client_ip,
      account_id=acct.account_id,
    )

    session, set_cookie = self._issue_session_cookie(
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

  async def _handle_auth_logout(
    self, request: web.Request
  ) -> web.StreamResponse:
    if self._reject_cross_site(request):
      return json_response(
        {"error": "Cross-site logout is forbidden"},
        status=HTTPStatus.FORBIDDEN,
      )
    session = self._session_for(request)
    self.auth.revoke_session_from_headers(
      request.headers, now_ts=int(self._clock())
    )
    if session is not None:
      emit_audit_event(
        outcome="ok",
        event="logout",
        surface="web_logout",
        ip=self.resolve_client_ip(request),
        account_id=session.account_id,
      )
    client_id = request.query.get("client", "").strip() or None
    if client_id and session is not None:
      released = await self.tuner_for(session.account_id).release_all(
        client_id=client_id
      )
      if released:
        self._hls.clear_account(session.account_id)
        acct = self.auth.account_by_id(session.account_id)
        if acct is not None:
          self._release_web_claim(acct)
    extra = {
      "Set-Cookie": self.auth.build_clear_cookie_header(
        secure=self._is_https_request(request)
      )
    }
    return json_response({"authenticated": False}, headers=extra)

  async def _handle_auth_forgot_password(
    self, request: web.Request
  ) -> web.StreamResponse:
    if self._reject_cross_site(request):
      return json_response(
        {"error": "Cross-site password reset is forbidden"},
        status=HTTPStatus.FORBIDDEN,
      )
    if not self.password_reset_enabled:
      return json_response(
        {"error": "Password reset via email is not enabled."},
        status=HTTPStatus.NOT_FOUND,
      )
    payload, err_resp = await self._read_json_object(request)
    if err_resp is not None:
      return err_resp
    assert payload is not None
    raw_email = payload.get("email")
    if not isinstance(raw_email, str):
      return json_response(
        {"error": "`email` must be a string."}, status=HTTPStatus.BAD_REQUEST
      )

    client_ip = self.resolve_client_ip(request)
    now_mono = float(self._clock())
    retry_after = self.reset_request_limiter.check(client_ip, now=now_mono)
    if retry_after > 0:
      return self._throttled_response(
        client_ip=client_ip,
        retry_after=retry_after,
        event="reset_throttled",
        surface="web_forgot_password",
        message=f"Too many password reset requests. Retry in {retry_after}s.",
      )
    self.reset_request_limiter.record_failure(client_ip, now=now_mono)

    acct = self.auth.account_by_email(raw_email)
    sender = self._active_email_sender()
    if (
      acct is not None
      and sender is not None
      and self._allow_account_reset_send(acct.account_id, now_mono)
    ):
      reset_tok, _info = self.auth.create_password_reset_token(
        acct,
        ttl_sec=self._password_reset_ttl_sec,
        now_ts=int(now_mono),
      )
      base_url = self._resolve_reset_base_url(request).rstrip("/")
      reset_url = f"{base_url}/reset-password?token={quote(reset_tok, safe='')}"
      self._spawn_background_task(
        self._send_password_reset_email(
          sender=sender,
          to_address=acct.email,
          reset_url=reset_url,
          ttl_sec=self._password_reset_ttl_sec,
        )
      )
    else:
      self.auth.run_dummy_reset_token_work()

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

  async def _handle_auth_reset_password(
    self, request: web.Request
  ) -> web.StreamResponse:
    if self._reject_cross_site(request):
      return json_response(
        {"error": "Cross-site password reset is forbidden"},
        status=HTTPStatus.FORBIDDEN,
      )
    if not self.password_reset_enabled:
      return json_response(
        {"error": "Password reset via email is not enabled."},
        status=HTTPStatus.NOT_FOUND,
      )
    payload, err_resp = await self._read_json_object(request)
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

    client_ip = self.resolve_client_ip(request)
    rst_scope = "rst"
    retry_after = self.login_limiter.check(client_ip, scope=rst_scope)
    if retry_after > 0:
      return self._throttled_response(
        client_ip=client_ip,
        retry_after=retry_after,
        event="auth_throttled",
        surface="web_reset",
        message=f"Too many password reset attempts. Retry in {retry_after}s.",
      )

    clean_token = raw_token.strip()
    now_ts = int(self._clock())
    info = self.auth.verify_password_reset_token(clean_token, now_ts=now_ts)
    if info is None or info.jti in self._inflight_reset_jtis:
      self.login_limiter.record_failure(client_ip, scope=rst_scope)
      emit_audit_event(
        outcome="fail",
        event="reset_invalid_token",
        surface="web_reset",
        ip=client_ip,
      )
      return json_response(
        {"error": "This password reset link is invalid or has expired."},
        status=HTTPStatus.BAD_REQUEST,
      )

    try:
      validate_new_web_password(new_pw)
    except ValueError as exc:
      return json_response({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)

    assert self._password_resetter is not None
    self._inflight_reset_jtis.add(info.jti)
    try:
      updated = await asyncio.to_thread(
        self._password_resetter, info.account_id, new_pw
      )
    except (ValueError, KeyError) as exc:
      return json_response({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
    finally:
      self._inflight_reset_jtis.discard(info.jti)

    self.auth.revoke_reset_token_info(
      info, raw_token=clean_token, now_ts=now_ts
    )
    self.login_limiter.record_success(client_ip, scope=rst_scope)
    emit_audit_event(
      outcome="ok",
      event="password_reset",
      surface="web_reset",
      ip=client_ip,
      account_id=updated.account_id,
    )
    new_session, set_cookie = self._issue_session_cookie(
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

  # ---------------------------------------------------------------------------
  # Authenticated UI & API handlers
  # ---------------------------------------------------------------------------
  async def _handle_index(self, _request: web.Request) -> web.StreamResponse:
    return self._static_file_response(self.static_dir / "index.html")

  async def _handle_static(self, request: web.Request) -> web.StreamResponse:
    root = self.static_dir.resolve()
    target = (root / request.match_info["path"]).resolve()
    if not target.is_relative_to(root):
      return json_response({"error": "Forbidden"}, status=HTTPStatus.FORBIDDEN)
    return self._static_file_response(target)

  async def _handle_api_not_found(
    self, request: web.Request
  ) -> web.StreamResponse:
    return json_response(
      {"error": f"Not found: {request.path}"}, status=HTTPStatus.NOT_FOUND
    )

  def _build_player_urls(
    self, request: web.Request, account: UserAccount
  ) -> PlayerUrlsDict:
    if not self._xtream_api_enabled:
      return {
        "xtream_server_url": "",
        "m3u_url": "",
        "m3u_hls_url": "",
        "xmltv_url": "",
      }
    if self._player_base_url_provider is not None:
      base = self._player_base_url_provider(request.headers).rstrip("/")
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

  def _requested_lineup_key(self, request: web.Request) -> str:
    requested = request.query.get("lineup", "").strip()
    return self.store.resolve_lineup_key(requested or None)

  def _is_admin_account(self, account: UserAccount) -> bool:
    return is_pipeline_account(account, self.auth.accounts())

  async def _account_info_payload(
    self,
    request: web.Request,
    account: UserAccount,
    *,
    force_refresh: bool = False,
    include_subscription: bool = True,
  ) -> AccountInfoResponseDict:
    options = await self.store.async_list_lineup_options()
    upstream_sub = (
      await self._upstream_account_provider(account, force_refresh)
      if (include_subscription and self._upstream_account_provider is not None)
      else None
    )
    return {
      "account_id": account.account_id,
      "email": account.email,
      "is_admin": self._is_admin_account(account),
      "xtream_username": account.xtream_username,
      "xtream_password": account.xtream_password,
      "xtream_lineup": account.lineup_id,
      "effective_xtream_lineup": self.store.resolve_lineup_key(
        account.lineup_id
      ),
      "xtream_logo_theme": account.logo_theme,
      "effective_xtream_logo_theme": effective_logo_theme(account.logo_theme),
      "xtream_prefix_channel_numbers": account.prefix_channel_numbers,
      "effective_xtream_prefix_channel_numbers": (
        effective_prefix_channel_numbers(account.prefix_channel_numbers)
      ),
      "available_lineups": options,
      "player_urls": self._build_player_urls(request, account),
      "upstream_subscription": upstream_sub,
    }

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

  async def _handle_account_get(
    self, request: web.Request
  ) -> web.StreamResponse:
    _session, account = self._require_request_context(request)
    include_raw = request.query.get("include_subscription", "").strip().lower()
    include_subscription = include_raw not in {"0", "false", "no"}
    force_refresh = (
      self._consume_refresh_cooldown(
        request,
        cache=self._last_manual_refresh_at,
        key=account.account_id,
      )
      if include_subscription
      else False
    )
    return json_response(
      await self._account_info_payload(
        request,
        account,
        force_refresh=force_refresh,
        include_subscription=include_subscription,
      )
    )

  async def _handle_account_password(
    self, request: web.Request
  ) -> web.StreamResponse:
    if self._password_changer is None:
      return json_response(
        {"error": "Password updates are not enabled in this mode."},
        status=HTTPStatus.NOT_IMPLEMENTED,
      )
    payload, err_resp = await self._read_json_object(request)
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

    session, _account = self._require_request_context(request)
    client_ip = self.resolve_client_ip(request)
    pwd_scope = f"pwd:{session.account_id}"
    retry_after = self.login_limiter.check(client_ip, scope=pwd_scope)
    if retry_after > 0:
      return self._throttled_response(
        client_ip=client_ip,
        retry_after=retry_after,
        event="auth_throttled",
        surface="web_password",
        account_id=session.account_id,
        message=f"Too many failed password attempts. Retry in {retry_after}s.",
      )

    try:
      updated = await asyncio.to_thread(
        self._password_changer, session.account_id, current_pw, new_pw
      )
    except PermissionError as exc:
      self.login_limiter.record_failure(client_ip, scope=pwd_scope)
      emit_audit_event(
        outcome="fail",
        event="password_mismatch",
        surface="web_password",
        ip=client_ip,
        account_id=session.account_id,
      )
      return json_response({"error": str(exc)}, status=HTTPStatus.FORBIDDEN)
    except (ValueError, KeyError) as exc:
      return json_response({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)

    self.login_limiter.record_success(client_ip, scope=pwd_scope)
    emit_audit_event(
      outcome="ok",
      event="password_changed",
      surface="web_password",
      ip=client_ip,
      account_id=updated.account_id,
    )
    now_ts = int(self._clock())
    _new_session, set_cookie = self._issue_session_cookie(
      request, updated, now_ts=now_ts, revoke_existing=True
    )
    request[_REQ_COOKIE_ROTATED_KEY] = True
    res_payload: PasswordChangeResponseDict = {
      "ok": True,
      "email": updated.email,
    }
    return json_response(res_payload, headers=set_cookie)

  async def _handle_account_regenerate_creds(
    self, request: web.Request
  ) -> web.StreamResponse:
    if (rejected := self._reject_simple_content_type(request)) is not None:
      return rejected
    if self._stream_creds_regenerator is None:
      return json_response(
        {"error": "Credential regeneration is not enabled in this mode."},
        status=HTTPStatus.NOT_IMPLEMENTED,
      )
    session, _account = self._require_request_context(request)
    try:
      updated = await asyncio.to_thread(
        self._stream_creds_regenerator, session.account_id
      )
    except (ValueError, KeyError) as exc:
      return json_response({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
    emit_audit_event(
      outcome="ok",
      event="stream_creds_rotated",
      surface="web_account",
      ip=self.resolve_client_ip(request),
      account_id=updated.account_id,
    )
    return json_response(await self._account_info_payload(request, updated))

  async def _handle_account_setting_update(
    self,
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
    payload, err_resp = await self._read_json_object(request)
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
    session, _account = self._require_request_context(request)
    try:
      updated = await asyncio.to_thread(setter, session.account_id, target)
    except (ValueError, KeyError) as exc:
      return json_response({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
    return json_response(await self._account_info_payload(request, updated))

  async def _handle_account_lineup(
    self, request: web.Request
  ) -> web.StreamResponse:
    options = await self.store.async_list_lineup_options()
    valid_keys = {opt["key"] for opt in options}

    def _validate_lineup(cleaned: str) -> str | None:
      if cleaned and cleaned not in valid_keys:
        raise ValueError(f"Unknown lineup {cleaned!r}.")
      return cleaned or None

    return await self._handle_account_setting_update(
      request,
      field="lineup",
      setter=self._account_lineup_setter,
      disabled_msg="Lineup selection is not writable in this mode.",
      validate=_validate_lineup,
    )

  async def _handle_account_logo_theme(
    self, request: web.Request
  ) -> web.StreamResponse:
    return await self._handle_account_setting_update(
      request,
      field="logo_theme",
      setter=self._account_logo_theme_setter,
      disabled_msg="Logo style selection is not writable in this mode.",
      validate=validate_logo_theme,
    )

  async def _handle_account_channel_prefix(
    self, request: web.Request
  ) -> web.StreamResponse:
    return await self._handle_account_setting_update(
      request,
      field="prefix_channel_numbers",
      setter=self._account_prefix_setter,
      disabled_msg="Channel number prefix selection is not writable in this mode.",
      parse_raw=validate_prefix_channel_numbers,
    )

  @staticmethod
  def format_active_web_channel(
    active_web: TunerActiveInfoDict | None,
  ) -> tuple[str | None, str | None]:
    """Return display `(channel_label, mode)` for an active Web relay."""
    if active_web is None:
      return None, None
    dial_label = default_channel_number(active_web["chno"])
    return f"{dial_label} - {active_web['channel_name']}", active_web["mode"]

  def _require_admin_request(
    self, request: web.Request
  ) -> tuple[SessionInfo, UserAccount, web.Response | None]:
    """Enforce authenticated `pipeline` account ownership (`403` + audit)."""
    session, account = self._require_request_context(request)
    if self._is_admin_account(account):
      return session, account, None
    emit_audit_event(
      outcome="fail",
      event="admin_forbidden",
      surface="web_admin",
      ip=self.resolve_client_ip(request),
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

  def _resolve_log_sources(self) -> dict[LogStreamName, StreamDestination]:
    sources: dict[LogStreamName, StreamDestination] = {
      name: "none" for name in LOG_STREAM_NAMES
    }
    if self._log_sources_provider is not None:
      for name, dest in self._log_sources_provider().items():
        if name in LOG_STREAM_NAMES:
          sources[name] = dest
    return sources

  def _build_fallback_admin_status(
    self, *, logs: list[AdminLogStreamInfoDict]
  ) -> AdminStatusResponseDict:
    accounts = self.auth.accounts()
    pipeline_ids = {a.account_id for a in select_pipeline_accounts(accounts)}
    tuners: list[AdminTunerAccountDict] = []
    for acct in accounts:
      active_web = self.active_tuner_for(acct.account_id)
      is_active = active_web is not None
      web_channel, web_mode = self.format_active_web_channel(active_web)
      tuners.append(
        {
          "account_id": acct.account_id,
          "email": acct.email,
          "is_pipeline": acct.account_id in pipeline_ids,
          "status": "Unknown",
          "active_connections": 1 if is_active else 0,
          "max_connections": 1,
          "free_slots": 0 if is_active else 1,
          "bellhop_web_active": 1 if is_active else 0,
          "validator_active": 0,
          "xtream_redirect_pending": 0,
          "external_active": 0,
          "releasing": False,
          "web_channel": web_channel,
          "web_mode": web_mode,
          "upstream_fetched_at": None,
          "upstream_error": False,
        }
      )
    return {
      "server_timestamp": int(self._clock()),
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
      "logs": logs,
      "sync_supported": self._admin_sync_trigger is not None,
    }

  async def _handle_admin_status(
    self, request: web.Request
  ) -> web.StreamResponse:
    """Return pipeline health, tuner allocations, and log stream metadata."""
    session, _account, denied = self._require_admin_request(request)
    if denied is not None:
      return denied

    force_refresh = self._consume_refresh_cooldown(
      request,
      cache=self._last_admin_refresh_at,
      key=session.account_id,
    )

    if self._admin_status_provider is not None:
      payload = await self._admin_status_provider(force_refresh)
      return json_response(payload)

    logs = await asyncio.to_thread(
      lambda: inspect_log_streams(self._resolve_log_sources())
    )
    return json_response(self._build_fallback_admin_status(logs=logs))

  @staticmethod
  def _is_json_content_type(request: web.Request) -> bool:
    ctype = (
      (request.headers.get("Content-Type") or "")
      .split(";", 1)[0]
      .strip()
      .lower()
    )
    return ctype == "application/json"

  def _should_release_tuner_for_pipeline(self, account: UserAccount) -> bool:
    pipe_accounts = select_pipeline_accounts(self.auth.accounts())
    return bool(
      pipe_accounts and pipe_accounts[0].account_id == account.account_id
    )

  async def _release_account_tuner(self, account: UserAccount) -> None:
    if not self._should_release_tuner_for_pipeline(account):
      return
    tuner = self.tuner_for(account.account_id)
    released = await tuner.release_all()
    if released or tuner.active_info is None:
      self._hls.clear_account(account.account_id)
      self._release_web_claim(account)
    if released and tuner.settle_sec > 0:
      await asyncio.sleep(tuner.settle_sec)

  async def _run_admin_background_trigger(
    self,
    request: web.Request,
    *,
    available: bool,
    disabled_msg: str,
    audit_event: str,
    invoke: Callable[[UserAccount], Awaitable[tuple[bool, str]]],
  ) -> web.StreamResponse:
    session, account, denied = self._require_admin_request(request)
    if denied is not None:
      return denied
    if not self._is_json_content_type(request):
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
        ip=self.resolve_client_ip(request),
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

  async def _handle_admin_sync(
    self, request: web.Request
  ) -> web.StreamResponse:
    """Trigger immediate background sync (`application/json` CSRF-guarded)."""
    trigger = self._admin_sync_trigger

    async def _invoke(_account: UserAccount) -> tuple[bool, str]:
      assert trigger is not None
      return await trigger()

    return await self._run_admin_background_trigger(
      request,
      available=trigger is not None,
      disabled_msg="Background scheduler is not enabled in this server configuration.",
      audit_event="admin_sync_triggered",
      invoke=_invoke,
    )

  async def _handle_admin_rescan_failed(
    self, request: web.Request
  ) -> web.StreamResponse:
    """Trigger background rescan of all failed channels (JSON CSRF-guarded)."""
    trigger = self._admin_rescan_failed_trigger

    async def _invoke(account: UserAccount) -> tuple[bool, str]:
      assert trigger is not None

      async def _release_before_start() -> None:
        await self._release_account_tuner(account)

      return await trigger(_release_before_start)

    return await self._run_admin_background_trigger(
      request,
      available=trigger is not None,
      disabled_msg="Failed-channel rescan is not enabled in this server configuration.",
      audit_event="admin_rescan_failed_triggered",
      invoke=_invoke,
    )

  async def _handle_admin_rescan(
    self, request: web.Request
  ) -> web.StreamResponse:
    """Probe all candidates for one channel (JSON CSRF-guarded)."""
    session, account, denied = self._require_admin_request(request)
    if denied is not None:
      return denied
    if not self._is_json_content_type(request):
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
    if self._admin_rescan_handler is None:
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
      await self._release_account_tuner(account)

    res = await self._admin_rescan_handler(channel_id, _release_before_start)
    emit_audit_event(
      outcome="ok" if res["ok"] else "fail",
      event="admin_channel_rescan",
      surface="web_admin",
      ip=self.resolve_client_ip(request),
      account_id=session.account_id,
    )
    status_map = {
      "not_found": HTTPStatus.NOT_FOUND,
      "busy": HTTPStatus.CONFLICT,
      "error": HTTPStatus.SERVICE_UNAVAILABLE,
    }
    return json_response(
      res, status=status_map.get(res["status"], HTTPStatus.OK)
    )

  async def _handle_admin_log(self, request: web.Request) -> web.StreamResponse:
    """Serve bounded log tail snapshots for `error`, `audit`, or `access`."""
    _session, _account, denied = self._require_admin_request(request)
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
      sources = self._resolve_log_sources()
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

  def epg_status(self, *, now_ts: int | None = None) -> EpgStatusDict:
    """Return current runtime EPG refresh and coverage status."""
    if self.epg_refresher is not None:
      return self.epg_refresher.status_dict(now_ts=now_ts)
    return EpgRefreshStatus.disabled().to_dict()

  async def _handle_health(self, request: web.Request) -> web.StreamResponse:
    session, _account = self._require_request_context(request)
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
    if (rejected := self._reject_simple_content_type(request)) is not None:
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

  async def _handle_tuner_release(
    self, request: web.Request
  ) -> web.StreamResponse:
    session, _account = self._require_request_context(request)
    account_id = session.account_id
    tuner = self.tuner_for(account_id)
    client_id = request.query.get("client", "").strip() or None
    released = await tuner.release_all(client_id=client_id)
    owner_client = self._hls.owner_client(account_id)
    if released or (
      tuner.active_info is None
      and (not client_id or not owner_client or owner_client == client_id)
    ):
      self._hls.clear_account(account_id)
      self._release_web_claim(_account)
    return json_response({"released": released})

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

  async def _resolve_web_channel(
    self, raw_ref: str, lineup_key: str
  ) -> WebChannel | None:
    return await self.store.async_resolve_channel(
      raw_ref, lineup_key=lineup_key
    )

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
  # Per-account single-tuner stream relay (MPEG-TS & HLS)
  # ---------------------------------------------------------------------------
  def _upstream_settings(self) -> tuple[str, str]:
    if self._upstream_config_provider is not None:
      return self._upstream_config_provider()
    return self._upstream_server_url, self._upstream_stream_format

  def _record_web_claim(
    self,
    account: UserAccount,
    *,
    session_token: str,
    ttl_sec: float | None = None,
  ) -> None:
    if self._tuner_usage is None:
      return
    server_url, _ = self._upstream_settings()
    try:
      cid = self._tuner_usage.record_web_relay(
        server_url,
        account,
        session_token=session_token,
        ttl_sec=ttl_sec,
      )
      if cid:
        self._active_web_accounts[account.account_id] = account
        self._last_claim_renew_at[account.account_id] = self._clock()
    except OSError as exc:
      logger.warning("Failed recording web tuner claim: %s", exc)

  def _renew_web_claim(
    self,
    account: UserAccount,
    *,
    session_token: str = "",
    ttl_sec: float | None = None,
    min_interval_sec: float = 0.0,
  ) -> None:
    if self._tuner_usage is None:
      return
    now = self._clock()
    if min_interval_sec > 0.0:
      last = self._last_claim_renew_at.get(account.account_id, 0.0)
      if (now - last) < min_interval_sec:
        return
    server_url, _ = self._upstream_settings()
    try:
      renewed = self._tuner_usage.renew_web_relay(
        server_url,
        account,
        session_token=session_token,
        ttl_sec=ttl_sec,
      )
      if not renewed and session_token:
        cid = self._tuner_usage.record_web_relay(
          server_url,
          account,
          session_token=session_token,
          ttl_sec=ttl_sec,
        )
        renewed = bool(cid)
      if renewed:
        self._active_web_accounts[account.account_id] = account
        self._last_claim_renew_at[account.account_id] = now
    except OSError as exc:
      logger.warning("Failed renewing web tuner claim: %s", exc)

  def _release_web_claim(
    self,
    account: UserAccount,
    *,
    session_token: str = "",
  ) -> None:
    if self._tuner_usage is None:
      return
    server_url, _ = self._upstream_settings()
    try:
      released = self._tuner_usage.release_web_relay(
        server_url, account, session_token=session_token
      )
      if released or not session_token:
        self._active_web_accounts.pop(account.account_id, None)
        self._last_claim_renew_at.pop(account.account_id, None)
    except OSError as exc:
      logger.warning("Failed releasing web tuner claim: %s", exc)

  def _candidate_entries_for(
    self, ch: WebChannel, account: UserAccount | None = None
  ) -> list[tuple[int, str]]:
    entries: list[tuple[int, str]] = []
    seen_urls: set[str] = set()
    server_url, stream_format = self._upstream_settings()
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

  def _is_cached_account_inactive(
    self, server_url: str, account: UserAccount | None
  ) -> bool:
    if self._tuner_usage is None or account is None or not server_url:
      return False
    snap = self._tuner_usage.get_local_usage(server_url, account)
    if snap.upstream is None:
      return False
    return snap.upstream.status.strip().lower() not in {
      "active",
      "unknown",
      "",
    }

  def _sync_failover_cursor_snapshot(self, lkey: str, loaded_at: float) -> None:
    prev = self._failover_cursor_loaded_at.get(lkey)
    if prev != loaded_at:
      self._failover_cursor_loaded_at[lkey] = loaded_at
      if prev is not None:
        stale = [
          k
          for k in (
            *self._failover_cursor,
            *self._failover_batch_failed_sids,
          )
          if k[0] == lkey
        ]
        for k in stale:
          self._failover_cursor.pop(k, None)
          self._failover_batch_failed_sids.pop(k, None)

  def _merge_pending_failed_sids(
    self,
    cursor_key: tuple[str, str, str],
    current_sids: Sequence[int],
    *,
    clear: bool,
  ) -> list[int]:
    prior = (
      self._failover_batch_failed_sids.pop(cursor_key, ())
      if clear
      else self._failover_batch_failed_sids.get(cursor_key, ())
    )
    merged: list[int] = []
    for sid in (*prior, *current_sids):
      if sid > 0 and sid not in merged:
        merged.append(sid)
    if not clear:
      if merged:
        self._failover_batch_failed_sids[cursor_key] = merged
      else:
        self._failover_batch_failed_sids.pop(cursor_key, None)
    return merged

  def _select_failover_batch(
    self,
    lkey: str,
    account_id: str,
    cid: str,
    cand_entries: Sequence[tuple[int, str]],
  ) -> tuple[int, list[tuple[int, str]]]:
    total = len(cand_entries)
    if total == 0:
      return 0, []
    key = (lkey, account_id, cid)
    start_idx = self._failover_cursor.get(key, 0)
    if start_idx < 0 or start_idx >= total:
      start_idx = 0
    return start_idx, list(
      cand_entries[start_idx : start_idx + PLAYBACK_FAILOVER_MAX_CANDIDATES]
    )

  @staticmethod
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
    self, lkey: str, primary_snap: LineupSnapshot, refs: Sequence[str]
  ) -> ExportMissingChannelRecord | None:
    direct = self._match_missing_offline_in_snapshot(primary_snap, refs)
    if direct is not None:
      return direct
    all_snaps = await asyncio.to_thread(self.store.get_all_snapshots)
    for opt_key, other_snap in all_snaps.items():
      if not opt_key or opt_key == lkey:
        continue
      matched = self._match_missing_offline_in_snapshot(
        other_snap, refs, allow_chno=False
      )
      if matched is not None:
        return matched
    return None

  async def _resolve_stream_target(
    self,
    refs: Sequence[str],
    lkey: str,
    account: UserAccount,
    *,
    not_found_error: str,
  ) -> tuple[WebChannel, list[tuple[int, str]]] | web.Response:
    snap = await self.store.async_get_snapshot(lineup_key=lkey)
    self._sync_failover_cursor_snapshot(lkey, snap.loaded_at)
    ch: WebChannel | None = None
    for ref in refs:
      ch = await self._resolve_web_channel(ref, lkey)
      if ch is not None:
        break
    if ch is None:
      missing_match = await self._find_missing_offline_channel(lkey, snap, refs)
      if missing_match is not None:
        return self._offline_stream_response(
          "Channel is currently offline",
          chno=missing_match.chno,
          channel_offline=True,
          status=HTTPStatus.GONE,
        )
      return json_response(
        {"error": not_found_error}, status=HTTPStatus.NOT_FOUND
      )
    cand_entries = self._candidate_entries_for(ch, account)
    if not cand_entries:
      return json_response(
        {"error": not_found_error}, status=HTTPStatus.NOT_FOUND
      )
    return ch, cand_entries

  @staticmethod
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

  def _schedule_failover_persist(
    self,
    channel_id: str,
    account: UserAccount | None,
    failed_sids: Sequence[int],
    active_sid: int | None,
  ) -> None:
    server_url, _ = self._upstream_settings()
    if (
      not failed_sids
      or self._playback_failover_handler is None
      or self._is_cached_account_inactive(server_url, account)
    ):
      return
    self._spawn_failover_task(
      self._playback_failover_handler(
        channel_id,
        tuple(failed_sids),
        active_sid if (active_sid and active_sid > 0) else None,
      )
    )

  async def _finalize_stream_failover(
    self,
    lkey: str,
    account_id: str,
    ch: WebChannel,
    account: UserAccount | None,
    *,
    cand_entries: Sequence[tuple[int, str]],
    start_idx: int,
    loop_state: _FailoverLoopState,
  ) -> web.Response:
    all_tried_black = (
      loop_state.saw_black_ts and not loop_state.non_black_failed
    )
    next_idx = start_idx + loop_state.tried_count
    exhausted_all = next_idx >= len(cand_entries)
    cursor_key = (lkey, account_id, ch.channel_id)
    server_url, _ = self._upstream_settings()
    handler = self._playback_failover_handler
    merged_failed = self._merge_pending_failed_sids(
      cursor_key, loop_state.black_ts_failed_sids, clear=exhausted_all
    )
    can_persist = (
      bool(merged_failed)
      and handler is not None
      and not self._is_cached_account_inactive(server_url, account)
    )
    if exhausted_all:
      self._failover_cursor.pop(cursor_key, None)
    else:
      self._failover_cursor[cursor_key] = next_idx

    if (
      can_persist and handler is not None and exhausted_all and all_tried_black
    ):
      task = self._spawn_failover_task(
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
        return self._offline_stream_response(
          "Channel is currently offline",
          chno=ch.chno,
          channel_offline=True,
          status=HTTPStatus.GONE,
        )
      return self._offline_stream_response(
        "Channel appears offline (black.ts placeholder)",
        chno=ch.chno,
        channel_offline=False,
        status=HTTPStatus.BAD_GATEWAY,
      )

    if exhausted_all and can_persist and handler is not None:
      self._spawn_failover_task(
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
      return self._offline_stream_response(
        "Channel appears offline (black.ts placeholder)",
        chno=ch.chno,
        channel_offline=False,
        status=HTTPStatus.BAD_GATEWAY,
      )
    return json_response(
      {"error": loop_state.last_err, "chno": ch.chno},
      status=HTTPStatus.BAD_GATEWAY,
    )

  @staticmethod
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

  @staticmethod
  def _is_request_disconnected(request: web.Request) -> bool:
    return request.transport is None or request.transport.is_closing()

  def _allowed_private_origins_for(
    self,
    ch: WebChannel | None,
    account: UserAccount | None = None,
  ) -> frozenset[tuple[str, int]]:
    if ch is None:
      return frozenset()
    urls = [url for _, url in self._candidate_entries_for(ch, account)]
    if account is not None and (
      edge_url := self._hls.peek_edge_url(account.account_id, ch.channel_id)
    ):
      urls.append(edge_url)
    return extract_explicit_private_origins(urls)

  def _register_hls_asset(
    self,
    ch: WebChannel,
    account: UserAccount,
    resolved_url: str,
  ) -> str:
    """Register an HTTP(S) HLS URL and return its opaque relay token."""
    return self._hls.register_asset(
      account.account_id,
      ch.channel_id,
      resolved_url,
      allowed_private_origins=self._allowed_private_origins_for(ch, account),
    )

  async def _stream_chunked_response(
    self,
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
      response.prepare(request), timeout=self.write_timeout_sec
    )
    last_hb = self._clock()
    async for chunk in upstream_resp.content.iter_chunked(chunk_size):
      if cancel_event is not None and cancel_event.is_set():
        break
      await asyncio.wait_for(
        response.write(chunk), timeout=self.write_timeout_sec
      )
      if on_heartbeat is not None:
        now = self._clock()
        if (now - last_hb) >= 10.0:
          last_hb = now
          on_heartbeat()
    await asyncio.wait_for(response.write_eof(), timeout=self.write_timeout_sec)
    return response

  async def _handle_mpegts_stream(
    self, request: web.Request
  ) -> web.StreamResponse:
    session_ctx, account = self._require_request_context(request)
    account_id = session_ctx.account_id
    tuner = self.tuner_for(account_id)
    raw_ref = request.match_info["channel_ref"]
    stripped_ref = raw_ref[:-3] if raw_ref.lower().endswith(".ts") else raw_ref
    lkey = self._requested_lineup_key(request)
    client_id = request.query.get("client", "").strip()
    refs = (
      (stripped_ref, raw_ref) if stripped_ref != raw_ref else (stripped_ref,)
    )
    resolved = await self._resolve_stream_target(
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

    start_idx, batch_entries = self._select_failover_batch(
      lkey, account_id, ch.channel_id, cand_entries
    )
    cursor_key = (lkey, account_id, ch.channel_id)
    allowed_origins = self._allowed_private_origins_for(ch, account)
    session = await tuner.preempt_and_acquire(
      chno=ch.chno,
      channel_name=ch.name,
      mode="mpegts",
      task=asyncio.current_task(),
      client_id=client_id,
      channel_id=ch.channel_id,
      is_disconnected=lambda: self._is_request_disconnected(request),
      on_preempt=lambda: self._hls.clear_account(account_id),
    )
    if session.cancel_event.is_set():
      if tuner.active_info is None:
        self._release_web_claim(account)
      return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)

    session_tok = str(session.session_id)
    response: web.StreamResponse | None = None

    def _on_started(resp_obj: web.StreamResponse) -> None:
      nonlocal response
      response = resp_obj

    loop_state = _FailoverLoopState(last_err="No candidate stream succeeded")
    preempted = False
    loop_t0 = self._clock()
    try:
      self._record_web_claim(account, session_token=session_tok)
      for idx, (cand_sid, target_url) in enumerate(batch_entries):
        if session.cancel_event.is_set():
          preempted = True
          break
        if (
          idx > 0
          and (self._clock() - loop_t0) >= PLAYBACK_FAILOVER_TIME_BUDGET_SEC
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
            self.client,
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
            if self._is_channel_offline_placeholder(final_url, resp.headers):
              loop_state.record_black(
                cand_sid, "Stream redirected to offline placeholder"
              )
              continue

            self._failover_cursor.pop(cursor_key, None)
            all_failed = self._merge_pending_failed_sids(
              cursor_key, loop_state.black_ts_failed_sids, clear=True
            )
            if all_failed:
              self._schedule_failover_persist(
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

            return await self._stream_chunked_response(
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
              on_heartbeat=lambda: self._renew_web_claim(
                account, session_token=session_tok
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
      return await self._finalize_stream_failover(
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
        self._release_web_claim(account, session_token=session_tok)
      finally:
        await tuner.mark_closed(session)

  async def _fetch_text(
    self,
    url: str,
    *,
    allowed_private_origins: Collection[tuple[str, int]] = (),
  ) -> tuple[int, str, str]:
    """GET `url`, returning `(status, final_url, decoded_body)`."""
    async with open_upstream_url(
      self.client,
      url,
      allowed_private_origins=allowed_private_origins,
    ) as resp:
      body = await resp.read()
      return resp.status, str(resp.url), body.decode("utf-8", errors="replace")

  async def _handle_hls_index(self, request: web.Request) -> web.StreamResponse:
    session_ctx, account = self._require_request_context(request)
    account_id = session_ctx.account_id
    tuner = self.tuner_for(account_id)
    req_ref = request.match_info["channel_ref"]
    lkey = self._requested_lineup_key(request)
    client_id = request.query.get("client", "").strip()
    tune_token = request.query.get("t", "").strip()
    resolved = await self._resolve_stream_target(
      (req_ref,),
      lkey,
      account,
      not_found_error=f"Channel {req_ref} not found",
    )
    if isinstance(resolved, web.Response):
      return resolved
    ch, cand_entries = resolved

    start_idx, batch_entries = self._select_failover_batch(
      lkey, account_id, ch.channel_id, cand_entries
    )
    cursor_key = (lkey, account_id, ch.channel_id)
    allowed_origins = self._allowed_private_origins_for(ch, account)
    session, is_new = await tuner.acquire_or_renew_hls(
      chno=ch.chno,
      channel_name=ch.name,
      channel_id=ch.channel_id,
      client_id=client_id,
      tune_token=tune_token,
      task=asyncio.current_task(),
      is_disconnected=lambda: self._is_request_disconnected(request),
      on_preempt=lambda active_cid: self._hls.prune_other_channels(
        account_id, active_cid
      ),
    )
    if session is None or session.cancel_event.is_set():
      if tuner.active_info is None:
        self._release_web_claim(account)
      return json_response(
        {"error": "Stream preempted by another viewer"},
        status=HTTPStatus.SERVICE_UNAVAILABLE,
      )
    session_tok = str(session.session_id)

    def _reg_asset(resolved_u: str) -> str:
      return self._register_hls_asset(ch, account, resolved_u)

    served_manifest = False
    channel_taken_offline = False
    try:
      if is_new:
        self._record_web_claim(
          account,
          session_token=session_tok,
          ttl_sec=HLS_TUNER_CLAIM_TTL_SEC,
        )
      else:
        self._renew_web_claim(
          account,
          session_token=session_tok,
          ttl_sec=HLS_TUNER_CLAIM_TTL_SEC,
          min_interval_sec=5.0,
        )
      if client_id:
        self._hls.set_owner_client(account_id, client_id)

      # 1. Reuse the cached edge playlist URL so 5s hls.js polls stay on one
      #    edge session for this account & station.
      edge_url = self._hls.get_edge_url(account_id, ch.channel_id)
      if edge_url is not None:
        try:
          status, final_url, text = await self._fetch_text(
            edge_url, allowed_private_origins=allowed_origins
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
            self._hls.set_edge_url(account_id, ch.channel_id, final_url)
            tuner.touch_hls_lease(ch.channel_id)
            served_manifest = True
            return self._manifest_response(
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
          self._hls.pop_edge_url(account_id, ch.channel_id)

      # 2. Acquire a fresh HLS session across candidate URLs (skipping
      #    channel-offline placeholders before #EXTM3U validation).
      loop_state = _FailoverLoopState(last_err="Upstream HLS unavailable")
      loop_t0 = self._clock()
      for idx, (cand_sid, raw_src) in enumerate(batch_entries):
        if session.cancel_event.is_set():
          return json_response(
            {"error": "Stream preempted by another viewer"},
            status=HTTPStatus.SERVICE_UNAVAILABLE,
          )
        if (
          idx > 0
          and (self._clock() - loop_t0) >= PLAYBACK_FAILOVER_TIME_BUDGET_SEC
        ):
          break
        if idx > 0 and tuner.settle_sec > 0:
          await asyncio.sleep(tuner.settle_sec)
        loop_state.tried_count += 1
        hls_url = _to_hls_url(raw_src)
        try:
          status, final_url, manifest_text = await self._fetch_text(
            hls_url, allowed_private_origins=allowed_origins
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
        self._failover_cursor.pop(cursor_key, None)
        all_failed = self._merge_pending_failed_sids(
          cursor_key, loop_state.black_ts_failed_sids, clear=True
        )
        if all_failed:
          self._schedule_failover_persist(
            ch.channel_id,
            account,
            all_failed,
            cand_sid or None,
          )
        if final_url != hls_url:
          self._hls.set_edge_url(account_id, ch.channel_id, final_url)
        tuner.touch_hls_lease(ch.channel_id)
        served_manifest = True
        return self._manifest_response(
          rewrite_hls_manifest(
            manifest_text,
            final_url,
            ch.channel_id,
            register_asset=_reg_asset,
          )
        )

      resp = await self._finalize_stream_failover(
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
          self._release_web_claim(account, session_token=session_tok)
        finally:
          await tuner.mark_closed(session)

  @staticmethod
  def _manifest_response(manifest: str) -> web.Response:
    return bytes_response(
      manifest.encode("utf-8"), "application/vnd.apple.mpegurl; charset=utf-8"
    )

  async def _handle_hls_asset(self, request: web.Request) -> web.StreamResponse:
    session_ctx, account = self._require_request_context(request)
    account_id = session_ctx.account_id
    tuner = self.tuner_for(account_id)
    req_ref = request.match_info["channel_ref"]
    lkey = self._requested_lineup_key(request)
    token = request.query.get("u", "").strip()
    if not token:
      return json_response(
        {"error": "Missing asset token"}, status=HTTPStatus.BAD_REQUEST
      )
    ch = await self._resolve_web_channel(req_ref, lkey)
    if ch is None:
      return json_response(
        {"error": "Invalid or expired HLS asset token"},
        status=HTTPStatus.FORBIDDEN,
      )
    asset_url = self._hls.resolve_asset(account_id, ch.channel_id, token)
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
    self._renew_web_claim(
      account,
      session_token=active_tok,
      ttl_sec=HLS_TUNER_CLAIM_TTL_SEC,
      min_interval_sec=5.0,
    )

    allowed_origins = self._allowed_private_origins_for(ch, account)
    response: web.StreamResponse | None = None

    def _on_started(resp_obj: web.StreamResponse) -> None:
      nonlocal response
      response = resp_obj

    try:
      async with open_upstream_url(
        self.client,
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
            return self._manifest_response(
              rewrite_hls_manifest(
                text,
                str(resp.url),
                ch.channel_id,
                register_asset=lambda resolved_u: self._register_hls_asset(
                  ch, account, resolved_u
                ),
              )
            )
          return bytes_response(body, ctype or "application/octet-stream")

        # Stream binary TS/fMP4 HLS segment via HTTP/1.1 chunked encoding.
        return await self._stream_chunked_response(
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

  # ---------------------------------------------------------------------------
  # Static files
  # ---------------------------------------------------------------------------
  @staticmethod
  def _static_file_response(file_path: Path) -> web.StreamResponse:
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
    cache_hdr = (
      "public, max-age=3600"
      if ("vendor" in file_path.parts or file_path.suffix in (".svg", ".ico"))
      else "no-cache"
    )
    return web.FileResponse(
      file_path,
      headers={"Content-Type": content_type, "Cache-Control": cache_hdr},
    )

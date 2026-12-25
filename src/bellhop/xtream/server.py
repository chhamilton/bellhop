"""Passthrough Xtream Codes & SQLite EPG server (`bellhop serve`, aiohttp).

Xtream Codes HTTP Contract & Wire Layouts
-----------------------------------------
- `GET/POST /player_api.php` (and `/player.php`):
  - No `action`: returns `{"user_info": {...}, "server_info": {...}}`
    (`{"user_info": {"auth": 0}}` on invalid credentials, rate-limited per IP).
  - `action=get_live_categories`: returns `list[PassthroughCategoryDict]`.
  - `action=get_live_streams` (+ optional `category_id`): returns
    `list[PlayerApiStreamDict]` (`direct_source` is always `""` so upstream
    credentials never leak).
  - `action=get_short_epg` / `get_simple_data_table`: serves lineup-filtered,
    base64-encoded UTF-8 listings locally from `cache/epg.sqlite3` (`limit`
    clamped to `1..200`).
  - VOD / Series actions return valid empty Xtream structures (`[]` or `{...}`).
- `GET/POST /panel_api.php`: returns unified `user_info`, `server_info`,
  `categories.live`, and `available_channels` keyed by channel number.
- `GET/HEAD /get.php`, `/playlist.m3u`, `/playlist.m3u8`: dynamically renders
  `m3u` or `m3u_plus` playlists (`output=ts` or `hls`/`m3u8`, optional
  `category_id` filter) pointing at this server's `/live/<user>/<pass>/<id>`
  and `/xmltv.php` endpoints.
- `GET/HEAD /xmltv.php`, `/epg.xml`: streams lineup-filtered XMLTV directly
  from `cache/epg.sqlite3` via keyset pagination (`302` redirecting to the
  upstream XMLTV URL only as a fallback when SQLite has 0 listings).
- `GET/HEAD /live/<user>/<pass>/<id>[.<ext>]`, `/<user>/<pass>/<id>[.<ext>]`:
  authenticates `xtream_server` credentials and issues an HTTP `302` redirect
  to the upstream IPTV stream URL.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import threading
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http import HTTPStatus
from pathlib import Path
from typing import Any, TypedDict
from urllib.parse import quote, urlparse

from aiohttp import web

from bellhop.common.accounts import (
  LogoTheme,
  UserAccount,
  build_upstream_stream_url,
  build_upstream_xmltv_url,
  effective_logo_theme,
  effective_prefix_channel_numbers,
  format_xtream_channel_name,
)
from bellhop.common.dial import default_channel_number, m3u_tvg_chno
from bellhop.common.export_bundle import (
  CachedBundleStore,
  ExportBundleData,
  ExportBundleReader,
  MultiExportBundleReader,
)
from bellhop.common.http_utils import (
  DEFAULT_TRUSTED_PROXY_IPS,
  IpNetwork,
  LoginRateLimiter,
  bytes_response,
  constant_time_credential_match,
  create_web_app,
  detect_device_ip,
  format_advertised_base_url,
  json_response,
  parse_trusted_proxy_networks,
  redirect_response,
  resolve_advertised_host_port,
  resolve_bind_host,
  resolve_request_client_ip,
  start_site,
)
from bellhop.common.logging_utils import emit_audit_event
from bellhop.common.text_utils import sanitize_single_line_text
from bellhop.common.tuner_usage import TunerUsageTracker, client_key_for
from bellhop.epg.models import DEFAULT_LINEUP_KEY
from bellhop.logos import add_logo_routes, resolve_logo_url
from bellhop.xtream.client import XtreamAccountInfo

__all__ = [
  "PassthroughCategory",
  "PassthroughCategoryDict",
  "PassthroughStream",
  "PlayerApiStreamDict",
  "XtreamExportSnapshot",
  "XtreamExportStore",
  "XtreamPassthroughServer",
  "detect_device_ip",
  "resolve_bind_host",
]

logger = logging.getLogger("bellhop.serve")

_Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]
XmltvChunksProvider = Callable[
  [str, str, LogoTheme], Awaitable[Iterator[bytes] | None]
]


class PassthroughCategoryDict(TypedDict):
  """Xtream `get_live_categories` wire item."""

  category_id: str
  category_name: str
  parent_id: int


class PlayerApiStreamDict(TypedDict):
  """Public Xtream `get_live_streams` wire item (`direct_source` redacted)."""

  num: int
  name: str
  stream_type: str
  stream_id: int
  stream_icon: str
  epg_channel_id: str
  added: str
  is_adult: int
  category_id: str
  category_ids: list[int]
  custom_sid: str
  tv_archive: int
  direct_source: str
  tv_archive_duration: int


def _rewrite_stream_extension(upstream_url: str, requested_ext: str) -> str:
  """Adapt `.ts` or `.m3u8` extension on an upstream stream URL."""
  ext = requested_ext.strip().lstrip(".").lower()
  if not ext or ext not in {"ts", "m3u8"}:
    return upstream_url
  if re.search(r"\.(?:ts|m3u8)(?:\?|$)", upstream_url, flags=re.IGNORECASE):
    return re.sub(
      r"\.(?:ts|m3u8)(\?.*)?$",
      f".{ext}\\1",
      upstream_url,
      flags=re.IGNORECASE,
    )
  return f"{upstream_url.rstrip('/')}.{ext}"


def _escape_m3u_attr(value: str) -> str:
  return sanitize_single_line_text(value).replace('"', "'")


def _build_extinf_plus(
  *,
  num: int,
  channel_number: str,
  epg_channel_id: str,
  name: str,
  gracenote_station_id: str,
  stream_icon: str,
  category_name: str,
  language: str,
) -> str:
  tvg_chno = m3u_tvg_chno(num, channel_number)
  display_label = default_channel_number(num, channel_number)
  attrs = [
    f'tvg-chno="{_escape_m3u_attr(tvg_chno)}"',
    f'channel-id="{_escape_m3u_attr(display_label)}"',
    f'tvg-id="{_escape_m3u_attr(epg_channel_id)}"',
    f'tvg-name="{_escape_m3u_attr(name)}"',
  ]
  if gracenote_station_id:
    attrs.append(
      f'tvc-guide-stationid="{_escape_m3u_attr(gracenote_station_id)}"'
    )
  if stream_icon:
    attrs.append(f'tvg-logo="{_escape_m3u_attr(stream_icon)}"')
  attrs.append(f'group-title="{_escape_m3u_attr(category_name)}"')
  if language:
    attrs.append(f'tvg-language="{_escape_m3u_attr(language)}"')
  safe_name = sanitize_single_line_text(name)
  return f"#EXTINF:-1 {' '.join(attrs)},{safe_name}"


@dataclass(slots=True)
class PassthroughCategory:
  """Normalized lineup category served by `XtreamPassthroughServer`."""

  category_id: str
  category_name: str
  parent_id: int = 0

  def to_dict(self) -> PassthroughCategoryDict:
    return {
      "category_id": self.category_id,
      "category_name": self.category_name,
      "parent_id": self.parent_id,
    }


@dataclass(slots=True)
class PassthroughStream:
  """Normalized mapped channel with internal upstream passthrough URL."""

  num: int
  name: str
  stream_id: int
  stream_icon: str
  epg_channel_id: str
  added: str
  category_id: str
  category_ids: list[int]
  category_name: str
  custom_sid: str
  upstream_url: str
  stream_type: str = "live"
  is_adult: int = 0
  tv_archive: int = 0
  tv_archive_duration: int = 0
  language: str = ""
  gracenote_station_id: str = ""
  channel_number: str = ""
  channel_id: str = ""
  stream_icon_dark: str = ""
  stream_icon_light: str = ""
  upstream_stream_id: int = 0
  is_duplicate: bool = False
  category_id_set: frozenset[str] = field(init=False, repr=False)

  def __post_init__(self) -> None:
    if self.upstream_stream_id <= 0:
      self.upstream_stream_id = self.stream_id
    ids = {str(cid) for cid in self.category_ids if cid is not None}
    if self.category_id.strip():
      ids.add(self.category_id.strip())
    self.category_id_set = frozenset(ids)

  def icon_for_theme(self, logo_theme: str = "dark", base_url: str = "") -> str:
    """Resolve logo URL for `logo_theme` (`'dark'` or `'light'`)."""
    raw = (
      (self.stream_icon_light or self.stream_icon_dark or self.stream_icon)
      if effective_logo_theme(logo_theme) == "light"
      else (self.stream_icon_dark or self.stream_icon or self.stream_icon_light)
    )
    return resolve_logo_url(raw, base_url=base_url)

  def to_player_api_dict(
    self,
    *,
    base_url: str = "",
    logo_theme: str = "dark",
    prefix_channel_numbers: bool = True,
  ) -> PlayerApiStreamDict:
    """Serialize public `player_api.php` stream without `upstream_url`."""
    return {
      "num": self.num,
      "name": format_xtream_channel_name(
        self.name, self.channel_number, prefix=prefix_channel_numbers
      ),
      "stream_type": self.stream_type,
      "stream_id": self.stream_id,
      "stream_icon": self.icon_for_theme(logo_theme, base_url),
      "epg_channel_id": self.epg_channel_id,
      "added": self.added,
      "is_adult": self.is_adult,
      "category_id": self.category_id,
      "category_ids": list(self.category_ids),
      "custom_sid": self.custom_sid,
      "tv_archive": self.tv_archive,
      "direct_source": "",
      "tv_archive_duration": self.tv_archive_duration,
    }


@dataclass(slots=True)
class XtreamExportSnapshot:
  """Hot-reloadable snapshot of Phase (5) exported lineup artifacts.

  Holds categories, live streams, and passthrough upstream URLs.
  """

  lineup_id: str = ""
  provider: str = "Bellhop"
  market: str = ""
  timezone: str = "UTC"
  max_connections: str = "1"
  allowed_output_formats: list[str] = field(
    default_factory=lambda: ["m3u8", "ts"]
  )
  exp_date: str | None = None
  is_trial: str = "0"
  account_username: str = ""
  xmltv_url: str = ""
  all_category_id: str = ""
  categories: list[PassthroughCategory] = field(default_factory=list)
  streams: list[PassthroughStream] = field(default_factory=list)
  stream_by_id: dict[int, PassthroughStream] = field(default_factory=dict)
  stream_by_num: dict[int, PassthroughStream] = field(default_factory=dict)
  loaded_at: float = 0.0
  valid_category_ids: frozenset[str] = field(init=False, repr=False)
  _live_streams_bytes_lock: threading.Lock = field(
    default_factory=threading.Lock, init=False, repr=False
  )
  _live_streams_bytes_cache: dict[tuple[str, str, LogoTheme, bool], bytes] = (
    field(default_factory=dict, init=False, repr=False)
  )

  def __post_init__(self) -> None:
    self.valid_category_ids = frozenset(
      cat_id
      for cat_id in (
        *(c.category_id.strip() for c in self.categories),
        *(cid for s in self.streams for cid in s.category_id_set),
      )
      if cat_id
    )

  def get_live_streams_json_bytes(
    self,
    category_id: str = "",
    *,
    base_url: str = "",
    logo_theme: LogoTheme = "dark",
    prefix_channel_numbers: bool = True,
  ) -> bytes:
    """Return pre-serialized UTF-8 JSON bytes for `get_live_streams`."""
    key = category_id.strip()
    if key and key not in self.valid_category_ids:
      return b"[]"
    norm_base = base_url.rstrip("/")
    norm_theme = effective_logo_theme(logo_theme)
    prefix_flag = bool(prefix_channel_numbers)
    cache_key = (key, norm_base, norm_theme, prefix_flag)
    with self._live_streams_bytes_lock:
      cached = self._live_streams_bytes_cache.get(cache_key)
      if cached is not None:
        return cached
    payload = [
      s.to_player_api_dict(
        base_url=norm_base,
        logo_theme=norm_theme,
        prefix_channel_numbers=prefix_flag,
      )
      for s in self.streams
      if not key or key in s.category_id_set
    ]
    encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    with self._live_streams_bytes_lock:
      if len(self._live_streams_bytes_cache) >= 64:
        self._live_streams_bytes_cache.clear()
      return self._live_streams_bytes_cache.setdefault(cache_key, encoded)


class XtreamExportStore:
  """Reads Phase (5) `output/xtream/` outputs with mtime hot reload."""

  def __init__(
    self,
    xtream_dir: Path | None = None,
    *,
    fallback_xmltv_url: str = "",
    bundle_reader: ExportBundleReader | None = None,
    multi_reader: MultiExportBundleReader | None = None,
  ) -> None:
    resolved_dir = (
      xtream_dir.resolve()
      if xtream_dir is not None
      else Path("output/xtream").resolve()
    )
    self.xtream_dir = resolved_dir
    self._cache = CachedBundleStore[XtreamExportSnapshot](
      build_snapshot=self._build_snapshot,
      xtream_dir=resolved_dir,
      fallback_xmltv_url=fallback_xmltv_url,
      bundle_reader=bundle_reader,
      multi_reader=multi_reader,
      default_key=DEFAULT_LINEUP_KEY,
      on_reload=self._log_reload,
    )

  @property
  def fallback_xmltv_url(self) -> str:
    return self._cache.fallback_xmltv_url

  @fallback_xmltv_url.setter
  def fallback_xmltv_url(self, value: str) -> None:
    self._cache.fallback_xmltv_url = value

  @staticmethod
  def _log_reload(
    key: str,
    reader: ExportBundleReader,
    prev_snap: XtreamExportSnapshot,
    snap: XtreamExportSnapshot,
  ) -> None:
    delta = len(snap.streams) - len(prev_snap.streams)
    delta_str = f" ({delta:+d})" if delta else ""
    logger.info(
      "Reloaded Xtream API playlist [%s] from %s: %d streams%s across %d categories [%s].",
      key,
      reader.xtream_dir,
      len(snap.streams),
      delta_str,
      len(snap.categories),
      snap.lineup_id,
    )

  def resolve_lineup_key(self, requested: str | None = None) -> str:
    """Resolve account or explicit lineup identifier to a configured key."""
    return self._cache.resolve_lineup_key(requested)

  def get_snapshot(
    self,
    *,
    lineup_key: str | None = None,
    force_reload: bool = False,
  ) -> XtreamExportSnapshot:
    return self._cache.get_snapshot(
      lineup_key=lineup_key, force_reload=force_reload
    )

  async def async_get_snapshot(
    self,
    *,
    lineup_key: str | None = None,
    force_reload: bool = False,
  ) -> XtreamExportSnapshot:
    """Async-safe snapshot retrieval offloading disk reloads."""
    return await self._cache.async_get_snapshot(
      lineup_key=lineup_key, force_reload=force_reload
    )

  def get_all_snapshots(
    self, *, force_reload: bool = False
  ) -> dict[str, XtreamExportSnapshot]:
    """Return snapshots for all active lineups keyed by lineup identifier."""
    return self._cache.get_all_snapshots(force_reload=force_reload)

  def _build_snapshot(
    self, bundle_data: ExportBundleData
  ) -> XtreamExportSnapshot:
    if not bundle_data.initialized:
      return XtreamExportSnapshot(
        lineup_id=bundle_data.lineup_id,
        provider=bundle_data.provider,
        market=bundle_data.market,
        timezone=bundle_data.timezone,
        xmltv_url=bundle_data.xmltv_url,
        loaded_at=bundle_data.loaded_at,
      )

    categories = [
      PassthroughCategory(
        category_id=cat.category_id,
        category_name=cat.category_name,
        parent_id=cat.parent_id,
      )
      for cat in bundle_data.categories
    ]

    streams: list[PassthroughStream] = []
    stream_by_id: dict[int, PassthroughStream] = {}
    stream_by_num: dict[int, PassthroughStream] = {}

    for rec in bundle_data.streams:
      stream_id = rec.stream_id or rec.num
      display_label = default_channel_number(rec.num, rec.channel_number)
      normalized = PassthroughStream(
        num=rec.num,
        name=rec.name,
        stream_type=rec.stream_type,
        stream_id=stream_id,
        stream_icon=rec.stream_icon,
        epg_channel_id=rec.epg_channel_id,
        added=rec.added,
        is_adult=rec.is_adult,
        category_id=rec.category_id,
        category_ids=list(rec.category_ids),
        category_name=rec.category_name,
        custom_sid=rec.custom_sid or display_label,
        tv_archive=rec.tv_archive,
        tv_archive_duration=rec.tv_archive_duration,
        language=rec.language,
        gracenote_station_id=rec.gracenote_station_id,
        channel_number=rec.channel_number,
        channel_id=rec.channel_id,
        upstream_url=rec.direct_source,
        stream_icon_dark=rec.stream_icon_dark or rec.stream_icon,
        stream_icon_light=(
          rec.stream_icon_light or rec.stream_icon_dark or rec.stream_icon
        ),
        upstream_stream_id=rec.upstream_stream_id or stream_id,
        is_duplicate=rec.is_duplicate,
      )
      streams.append(normalized)
      stream_by_id.setdefault(stream_id, normalized)
      stream_by_num[rec.num] = normalized

    snap = XtreamExportSnapshot(
      lineup_id=bundle_data.lineup_id,
      provider=bundle_data.provider,
      market=bundle_data.market,
      timezone=bundle_data.timezone,
      max_connections=bundle_data.max_connections,
      allowed_output_formats=list(bundle_data.allowed_output_formats),
      exp_date=bundle_data.exp_date,
      is_trial=bundle_data.is_trial,
      account_username=bundle_data.account_username,
      xmltv_url=bundle_data.xmltv_url,
      all_category_id=bundle_data.all_category_id,
      categories=categories,
      streams=streams,
      stream_by_id=stream_by_id,
      stream_by_num=stream_by_num,
      loaded_at=bundle_data.loaded_at,
    )
    snap.get_live_streams_json_bytes("")
    return snap


def _resolve_request_logo_theme(
  params: Mapping[str, str], account: UserAccount
) -> LogoTheme:
  """Resolve logo polarity from `?logo_bg=` query or account default."""
  raw = params.get("logo_bg", "").strip().lower()
  if raw in {"dark", "light"}:
    return "light" if raw == "light" else "dark"
  return effective_logo_theme(account.logo_theme)


def _resolve_request_prefix_channel_numbers(
  params: Mapping[str, str], account: UserAccount
) -> bool:
  """Resolve channel-number name prefix from `?prefix_chno=` or account."""
  raw = params.get("prefix_chno", "").strip().lower()
  if raw in {"1", "true", "yes", "on"}:
    return True
  if raw in {"0", "false", "no", "off"}:
    return False
  return effective_prefix_channel_numbers(account.prefix_channel_numbers)


class XtreamPassthroughServer:
  """aiohttp Xtream Codes API server with `302` upstream passthrough.

  Routes are registered via `add_routes()` (shared listener with the Web
  Guide) or `build_app()` / `start()` (dedicated listener).
  """

  def __init__(
    self,
    store: XtreamExportStore,
    *,
    accounts: Sequence[UserAccount] = (),
    accounts_provider: Callable[[], Sequence[UserAccount]] | None = None,
    upstream_server_url: str = "",
    upstream_stream_format: str = "ts",
    upstream_config_provider: Callable[[], tuple[str, str]] | None = None,
    upstream_account_provider: (
      Callable[[UserAccount], Awaitable[XtreamAccountInfo | None]] | None
    ) = None,
    tuner_usage: TunerUsageTracker | None = None,
    host: str = "0.0.0.0",
    port: int = 8081,
    public_host: str | None = None,
    public_port: int | None = None,
    server_protocol: str = "http",
    login_limiter: LoginRateLimiter | None = None,
    trust_proxy_headers: bool = False,
    trusted_proxy_ips: Sequence[str] = DEFAULT_TRUSTED_PROXY_IPS,
    logos_dir: Path | None = None,
    epg_xmltv_chunks_provider: XmltvChunksProvider | None = None,
    epg_short_provider: (
      Callable[[int, str, str, int, str], Awaitable[list[dict[str, Any]]]]
      | None
    ) = None,
    on_redirect: Callable[[str, str], None] | None = None,
  ) -> None:
    self.store = store
    self._accounts: tuple[UserAccount, ...] = tuple(accounts)
    self._accounts_provider = accounts_provider
    self._upstream_server_url = upstream_server_url
    self._upstream_stream_format = upstream_stream_format or "ts"
    self._upstream_config_provider = upstream_config_provider
    self._upstream_account_provider = upstream_account_provider
    self._tuner_usage = tuner_usage
    self._on_redirect = on_redirect
    self.bind_host = resolve_bind_host(host)
    self.port = port
    self.public_host = public_host
    self.public_port = public_port
    self.server_protocol = server_protocol
    self.login_limiter: LoginRateLimiter = login_limiter or LoginRateLimiter()
    self.trust_proxy_headers = bool(trust_proxy_headers)
    self._trusted_proxy_networks: tuple[IpNetwork, ...] = (
      parse_trusted_proxy_networks(trusted_proxy_ips)
    )
    self.logos_dir = logos_dir.resolve() if logos_dir is not None else None
    self.epg_xmltv_chunks_provider = epg_xmltv_chunks_provider
    self.epg_short_provider = epg_short_provider
    self._client_key_salt = secrets.token_bytes(32)
    self._runner: web.AppRunner | None = None
    self._created_at = int(time.time())

  def current_accounts(self) -> tuple[UserAccount, ...]:
    """Return active configured user accounts."""
    if self._accounts_provider is not None:
      return tuple(self._accounts_provider())
    return self._accounts

  @property
  def auth_configured(self) -> bool:
    """Return `True` when at least one Bellhop Xtream credential exists."""
    return any(
      bool(a.xtream_username and a.xtream_password)
      for a in self.current_accounts()
    )

  # ---------------------------------------------------------------------------
  # Lifecycle (dedicated listener)
  # ---------------------------------------------------------------------------
  @property
  def bound_port(self) -> int:
    return self.port

  def resolve_client_ip(self, request: web.Request) -> str:
    """Resolve effective client IP honoring configured reverse-proxy trust."""
    return resolve_request_client_ip(
      request,
      trust_proxy_headers=self.trust_proxy_headers,
      trusted_networks=self._trusted_proxy_networks,
    )

  def build_app(self) -> web.Application:
    """Return a standalone `aiohttp` application serving only the Xtream API."""
    app = create_web_app(client_ip_resolver=self.resolve_client_ip)
    self.add_routes(app, include_health=True)
    return app

  async def start(self) -> XtreamPassthroughServer:
    self._runner, self.port = await start_site(
      self.build_app(), self.bind_host, self.port
    )
    return self

  async def stop(self) -> None:
    if self._runner is not None:
      await self._runner.cleanup()
      self._runner = None

  def add_routes(
    self, app: web.Application, *, include_health: bool = False
  ) -> None:
    """Register Xtream Codes API & passthrough routes on `app`.

    Args:
      app: Target application.
      include_health: Also register `/health` and `/api/health` (only for a
        dedicated listener; the shared listener provides its own `/health`).
    """
    r = app.router
    if include_health:
      r.add_get("/health", self._handle_health)
      r.add_get("/api/health", self._handle_health)
    for path in ("/player_api.php", "/player.php"):
      r.add_get(path, self._handle_player_api)
      r.add_post(path, self._handle_player_api)
    r.add_get("/panel_api.php", self._handle_panel_api)
    r.add_post("/panel_api.php", self._handle_panel_api)
    for path in ("/xmltv.php", "/epg.xml"):
      r.add_get(path, self._handle_xmltv_passthrough)
      r.add_post(path, self._handle_xmltv_passthrough)
    r.add_get("/get.php", self._m3u_handler("m3u_plus"))
    r.add_get("/playlist.m3u8", self._m3u_handler("m3u_plus"))
    r.add_get("/playlist.m3u", self._m3u_handler("m3u_plus"))
    r.add_get(
      r"/{kind:(?:movie|series|timeshift)}/{user}/{passwd}/{tail:.+}",
      self._handle_nonlive,
    )
    stream_pattern = r"{user}/{passwd}/{sid:\d+}{ext:(?:\.[A-Za-z0-9]+)?}"
    r.add_get(f"/live/{stream_pattern}", self._handle_stream_passthrough)
    r.add_get(f"/{stream_pattern}", self._handle_stream_passthrough)
    if self.logos_dir is not None:
      add_logo_routes(app, self.logos_dir)

  # ---------------------------------------------------------------------------
  # Helpers
  # ---------------------------------------------------------------------------
  @staticmethod
  async def _params(request: web.Request) -> dict[str, str]:
    """Merge query parameters with urlencoded POST form fields (query wins)."""
    params: dict[str, str] = {}
    if request.method == "POST" and request.can_read_body:
      ctype = request.content_type.lower()
      if ctype in ("", "application/x-www-form-urlencoded"):
        form = await request.post()
        for key, val in form.items():
          if isinstance(val, str):
            params.setdefault(key, val)
    for key, val in request.query.items():
      params[key] = val
    return params

  def _authenticate_account(self, user: str, passwd: str) -> UserAccount | None:
    matched: UserAccount | None = None
    for acct in self.current_accounts():
      if constant_time_credential_match(
        user, passwd, acct.xtream_username, acct.xtream_password
      ):
        matched = acct
    return matched

  def _verify_request_auth(
    self,
    request: web.Request,
    user: str,
    passwd: str,
    *,
    json_fail: bool = False,
    audit_success: bool = False,
  ) -> tuple[UserAccount | None, web.Response | None]:
    """Authorize caller, returning `(account, None)` or `(None, error_resp)`."""
    client_ip = self.resolve_client_ip(request)
    retry_after = self.login_limiter.check(client_ip)
    if retry_after > 0:
      emit_audit_event(
        outcome="fail",
        event="auth_throttled",
        surface="xtream",
        ip=client_ip,
      )
      hdrs = {"Retry-After": str(retry_after)}
      if json_fail:
        return None, json_response(
          {"user_info": {"auth": 0}, "error": "Too many failed attempts"},
          status=HTTPStatus.TOO_MANY_REQUESTS,
          headers=hdrs,
        )
      return None, bytes_response(
        b"Too Many Requests",
        "text/plain",
        status=HTTPStatus.TOO_MANY_REQUESTS,
        headers=hdrs,
      )
    acct = self._authenticate_account(user, passwd)
    if acct is None:
      if self.auth_configured:
        self.login_limiter.record_failure(client_ip)
        emit_audit_event(
          outcome="fail",
          event="auth_failed",
          surface="xtream",
          ip=client_ip,
        )
      if json_fail:
        return None, json_response({"user_info": {"auth": 0}})
      return None, self._unauthorized()
    self.login_limiter.record_success(client_ip)
    if audit_success:
      emit_audit_event(
        outcome="ok",
        event="auth_ok",
        surface="xtream",
        ip=client_ip,
        account_id=acct.account_id,
      )
    return acct, None

  def _resolve_advertised_host_port(
    self, headers: Mapping[str, str]
  ) -> tuple[str, int]:
    return resolve_advertised_host_port(
      headers,
      bind_host=self.bind_host,
      bound_port=self.bound_port,
      public_host=self.public_host,
      public_port=self.public_port,
      server_protocol=self.server_protocol,
    )

  def format_public_base_url(self, headers: Mapping[str, str]) -> str:
    """Return advertised scheme/host/port base URL for this Xtream server."""
    return format_advertised_base_url(
      headers,
      bind_host=self.bind_host,
      bound_port=self.bound_port,
      public_host=self.public_host,
      public_port=self.public_port,
      server_protocol=self.server_protocol,
    )

  def _build_self_xmltv_url(
    self,
    headers: Mapping[str, str],
    *,
    account: UserAccount,
    logo_bg: str = "",
  ) -> str:
    base = self.format_public_base_url(headers)
    user_q = quote(account.xtream_username, safe="")
    pw_q = quote(account.xtream_password, safe="")
    suffix = f"&logo_bg={logo_bg}" if logo_bg in {"dark", "light"} else ""
    return f"{base}/xmltv.php?username={user_q}&password={pw_q}{suffix}"

  def _upstream_settings(self) -> tuple[str, str]:
    if self._upstream_config_provider is not None:
      return self._upstream_config_provider()
    return self._upstream_server_url, self._upstream_stream_format

  def _resolve_upstream_stream_url(
    self,
    item: PassthroughStream,
    account: UserAccount,
    *,
    requested_ext: str = "",
  ) -> str:
    server_url, default_fmt = self._upstream_settings()
    ext = requested_ext.strip().lstrip(".").lower()
    fmt = ext if ext in {"ts", "m3u8"} else default_fmt
    if server_url and account.upstream_username and account.upstream_password:
      return build_upstream_stream_url(
        server_url,
        account.upstream_username,
        account.upstream_password,
        item.upstream_stream_id or item.stream_id,
        ext=fmt,
      )
    if item.upstream_url:
      return _rewrite_stream_extension(item.upstream_url, requested_ext)
    return ""

  def _resolve_upstream_xmltv_fallback(
    self,
    request: web.Request,
    snap: XtreamExportSnapshot,
    *,
    account: UserAccount | None = None,
  ) -> str:
    """Return upstream XMLTV fallback URL, blocking self-redirect loops."""
    adv_host, adv_port = self._resolve_advertised_host_port(request.headers)
    req_host_hdr = (request.headers.get("host") or "").strip()
    req_host = (
      (
        req_host_hdr.split("]", 1)[0].lstrip("[")
        if req_host_hdr.startswith("[")
        else req_host_hdr.rsplit(":", 1)[0]
      )
      .strip()
      .lower()
    )
    self_hosts: set[str] = {
      h
      for h in (
        adv_host.lower().strip("[]"),
        self.bind_host.lower().strip("[]"),
        req_host,
        self.public_host.lower().strip("[]") if self.public_host else "",
      )
      if h
    }
    if self.bind_host in {"0.0.0.0", "::", ""}:
      self_hosts.update({"127.0.0.1", "localhost", "::1"})
      detected = detect_device_ip()
      if detected:
        self_hosts.add(detected.lower().strip("[]"))

    self_ports: set[int] = {adv_port, self.bound_port}
    if self.public_port is not None:
      self_ports.add(self.public_port)

    server_url, _ = self._upstream_settings()
    per_acct_xmltv = (
      build_upstream_xmltv_url(
        server_url, account.upstream_username, account.upstream_password
      )
      if (
        server_url
        and account is not None
        and account.upstream_username
        and account.upstream_password
      )
      else ""
    )
    for cand in (per_acct_xmltv, snap.xmltv_url, self.store.fallback_xmltv_url):
      cleaned = cand.strip()
      if not cleaned:
        continue
      parsed = urlparse(cleaned)
      path = parsed.path.rstrip("/") or "/"
      c_host = (parsed.hostname or "").lower().strip("[]")
      c_port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
      if (
        path in {"/xmltv.php", "/epg.xml"}
        and c_host in self_hosts
        and c_port in self_ports
      ):
        continue
      return cleaned
    return ""

  @staticmethod
  def _snapshot_matches_account(
    snap: XtreamExportSnapshot,
    account: UserAccount,
    accounts: Sequence[UserAccount],
  ) -> bool:
    return len(accounts) <= 1 or bool(
      snap.account_username
      and account.upstream_username
      and snap.account_username == account.upstream_username
    )

  async def _resolve_upstream_account_info(
    self, account: UserAccount
  ) -> XtreamAccountInfo | None:
    if self._upstream_account_provider is None:
      return None
    return await self._upstream_account_provider(account)

  def _build_user_and_server_info(
    self,
    snap: XtreamExportSnapshot,
    headers: Mapping[str, str],
    *,
    account: UserAccount,
    upstream_info: XtreamAccountInfo | None = None,
  ) -> tuple[dict[str, Any], dict[str, Any]]:
    now_epoch = int(time.time())
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    adv_host, adv_port = self._resolve_advertised_host_port(headers)

    if upstream_info is not None:
      status = upstream_info.status or "Active"
      exp_date = upstream_info.exp_date
      is_trial = "1" if upstream_info.is_trial else "0"
      active_cons = str(upstream_info.active_connections)
      max_cons = str(upstream_info.max_connections)
      allowed_formats = list(upstream_info.allowed_output_formats) or list(
        snap.allowed_output_formats
      )
    elif self._snapshot_matches_account(snap, account, self.current_accounts()):
      status = "Active"
      exp_date = snap.exp_date
      is_trial = snap.is_trial
      active_cons = "0"
      max_cons = snap.max_connections
      allowed_formats = list(snap.allowed_output_formats)
    else:
      status = "Active"
      exp_date = None
      is_trial = "0"
      active_cons = "0"
      max_cons = "1"
      allowed_formats = list(snap.allowed_output_formats)

    user_info: dict[str, Any] = {
      "username": account.xtream_username,
      "password": account.xtream_password,
      "message": f"{snap.provider} ({snap.market}) [{snap.lineup_id}]",
      "auth": 1,
      "status": status,
      "exp_date": exp_date,
      "is_trial": is_trial,
      "active_cons": active_cons,
      "created_at": str(self._created_at),
      "max_connections": max_cons,
      "allowed_output_formats": allowed_formats,
    }
    server_info: dict[str, Any] = {
      "url": adv_host,
      "port": str(adv_port),
      "https_port": str(adv_port if self.server_protocol == "https" else 443),
      "server_protocol": self.server_protocol,
      "rtmp_port": "0",
      "timezone": snap.timezone,
      "timestamp_now": now_epoch,
      "time_now": now_iso,
      "process": True,
      "xmltv_url": self._build_self_xmltv_url(headers, account=account),
    }
    return user_info, server_info

  @staticmethod
  def _unauthorized() -> web.Response:
    return bytes_response(
      b"Unauthorized", "text/plain", status=HTTPStatus.UNAUTHORIZED
    )

  # ---------------------------------------------------------------------------
  # Handlers
  # ---------------------------------------------------------------------------
  async def _handle_health(self, _request: web.Request) -> web.StreamResponse:
    snap = await self.store.async_get_snapshot()
    return json_response(
      {
        "status": "ok",
        "category_count": len(snap.categories),
        "channel_count": len(snap.streams),
      }
    )

  async def _handle_player_api(
    self, request: web.Request
  ) -> web.StreamResponse:
    params = await self._params(request)
    action = params.get("action", "").strip().lower()
    acct, denied = self._verify_request_auth(
      request,
      params.get("username", ""),
      params.get("password", ""),
      json_fail=True,
      audit_success=not action,
    )
    if denied is not None:
      return denied
    assert acct is not None

    lkey = self.store.resolve_lineup_key(acct.lineup_id)
    snap = await self.store.async_get_snapshot(lineup_key=lkey)

    if action == "get_live_categories":
      return json_response([c.to_dict() for c in snap.categories])

    if action == "get_live_streams":
      cat_filter = params.get("category_id", "").strip()
      base = self.format_public_base_url(request.headers)
      logo_theme = _resolve_request_logo_theme(params, acct)
      prefix_chno = _resolve_request_prefix_channel_numbers(params, acct)
      body_bytes = snap.get_live_streams_json_bytes(
        cat_filter,
        base_url=base,
        logo_theme=logo_theme,
        prefix_channel_numbers=prefix_chno,
      )
      return bytes_response(body_bytes, "application/json; charset=utf-8")

    if action in {
      "get_vod_categories",
      "get_series_categories",
      "get_vod_streams",
      "get_series",
    }:
      return json_response([])
    if action == "get_vod_info":
      return json_response({"info": {}, "movie_data": {}})
    if action == "get_series_info":
      return json_response({"seasons": [], "info": {}, "episodes": {}})
    if action in {"get_short_epg", "get_simple_data_table"}:
      raw_sid = params.get("stream_id", "").strip()
      if raw_sid.isdigit() and self.epg_short_provider is not None:
        sid = int(raw_sid)
        item = snap.stream_by_id.get(sid) or snap.stream_by_num.get(sid)
        if item is not None:
          default_limit = 12 if action == "get_short_epg" else 50
          raw_limit = params.get("limit", "").strip()
          try:
            parsed_limit = int(raw_limit)
          except ValueError:
            limit = default_limit
          else:
            limit = max(1, min(200, parsed_limit))
          listings = await self.epg_short_provider(
            item.num,
            item.epg_channel_id,
            item.language,
            limit,
            item.channel_id,
          )
          return json_response({"epg_listings": listings})
      return json_response({"epg_listings": []})

    upstream_info = await self._resolve_upstream_account_info(acct)
    user_info, server_info = self._build_user_and_server_info(
      snap, request.headers, account=acct, upstream_info=upstream_info
    )
    return json_response({"user_info": user_info, "server_info": server_info})

  async def _handle_panel_api(self, request: web.Request) -> web.StreamResponse:
    params = await self._params(request)
    acct, denied = self._verify_request_auth(
      request,
      params.get("username", ""),
      params.get("password", ""),
      json_fail=True,
      audit_success=not params.get("action", "").strip(),
    )
    if denied is not None:
      return denied
    assert acct is not None

    lkey = self.store.resolve_lineup_key(acct.lineup_id)
    snap = await self.store.async_get_snapshot(lineup_key=lkey)
    base = self.format_public_base_url(request.headers)
    logo_theme = _resolve_request_logo_theme(params, acct)
    prefix_chno = _resolve_request_prefix_channel_numbers(params, acct)
    upstream_info = await self._resolve_upstream_account_info(acct)
    user_info, server_info = self._build_user_and_server_info(
      snap, request.headers, account=acct, upstream_info=upstream_info
    )
    return json_response(
      {
        "user_info": user_info,
        "server_info": server_info,
        "categories": {"live": [c.to_dict() for c in snap.categories]},
        "available_channels": {
          str(s.num): s.to_player_api_dict(
            base_url=base,
            logo_theme=logo_theme,
            prefix_channel_numbers=prefix_chno,
          )
          for s in snap.streams
        },
      }
    )

  async def _handle_xmltv_passthrough(
    self, request: web.Request
  ) -> web.StreamResponse:
    params = await self._params(request)
    acct, denied = self._verify_request_auth(
      request, params.get("username", ""), params.get("password", "")
    )
    if denied is not None:
      return denied
    assert acct is not None

    lkey = self.store.resolve_lineup_key(acct.lineup_id)
    if self.epg_xmltv_chunks_provider is not None:
      base = self.format_public_base_url(request.headers)
      logo_theme = _resolve_request_logo_theme(params, acct)
      chunk_iter = await self.epg_xmltv_chunks_provider(lkey, base, logo_theme)
      if chunk_iter is not None:
        close_iter = getattr(chunk_iter, "close", None)
        try:
          if request.method == "HEAD":
            return web.Response(
              status=HTTPStatus.OK,
              headers={"Content-Type": "application/xml; charset=utf-8"},
            )
          resp = web.StreamResponse(
            status=HTTPStatus.OK,
            headers={"Content-Type": "application/xml; charset=utf-8"},
          )
          await resp.prepare(request)
          while True:
            chunk = await asyncio.to_thread(next, chunk_iter, None)
            if chunk is None:
              break
            if chunk:
              await resp.write(chunk)
          await resp.write_eof()
          return resp
        finally:
          if callable(close_iter):
            await asyncio.to_thread(close_iter)

    snap = await self.store.async_get_snapshot(lineup_key=lkey)
    fallback_url = self._resolve_upstream_xmltv_fallback(
      request, snap, account=acct
    )
    if not fallback_url:
      return json_response(
        {"error": "No upstream XMLTV passthrough URL configured."},
        status=HTTPStatus.NOT_FOUND,
      )
    logger.debug("Passthrough redirect /xmltv.php -> upstream XMLTV")
    return redirect_response(fallback_url)

  async def _handle_nonlive(self, request: web.Request) -> web.StreamResponse:
    _acct, denied = self._verify_request_auth(
      request, request.match_info["user"], request.match_info["passwd"]
    )
    if denied is not None:
      return denied
    return bytes_response(
      b"Not found", "text/plain", status=HTTPStatus.NOT_FOUND
    )

  async def _handle_stream_passthrough(
    self, request: web.Request
  ) -> web.StreamResponse:
    info = request.match_info
    acct, denied = self._verify_request_auth(
      request, info["user"], info["passwd"]
    )
    if denied is not None:
      return denied
    assert acct is not None

    stream_key = int(info["sid"])
    lkey = self.store.resolve_lineup_key(acct.lineup_id)
    snap = await self.store.async_get_snapshot(lineup_key=lkey)
    item = snap.stream_by_id.get(stream_key) or snap.stream_by_num.get(
      stream_key
    )
    target_url = (
      self._resolve_upstream_stream_url(
        item, acct, requested_ext=info["ext"].lstrip(".")
      )
      if item is not None
      else ""
    )
    if not target_url:
      return bytes_response(
        b"Stream not found", "text/plain", status=HTTPStatus.NOT_FOUND
      )

    if request.method != "HEAD" and item is not None:
      if self._tuner_usage is not None:
        server_url, _fmt = self._upstream_settings()
        ckey = client_key_for(
          self.resolve_client_ip(request),
          request.headers.get("User-Agent", ""),
          salt=self._client_key_salt,
        )
        try:
          self._tuner_usage.record_xtream_redirect(
            server_url,
            acct,
            client_key=ckey,
          )
        except OSError as exc:
          logger.warning("Failed recording Xtream redirect claim: %s", exc)
      if self._on_redirect is not None:
        label = format_xtream_channel_name(
          item.name,
          default_channel_number(item.num, item.channel_number),
          prefix=True,
        )
        try:
          self._on_redirect(acct.account_id, label)
        except Exception as exc:
          logger.debug("Redirect callback failed: %s", exc)

    logger.debug("Passthrough redirect stream %s -> upstream", stream_key)
    return redirect_response(target_url)

  def _m3u_handler(self, default_type: str) -> _Handler:
    async def _handler(request: web.Request) -> web.StreamResponse:
      return await self._handle_get_m3u(request, default_type=default_type)

    return _handler

  @staticmethod
  def _render_extinf_plus(
    stream: PassthroughStream,
    *,
    base_url: str = "",
    logo_theme: LogoTheme = "dark",
    prefix_channel_numbers: bool = True,
    category_name_override: str | None = None,
  ) -> str:
    display_name = format_xtream_channel_name(
      stream.name, stream.channel_number, prefix=prefix_channel_numbers
    )
    return _build_extinf_plus(
      num=stream.num,
      channel_number=stream.channel_number,
      epg_channel_id=stream.epg_channel_id,
      name=display_name,
      gracenote_station_id=stream.gracenote_station_id,
      stream_icon=stream.icon_for_theme(logo_theme, base_url),
      category_name=(
        category_name_override
        if category_name_override is not None
        else stream.category_name
      ),
      language=stream.language,
    )

  async def _handle_get_m3u(
    self, request: web.Request, *, default_type: str
  ) -> web.StreamResponse:
    params = await self._params(request)
    user = params.get("username", "")
    passwd = params.get("password", "")
    acct, denied = self._verify_request_auth(request, user, passwd)
    if denied is not None:
      return denied
    assert acct is not None

    lkey = self.store.resolve_lineup_key(acct.lineup_id)
    snap = await self.store.async_get_snapshot(lineup_key=lkey)
    raw_type = params.get("type", default_type).strip().lower()
    is_plus = raw_type in {
      "m3u_plus",
      "m3u8",
      "m3u_plus_ts",
      "m3u_plus_hls",
      "m3u_plus_m3u8",
      "",
    }

    raw_out = params.get("output", "").strip().lower()
    if not raw_out:
      raw_out = (
        "m3u8"
        if (raw_type.endswith(("_hls", "_m3u8")) or raw_type == "m3u8")
        else "ts"
      )
    ext = "m3u8" if raw_out in {"hls", "m3u8"} else "ts"

    raw_cats = params.get("category_id", "").strip()
    allowed_cats = (
      {c.strip() for c in raw_cats.split(",") if c.strip()}
      if raw_cats
      else set()
    )
    all_cat_name = next(
      (
        c.category_name
        for c in snap.categories
        if snap.all_category_id and c.category_id == snap.all_category_id
      ),
      "All",
    )
    show_all_group = bool(
      snap.all_category_id and allowed_cats == {snap.all_category_id}
    )

    base = self.format_public_base_url(request.headers)
    logo_theme = _resolve_request_logo_theme(params, acct)
    prefix_chno = _resolve_request_prefix_channel_numbers(params, acct)
    raw_logo_bg = params.get("logo_bg", "").strip().lower()
    epg_url = self._build_self_xmltv_url(
      request.headers, account=acct, logo_bg=raw_logo_bg
    )
    user_q = quote(acct.xtream_username, safe="")
    passwd_q = quote(acct.xtream_password, safe="")

    if is_plus:
      playlist_title = sanitize_single_line_text(
        f"{snap.provider} ({snap.market}) [{snap.lineup_id}]"
      )
      lines = [
        f'#EXTM3U url-tvg="{_escape_m3u_attr(epg_url)}" x-tvg-url="{_escape_m3u_attr(epg_url)}"',
        f"#PLAYLIST:{playlist_title}",
      ]
    else:
      lines = ["#EXTM3U"]

    for s in snap.streams:
      if allowed_cats:
        if not (allowed_cats & s.category_id_set):
          continue
      elif s.is_duplicate:
        continue
      stream_url = f"{base}/live/{user_q}/{passwd_q}/{s.stream_id}.{ext}"
      if is_plus:
        cat_label = all_cat_name if show_all_group else s.category_name
        lines.append(
          self._render_extinf_plus(
            s,
            base_url=base,
            logo_theme=logo_theme,
            prefix_channel_numbers=prefix_chno,
            category_name_override=cat_label,
          )
        )
      else:
        display_name = format_xtream_channel_name(
          s.name, s.channel_number, prefix=prefix_chno
        )
        safe_name = sanitize_single_line_text(display_name)
        lines.append(f"#EXTINF:-1,{safe_name}")
      lines.append(stream_url)

    filename = "playlist.m3u8" if is_plus else "playlist.m3u"
    return bytes_response(
      ("\n".join(lines) + "\n").encode("utf-8"),
      "audio/x-mpegurl; charset=utf-8",
      headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )

"""Async Xtream `player_api.php` client, loader, and catalog cache."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import aiohttp

from bellhop.common.accounts import UserAccount
from bellhop.common.accounts import (
  normalize_exp_date as normalize_exp_date,
)
from bellhop.common.http_utils import (
  ClientSessionFactory,
  default_session_factory,
  extract_explicit_private_origins,
  open_upstream_url,
  redact_url_secrets,
)
from bellhop.common.text_utils import opt_int
from bellhop.common.tuner_usage import UpstreamTunerFetcher, UpstreamTunerInfo
from bellhop.config import AppConfig, XtreamConfig

logger = logging.getLogger(__name__)

DEFAULT_USER_AGENT = "Bellhop/0.1 (VLC/3.0.20 LibVLC/3.0.20)"
DEFAULT_ACCOUNT_INFO_TIMEOUT_SEC = 10.0

_QUERY_USER_RE = re.compile(r"([?&]username=)[^&\s'\"\\]+", re.IGNORECASE)


def _redact_xtream_error(exc: Exception, *, secret: str) -> str:
  text = redact_url_secrets(str(exc), secret=secret)
  return _QUERY_USER_RE.sub(r"\1***", text)


@dataclass(slots=True)
class XtreamAccountInfo:
  """Xtream Codes account & server metadata returned by `player_api.php`."""

  username: str
  status: str = "Unknown"
  exp_date: str | None = None
  is_trial: bool = False
  active_connections: int = 0
  max_connections: int = 1
  allowed_output_formats: list[str] = field(
    default_factory=lambda: ["ts", "m3u8"]
  )
  server_protocol: str = "http"
  server_port: str | None = None
  timezone: str | None = None

  @classmethod
  def from_api_payload(cls, data: Mapping[str, Any]) -> XtreamAccountInfo:
    user_raw = data.get("user_info")
    server_raw = data.get("server_info")
    user: Mapping[str, Any] = user_raw if isinstance(user_raw, Mapping) else {}
    server: Mapping[str, Any] = (
      server_raw if isinstance(server_raw, Mapping) else {}
    )

    formats_raw = user.get("allowed_output_formats") or ["ts", "m3u8"]
    if isinstance(formats_raw, str):
      formats = [f.strip() for f in formats_raw.split(",") if f.strip()]
    elif isinstance(formats_raw, list):
      formats = [str(f).strip() for f in formats_raw if str(f).strip()]
    else:
      formats = ["ts", "m3u8"]

    active_cons = opt_int(user.get("active_cons"))
    max_cons = opt_int(user.get("max_connections"))
    port_val = server.get("port")

    return cls(
      username=str(user.get("username", "")),
      status=str(user.get("status", "Unknown")),
      exp_date=normalize_exp_date(user.get("exp_date")),
      is_trial=str(user.get("is_trial", "0")) == "1",
      active_connections=0 if active_cons is None else active_cons,
      max_connections=max(1, 1 if max_cons is None else max_cons),
      allowed_output_formats=formats,
      server_protocol=str(server.get("server_protocol", "http")),
      server_port=str(port_val)
      if port_val is not None and str(port_val)
      else None,
      timezone=str(server["timezone"]) if server.get("timezone") else None,
    )

  @classmethod
  def from_dict(cls, acc_d: Mapping[str, Any]) -> XtreamAccountInfo:
    """Parse an `XtreamAccountInfo` from a cached catalog snapshot dict."""
    raw_port = acc_d.get("server_port")
    raw_tz = acc_d.get("timezone")
    return cls(
      username=str(acc_d.get("username", "local_json")),
      status=str(acc_d.get("status", "Active")),
      exp_date=normalize_exp_date(acc_d.get("exp_date")),
      is_trial=bool(acc_d.get("is_trial", False)),
      active_connections=int(acc_d.get("active_connections", 0)),
      max_connections=max(1, int(acc_d.get("max_connections", 1))),
      allowed_output_formats=list(
        acc_d.get("allowed_output_formats") or ["ts", "m3u8"]
      ),
      server_protocol=str(acc_d.get("server_protocol", "http")),
      server_port=str(raw_port) if raw_port is not None else None,
      timezone=str(raw_tz) if raw_tz is not None else None,
    )

  @classmethod
  def from_catalog_payload(
    cls, data: Mapping[str, Any]
  ) -> XtreamAccountInfo | None:
    """Parse an `XtreamAccountInfo` from any persisted catalog dict shape."""
    if "user_info" in data or "server_info" in data:
      return cls.from_api_payload(data)
    acc_payload = data.get("account_payload")
    if isinstance(acc_payload, Mapping):
      return cls.from_api_payload(acc_payload)
    acc_raw = data.get("account")
    if isinstance(acc_raw, Mapping):
      return cls.from_dict(acc_raw)
    return None


def account_info_to_upstream_tuner(
  info: XtreamAccountInfo,
  *,
  fetched_at: float,
) -> UpstreamTunerInfo:
  """Convert `XtreamAccountInfo` into a secret-free `UpstreamTunerInfo`."""
  return UpstreamTunerInfo(
    status=info.status or "Active",
    exp_date=info.exp_date,
    is_trial=info.is_trial,
    active_connections=max(0, int(info.active_connections)),
    max_connections=max(1, int(info.max_connections)),
    allowed_output_formats=tuple(info.allowed_output_formats) or ("ts", "m3u8"),
    fetched_at=fetched_at,
  )


def upstream_tuner_to_account_info(
  username: str,
  info: UpstreamTunerInfo,
  *,
  active_connections: int | None = None,
) -> XtreamAccountInfo:
  """Convert cached `UpstreamTunerInfo` back to `XtreamAccountInfo`."""
  active = (
    info.active_connections
    if active_connections is None
    else active_connections
  )
  return XtreamAccountInfo(
    username=username,
    status=info.status,
    exp_date=info.exp_date,
    is_trial=info.is_trial,
    active_connections=max(0, int(active)),
    max_connections=max(1, int(info.max_connections)),
    allowed_output_formats=list(info.allowed_output_formats),
  )


def make_upstream_tuner_fetcher(
  *,
  timeout_sec: float = DEFAULT_ACCOUNT_INFO_TIMEOUT_SEC,
  session_factory: ClientSessionFactory | None = None,
  warn_on_error: bool = False,
  max_attempts: int = 2,
  retry_delay_sec: float = 0.35,
) -> UpstreamTunerFetcher:
  """Create an async `UpstreamTunerFetcher` backed by `player_api.php`."""
  attempts = max(1, int(max_attempts))
  delay = max(0.0, float(retry_delay_sec))

  async def _fetch(
    server_url: str, account: UserAccount
  ) -> UpstreamTunerInfo | None:
    if (
      not server_url
      or not account.upstream_username
      or not account.upstream_password
    ):
      return None
    last_exc: XtreamError | None = None
    for attempt in range(attempts):
      try:
        info = await fetch_upstream_account_info_by_url(
          server_url,
          account.upstream_username,
          account.upstream_password,
          timeout_sec=timeout_sec,
          session_factory=session_factory,
        )
        return account_info_to_upstream_tuner(info, fetched_at=0.0)
      except XtreamAuthError:
        logger.debug(
          "Upstream Xtream authentication failed for account %s.",
          account.account_id,
        )
        return UpstreamTunerInfo(
          status="Invalid",
          exp_date=None,
          is_trial=False,
          active_connections=0,
          max_connections=1,
          fetched_at=0.0,
        )
      except XtreamError as exc:
        last_exc = exc
        if attempt + 1 < attempts and delay > 0.0:
          await asyncio.sleep(delay)

    msg = redact_url_secrets(
      str(last_exc or ""), secret=account.upstream_password
    )
    if warn_on_error:
      logger.warning(
        "Upstream Xtream status lookup failed for account %s: %s",
        account.account_id,
        msg,
      )
    else:
      logger.debug(
        "Upstream Xtream account lookup failed for account %s: %s",
        account.account_id,
        msg,
      )
    return None

  return _fetch


@dataclass(slots=True)
class XtreamStream:
  """A single live stream entry from an upstream Xtream JSON catalog."""

  stream_id: int
  name: str
  category_id: str = ""
  category_name: str = ""
  num: int = 0
  stream_type: str = "live"
  stream_icon: str = ""
  epg_channel_id: str = ""
  tv_archive: bool = False
  direct_source: str = ""

  @classmethod
  def from_dict(
    cls,
    raw: Mapping[str, Any],
    categories_by_id: Mapping[str, str] | None = None,
  ) -> XtreamStream:
    cat_id = str(raw.get("category_id") or "")
    cat_name = str(raw.get("category_name") or "")
    if not cat_name and categories_by_id and cat_id in categories_by_id:
      cat_name = categories_by_id[cat_id]

    stream_id_raw = raw.get("stream_id") or raw.get("id") or 0
    num_raw = raw.get("num") or 0

    return cls(
      stream_id=int(stream_id_raw),
      name=str(raw.get("name") or "").strip(),
      category_id=cat_id,
      category_name=cat_name.strip(),
      num=int(num_raw) if str(num_raw).isdigit() else 0,
      stream_type=str(raw.get("stream_type") or "live"),
      stream_icon=str(raw.get("stream_icon") or "").strip(),
      epg_channel_id=str(raw.get("epg_channel_id") or "").strip(),
      tv_archive=str(raw.get("tv_archive") or "0") == "1",
      direct_source=str(raw.get("direct_source") or "").strip(),
    )

  def build_url(
    self,
    server_url: str,
    username: str,
    password: str,
    stream_format: str = "ts",
  ) -> str:
    """Construct the playback URL for this Xtream live stream."""
    if self.direct_source and not server_url:
      return self.direct_source
    base = server_url.strip().rstrip("/")
    if base and not base.startswith(("http://", "https://")):
      base = f"http://{base}"
    ext = stream_format.lstrip(".")
    return f"{base}/live/{username}/{password}/{self.stream_id}.{ext}"


class XtreamError(RuntimeError):
  """Raised when Xtream Codes API authentication or fetching fails."""


class XtreamAuthError(XtreamError):
  """Raised when upstream `player_api.php` explicitly rejects credentials."""


@dataclass(slots=True)
class XtreamCatalog:
  """Complete Xtream live TV catalog (account info, categories, and streams)."""

  account: XtreamAccountInfo
  categories: dict[str, str]
  streams: list[XtreamStream]
  from_cache: bool = False


def _candidate_base_urls(raw_url: str) -> list[str]:
  cleaned = raw_url.strip().rstrip("/")
  if cleaned.startswith(("http://", "https://")):
    return [cleaned]
  return [f"http://{cleaned}", f"https://{cleaned}"]


async def _negotiate_xtream_handshake(
  client: aiohttp.ClientSession,
  candidates: Sequence[str],
  base_params: Mapping[str, str],
  xt: XtreamConfig,
  *,
  mutate_server_url: bool = True,
) -> tuple[str, dict[str, Any]]:
  """Authenticate with candidate Xtream URLs; return `(base_url, payload)`."""
  base_url = candidates[0]
  account_payload: Any = None
  last_exc: Exception | None = None
  allowed_origins = extract_explicit_private_origins(candidates)
  query = urlencode(base_params)
  for cand_base in candidates:
    try:
      async with open_upstream_url(
        client,
        f"{cand_base}/player_api.php?{query}",
        allowed_private_origins=allowed_origins,
      ) as resp:
        resp.raise_for_status()
        account_payload = await resp.json(content_type=None)
        base_url = str(resp.url.origin())
        if mutate_server_url:
          xt.server_url = base_url
        break
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
      last_exc = exc

  if account_payload is None:
    if isinstance(last_exc, aiohttp.ClientResponseError):
      raise XtreamError(
        f"Xtream API HTTP {last_exc.status} error from {base_url}"
      ) from last_exc
    raise XtreamError(
      f"Network error contacting Xtream server {xt.server_url}: "
      f"{_redact_xtream_error(last_exc or Exception('unknown'), secret=base_params.get('password', ''))}"
    ) from last_exc

  if not isinstance(account_payload, dict):
    raise XtreamError("Unexpected non-JSON-object response from player_api.php")

  user_info = account_payload.get("user_info") or {}
  if str(user_info.get("auth", "1")) == "0":
    raise XtreamAuthError(
      "Xtream authentication failed (invalid username or password)."
    )
  return base_url, account_payload


async def fetch_xtream_account_info(
  config: AppConfig,
  *,
  account: UserAccount | None = None,
  client: aiohttp.ClientSession | None = None,
) -> XtreamAccountInfo:
  """Verify live `player_api.php` account status without using a tuner slot."""
  xt = config.xtream
  acct = account or config.pipeline_account
  if (
    not xt.server_url
    or acct is None
    or not acct.upstream_username
    or not acct.upstream_password
  ):
    raise XtreamError(
      "Missing upstream Xtream credentials. Configure `upstream_xtream.server_url` "
      "in config.yaml and an account in credentials.yaml."
    )

  return await fetch_upstream_account_info_by_url(
    xt.server_url,
    acct.upstream_username,
    acct.upstream_password,
    timeout_sec=min(xt.request_timeout_sec, 15.0),
    client=client,
  )


async def fetch_upstream_account_info_by_url(
  server_url: str,
  username: str,
  password: str,
  *,
  timeout_sec: float = DEFAULT_ACCOUNT_INFO_TIMEOUT_SEC,
  client: aiohttp.ClientSession | None = None,
  session_factory: ClientSessionFactory | None = None,
) -> XtreamAccountInfo:
  """Fetch upstream `player_api.php` account info using explicit credentials."""
  cleaned_url = server_url.strip()
  if not cleaned_url or not username or not password:
    raise XtreamError("Missing upstream Xtream server URL or credentials.")

  local_xt = XtreamConfig(
    server_url=cleaned_url, request_timeout_sec=timeout_sec
  )
  candidates = _candidate_base_urls(cleaned_url)
  base_params = {"username": username, "password": password}
  owns_client = client is None
  if owns_client:
    factory = session_factory or default_session_factory
    client = factory(
      timeout=aiohttp.ClientTimeout(
        total=timeout_sec,
        connect=min(3.0, timeout_sec),
      ),
      headers={"User-Agent": DEFAULT_USER_AGENT},
    )

  assert client is not None
  try:
    _base_url, account_payload = await _negotiate_xtream_handshake(
      client, candidates, base_params, local_xt, mutate_server_url=False
    )
    return XtreamAccountInfo.from_api_payload(account_payload)
  finally:
    if owns_client:
      await client.close()


async def validate_upstream_credentials(
  server_url: str,
  username: str,
  password: str,
  *,
  timeout_sec: float = DEFAULT_ACCOUNT_INFO_TIMEOUT_SEC,
  session_factory: ClientSessionFactory | None = None,
) -> tuple[bool, UpstreamTunerInfo | None, str]:
  """Validate candidate upstream credentials via `player_api.php`.

  Returns:
    `(ok, info, message)` where `info` has `status="Invalid"` when the server
    explicitly returns `auth=0`, or `None` on network/HTTP errors.
  """
  now = time.time()
  try:
    acct_info = await fetch_upstream_account_info_by_url(
      server_url,
      username,
      password,
      timeout_sec=timeout_sec,
      session_factory=session_factory,
    )
  except XtreamAuthError:
    return (
      False,
      UpstreamTunerInfo(
        status="Invalid",
        exp_date=None,
        is_trial=False,
        active_connections=0,
        max_connections=1,
        fetched_at=now,
      ),
      "Upstream authentication failed (invalid username or password).",
    )
  except XtreamError as exc:
    return False, None, redact_url_secrets(str(exc), secret=password)
  return True, account_info_to_upstream_tuner(acct_info, fetched_at=now), ""


async def fetch_xtream_catalog(
  config: AppConfig,
  *,
  account: UserAccount | None = None,
  force_refresh: bool = False,
  client: aiohttp.ClientSession | None = None,
) -> XtreamCatalog:
  """Fetch live categories and streams from upstream Xtream Codes API."""
  _ = force_refresh
  xt = config.xtream
  acct = account or config.pipeline_account
  if (
    not xt.server_url
    or acct is None
    or not acct.upstream_username
    or not acct.upstream_password
  ):
    raise XtreamError(
      "Missing upstream Xtream credentials. Configure `upstream_xtream.server_url` "
      "in config.yaml and an account in credentials.yaml (or set paths.seed_json)."
    )

  candidates = _candidate_base_urls(xt.server_url)
  base_url = candidates[0]
  base_params = {
    "username": acct.upstream_username,
    "password": acct.upstream_password,
  }

  owns_client = client is None
  if owns_client:
    client = default_session_factory(
      timeout=aiohttp.ClientTimeout(total=xt.request_timeout_sec),
      headers={"User-Agent": DEFAULT_USER_AGENT},
    )

  assert client is not None
  try:
    base_url, account_payload = await _negotiate_xtream_handshake(
      client, candidates, base_params, xt
    )
    api_url = f"{base_url}/player_api.php"
    allowed_origins = extract_explicit_private_origins([*candidates, base_url])

    account_info = XtreamAccountInfo.from_api_payload(account_payload)
    account_inactive = account_info.status.strip().lower() not in {
      "active",
      "unknown",
      "",
    }

    # 2. Fetch live categories.
    cat_q = urlencode({**base_params, "action": "get_live_categories"})
    async with open_upstream_url(
      client, f"{api_url}?{cat_q}", allowed_private_origins=allowed_origins
    ) as cat_resp:
      cat_resp.raise_for_status()
      cat_raw = await cat_resp.json(content_type=None)
    categories: dict[str, str] = {}
    if isinstance(cat_raw, list):
      for entry in cat_raw:
        if isinstance(entry, dict) and entry.get("category_id") is not None:
          categories[str(entry["category_id"])] = str(
            entry.get("category_name") or ""
          ).strip()

    # 3. Fetch live streams.
    streams_q = urlencode({**base_params, "action": "get_live_streams"})
    async with open_upstream_url(
      client, f"{api_url}?{streams_q}", allowed_private_origins=allowed_origins
    ) as streams_resp:
      streams_resp.raise_for_status()
      streams_raw = await streams_resp.json(content_type=None)
    if not isinstance(streams_raw, list):
      if account_inactive:
        raise XtreamError(
          f"Xtream account is not active (status={account_info.status!r}) and returned no stream list."
        )
      raise XtreamError(
        "Unexpected response for action=get_live_streams (expected JSON list)."
      )

    streams: list[XtreamStream] = []
    for item in streams_raw:
      if not isinstance(item, dict):
        continue
      stream = XtreamStream.from_dict(item, categories_by_id=categories)
      if stream.stream_id and stream.name:
        streams.append(stream)

    if account_inactive and not streams:
      raise XtreamError(
        f"Xtream account is not active (status={account_info.status!r}) and returned 0 streams."
      )

    return XtreamCatalog(
      account=account_info,
      categories=categories,
      streams=streams,
      from_cache=False,
    )
  except aiohttp.ClientResponseError as exc:
    raise XtreamError(
      f"Xtream API HTTP {exc.status} error from {base_url}"
    ) from exc
  except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
    raise XtreamError(
      f"Network error contacting Xtream server {base_url}: "
      f"{_redact_xtream_error(exc, secret=acct.upstream_password)}"
    ) from exc
  except ValueError as exc:
    raise XtreamError(
      f"Invalid JSON returned by Xtream server {base_url}: "
      f"{_redact_xtream_error(exc, secret=acct.upstream_password)}"
    ) from exc
  finally:
    if owns_client:
      await client.close()


def load_catalog_from_data(
  data: Any, *, source_name: str = "<memory>"
) -> XtreamCatalog:
  """Parse an Xtream catalog from an in-memory JSON-decoded object or list."""
  categories: dict[str, str] = {}
  account = XtreamAccountInfo(
    username="local_json", status="Active", max_connections=2
  )
  raw_streams: list[Any] = []

  if isinstance(data, list):
    raw_streams = data
  elif isinstance(data, dict):
    parsed_acct = XtreamAccountInfo.from_catalog_payload(data)
    if parsed_acct is not None:
      account = parsed_acct

    raw_cats = data.get("live_categories") or data.get("categories") or {}
    if isinstance(raw_cats, dict) and isinstance(raw_cats.get("live"), list):
      raw_cats = raw_cats["live"]
    if isinstance(raw_cats, dict):
      categories = {str(k): str(v) for k, v in raw_cats.items()}
    elif isinstance(raw_cats, list):
      for entry in raw_cats:
        if isinstance(entry, dict) and entry.get("category_id") is not None:
          categories[str(entry["category_id"])] = str(
            entry.get("category_name") or ""
          ).strip()

    raw_streams = (
      data.get("streams")
      or data.get("live_streams")
      or data.get("available_channels")
      or []
    )
    if isinstance(raw_streams, dict):
      raw_streams = list(raw_streams.values())
  else:
    raise XtreamError(f"Unsupported JSON format in {source_name}")

  streams: list[XtreamStream] = []
  for item in raw_streams:
    if isinstance(item, dict):
      stream = XtreamStream.from_dict(item, categories_by_id=categories)
      if stream.stream_id and stream.name:
        streams.append(stream)

  return XtreamCatalog(
    account=account,
    categories=categories,
    streams=streams,
    from_cache=True,
  )


def load_catalog_from_json(json_path: Path) -> XtreamCatalog:
  """Load an Xtream JSON playlist from a local file."""
  with json_path.open("r", encoding="utf-8") as fh:
    data = json.load(fh)
  return load_catalog_from_data(data, source_name=str(json_path))

"""Shared pytest setup, deterministic clock fixture, and opt-in hooks."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from bellhop.common.accounts import LogoTheme, UserAccount, hash_web_password
from bellhop.common.file_utils import write_private_text
from bellhop.pipeline.lineup_loader import compute_raw_sd_digest
from bellhop.pipeline.lineup_retriever import (
  LINEUP_SNAPSHOT_SCHEMA_VERSION,
  GracenoteLineupId,
  snapshot_path_for,
)

if TYPE_CHECKING:
  from bellhop.pipeline.matching.engine import ThreeBandMatcher

# Precompute a single valid scrypt hash for shared hermetic fixtures.
TEST_WEB_PASSWORD: str = "test_web_password"
TEST_PASSWORD_HASH: str = hash_web_password(TEST_WEB_PASSWORD)


def make_test_account(
  *,
  account_id: str = "admin",
  email: str = "admin@example.com",
  web_password: str | None = None,
  web_password_hash: str | None = None,
  xtream_username: str = "xtuser01",
  xtream_password: str = "xtpass01",
  upstream_username: str = "up_user",
  upstream_password: str = "up_pass",
  pipeline: bool = False,
  lineup_id: str | None = None,
  logo_theme: LogoTheme | None = None,
  prefix_channel_numbers: bool | None = None,
) -> UserAccount:
  """Construct a validated `UserAccount` fixture with fast cached hashing."""
  pw_hash = (
    web_password_hash
    if web_password_hash is not None
    else (
      hash_web_password(web_password)
      if web_password is not None
      else TEST_PASSWORD_HASH
    )
  )
  return UserAccount(
    account_id=account_id,
    email=email,
    web_password_hash=pw_hash,
    xtream_username=xtream_username,
    xtream_password=xtream_password,
    upstream_username=upstream_username,
    upstream_password=upstream_password,
    pipeline=pipeline,
    lineup_id=lineup_id,
    logo_theme=logo_theme,
    prefix_channel_numbers=prefix_channel_numbers,
  )


# Normalize permissive container/CI umasks (e.g. `0000`) so pytest, mypy, ruff,
# and bytecode generation never leave group- or world-writable
# directories/files.
os.umask(0o022)


def make_mpegts_packet(payload_byte: int = 0xFF, count: int = 8) -> bytes:
  """Build valid `0x47`-synced 188-byte MPEG-TS test packets."""
  pkt = bytes([0x47, 0x40, 0x00, 0x10]) + bytes([payload_byte & 0xFF]) * 184
  return pkt * max(1, count)


async def await_until(
  predicate: Callable[[], Awaitable[bool] | bool],
  *,
  timeout_sec: float = 3.0,
  interval_sec: float = 0.03,
  description: str = "condition",
) -> None:
  """Poll `predicate` until truthy or fail with `AssertionError`."""
  deadline = time.monotonic() + timeout_sec
  while True:
    res = predicate()
    ok = await res if asyncio.iscoroutine(res) else bool(res)
    if ok:
      return
    if time.monotonic() >= deadline:
      raise AssertionError(
        f"Timed out after {timeout_sec:.2f}s waiting for {description}"
      )
    await asyncio.sleep(interval_sec)


def write_minimal_xtream_export(
  xt_dir: Path,
  *,
  xmltv_url: str = "",
  streams: list[dict[str, Any]] | None = None,
) -> Path:
  """Write a minimal valid Phase 5 Xtream JSON bundle into `xt_dir`."""
  xt_dir.mkdir(parents=True, exist_ok=True)
  categories = [
    {"category_id": "1", "category_name": "News (1000–1099)", "parent_id": 0},
    {"category_id": "2", "category_name": "Sports (1100–1199)", "parent_id": 0},
  ]
  live_streams = (
    streams
    if streams is not None
    else [
      {
        "num": 1101,
        "name": "ICI RDI",
        "stream_type": "live",
        "stream_id": 410101,
        "stream_icon": "https://logos.example/rdi.png",
        "epg_channel_id": "ICIRDI.ca",
        "category_id": "1",
        "direct_source": "http://panel.example/live/alice/secret/410101.ts",
      },
      {
        "num": 1108,
        "name": "RDS",
        "stream_type": "live",
        "stream_id": 410108,
        "stream_icon": "https://logos.example/rds.png",
        "epg_channel_id": "RDS.ca",
        "category_id": "2",
        "direct_source": "http://panel.example/live/alice/secret/410108.ts",
      },
    ]
  )
  (xt_dir / "get_live_categories.json").write_text(
    json.dumps(categories), encoding="utf-8"
  )
  (xt_dir / "get_live_streams.json").write_text(
    json.dumps(live_streams), encoding="utf-8"
  )
  bundle = {
    "user_info": {
      "username": "alice",
      "status": "Active",
      "max_connections": "1",
      "allowed_output_formats": ["ts", "m3u8"],
    },
    "server_info": {
      "timezone": "UTC",
      "xmltv_url": xmltv_url,
    },
    "lineup_info": {
      "lineup_id": "CAN-BELLFIBE-MTL-X",
      "provider": "Bell Fibe TV",
      "market": "Montréal, QC",
    },
    "live_categories": categories,
    "live_streams": live_streams,
  }
  (xt_dir / "bellhop_xtream_playlist.json").write_text(
    json.dumps(bundle), encoding="utf-8"
  )
  return xt_dir


@dataclass(slots=True)
class FakeClock:
  """Deterministic clock replacing `time.time` and `time.monotonic`."""

  now: float = 1_763_510_400.0

  def __call__(self) -> float:
    return self.now

  def advance(self, seconds: float) -> float:
    """Advance clock by `seconds` and return the new timestamp."""
    self.now += seconds
    return self.now


@pytest.fixture
def fake_clock() -> FakeClock:
  """Provide a fresh deterministic `FakeClock` starting at a fixed epoch."""
  return FakeClock()


def pytest_addoption(parser: pytest.Parser) -> None:
  """Register `--run-real-outputs` for local non-hermetic output inspection."""
  parser.addoption(
    "--run-real-outputs",
    action="store_true",
    default=False,
    help="Run opt-in tests that inspect local gitignored output/xtream files.",
  )


@pytest.hookimpl(trylast=True)
def pytest_configure(config: pytest.Config) -> None:
  """Relax `--cov-fail-under` only for targeted `-k` or file runs."""
  keyword = str(config.getoption("keyword", default="") or "").strip()
  markexpr = str(config.getoption("markexpr", default="") or "").strip()
  file_or_dir = list(config.getoption("file_or_dir", default=[]) or [])
  normalized_targets = [str(x).rstrip("/") for x in file_or_dir]
  # Keep the 85% coverage gate enforced on full runs AND `-m "not docker"` CI
  # runs.
  narrow_marker = bool(markexpr) and markexpr not in {
    "not docker",
    "not real_outputs",
  }
  is_subset = (
    bool(keyword)
    or narrow_marker
    or (bool(normalized_targets) and normalized_targets != ["tests"])
  )
  if is_subset:
    if hasattr(config.option, "cov_fail_under"):
      config.option.cov_fail_under = 0
    cov_plugin = config.pluginmanager.getplugin("_cov")
    if cov_plugin is not None and hasattr(cov_plugin, "options"):
      cov_plugin.options.cov_fail_under = 0


def pytest_collection_modifyitems(
  config: pytest.Config, items: list[pytest.Item]
) -> None:
  """Deselect `@pytest.mark.real_outputs` unless explicitly opted in."""
  run_real = bool(config.getoption("--run-real-outputs")) or (
    os.environ.get("BELLHOP_TEST_REAL_OUTPUTS") == "1"
  )
  markexpr = str(config.getoption("markexpr", default="") or "")
  if run_real or "real_outputs" in markexpr:
    return

  kept: list[pytest.Item] = []
  deselected: list[pytest.Item] = []
  for item in items:
    if "real_outputs" in item.keywords:
      deselected.append(item)
    else:
      kept.append(item)
  if deselected:
    config.hook.pytest_deselected(items=deselected)
    items[:] = kept


def make_mock_sd_lineup_payload(
  *,
  lineup_id: str = "CAN-0000001-X",
  provider: str = "Sample Fiber TV",
  market: str = "Montréal",
  postal_prefix: str = "",
  stations: Sequence[Mapping[str, Any]] | None = None,
  channel_map: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
  """Build a synthetic Schedules Direct lineup payload for hermetic tests."""
  default_stations: list[dict[str, Any]] = [
    {
      "stationID": "10101",
      "name": "ICI Radio-Canada Télé (Montréal)",
      "callsign": "CBFTDT",
      "affiliate": "SRC",
      "broadcastLanguage": ["fr"],
      "descriptionLanguage": ["fr"],
      "broadcaster": {
        "city": "Montréal",
        "state": "QC",
        "country": "CAN",
      },
      "stationLogo": [
        {
          "URL": "https://cdn.example/cbft_hd.png",
          "width": 360,
          "height": 270,
          "category": "Dark",
        }
      ],
    },
    {
      "stationID": "10102",
      "name": "CBC Montreal HD",
      "callsign": "CBMTH",
      "affiliate": "CBC",
      "broadcastLanguage": ["en"],
      "descriptionLanguage": ["en"],
      "isHD": True,
    },
    {
      "stationID": "10102S",
      "name": "CBC Montreal",
      "callsign": "CBMT",
      "affiliate": "CBC",
      "broadcastLanguage": ["en"],
      "descriptionLanguage": ["en"],
      "isHD": False,
    },
    {
      "stationID": "10401",
      "name": "TSN1 HD",
      "callsign": "TSN1HD",
      "affiliate": "TSN",
      "broadcastLanguage": ["en"],
      "descriptionLanguage": ["en"],
      "isHD": True,
    },
  ]
  default_map: list[dict[str, Any]] = [
    {"stationID": "10101", "channel": "1101"},
    {"stationID": "10102S", "channel": "102"},
    {"stationID": "10102", "channel": "1102"},
    {"stationID": "10401", "channel": "1401"},
  ]
  return {
    "metadata": {
      "lineup": lineup_id,
      "name": provider,
      "location": market,
      "transport": "Cable",
      "postalCode": postal_prefix,
      "modified": "2026-01-01T00:00:00Z",
    },
    "stations": list(stations) if stations is not None else default_stations,
    "map": list(channel_map) if channel_map is not None else default_map,
  }


def write_mock_sd_snapshot(
  state_dir: Path,
  payload: Mapping[str, Any],
  *,
  lineup_id: str | None = None,
  saved_ts: float | None = None,
) -> Path:
  """Persist a schema-v2 Schedules Direct snapshot JSON into `state_dir`."""
  meta = payload.get("metadata") or {}
  raw_id = (
    lineup_id
    or (str(meta.get("lineup") or "") if isinstance(meta, Mapping) else "")
    or "CAN-0000001-X"
  )
  parsed_id = GracenoteLineupId.parse(raw_id)
  snap_path = snapshot_path_for(state_dir, parsed_id)
  ts = time.time() if saved_ts is None else saved_ts
  provider = (
    str(meta.get("name") or "Sample Provider")
    if isinstance(meta, Mapping)
    else "Sample Provider"
  )
  market = str(meta.get("location") or "") if isinstance(meta, Mapping) else ""
  postal = (
    str(meta.get("postalCode") or "") if isinstance(meta, Mapping) else ""
  )
  doc = {
    "schema_version": LINEUP_SNAPSHOT_SCHEMA_VERSION,
    "saved_timestamp": ts,
    "lineup_id": parsed_id.raw_id,
    "last_diff": {
      "added_chnos": [],
      "removed_chnos": [],
      "modified_chnos": [],
      "has_changes": False,
    },
    "raw_sd": {
      "lineup_id": parsed_id.raw_id,
      "provider": provider,
      "market": market,
      "postal_prefix": postal,
      "retrieved_at": datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(),
      "raw_digest": compute_raw_sd_digest(payload),
      "metadata": dict(meta) if isinstance(meta, Mapping) else {},
      "raw_payload": dict(payload),
    },
  }
  write_private_text(snap_path, json.dumps(doc, indent=2, ensure_ascii=False))
  return snap_path


MINI_IPTV_ORG_COUNTRIES: list[dict[str, Any]] = [
  {"code": "CA", "name": "Canada", "languages": ["eng", "fra"]},
  {"code": "US", "name": "United States", "languages": ["eng"]},
  {"code": "UK", "name": "United Kingdom", "languages": ["eng"]},
  {"code": "AU", "name": "Australia", "languages": ["eng"]},
  {"code": "NZ", "name": "New Zealand", "languages": ["eng"]},
  {"code": "IE", "name": "Ireland", "languages": ["eng"]},
  {"code": "ZA", "name": "South Africa", "languages": ["eng"]},
  {"code": "SG", "name": "Singapore", "languages": ["eng"]},
  {"code": "PH", "name": "Philippines", "languages": ["eng"]},
  {"code": "IN", "name": "India", "languages": ["eng"]},
  {"code": "FR", "name": "France", "languages": ["fra"]},
  {"code": "BE", "name": "Belgium", "languages": ["fra"]},
  {"code": "CH", "name": "Switzerland", "languages": ["fra"]},
  {"code": "ES", "name": "Spain", "languages": ["spa"]},
  {"code": "MX", "name": "Mexico", "languages": ["spa"]},
  {"code": "AR", "name": "Argentina", "languages": ["spa"]},
  {"code": "CO", "name": "Colombia", "languages": ["spa"]},
  {"code": "CL", "name": "Chile", "languages": ["spa"]},
  {"code": "PE", "name": "Peru", "languages": ["spa"]},
  {"code": "VE", "name": "Venezuela", "languages": ["spa"]},
  {"code": "EC", "name": "Ecuador", "languages": ["spa"]},
  {"code": "UY", "name": "Uruguay", "languages": ["spa"]},
  {"code": "PY", "name": "Paraguay", "languages": ["spa"]},
  {"code": "BO", "name": "Bolivia", "languages": ["spa"]},
  {"code": "DO", "name": "Dominican Republic", "languages": ["spa"]},
  {"code": "PR", "name": "Puerto Rico", "languages": ["spa"]},
  {"code": "CR", "name": "Costa Rica", "languages": ["spa"]},
  {"code": "PA", "name": "Panama", "languages": ["spa"]},
  {"code": "GT", "name": "Guatemala", "languages": ["spa"]},
  {"code": "HN", "name": "Honduras", "languages": ["spa"]},
  {"code": "SV", "name": "El Salvador", "languages": ["spa"]},
  {"code": "NI", "name": "Nicaragua", "languages": ["spa"]},
  {"code": "CU", "name": "Cuba", "languages": ["spa"]},
  {"code": "DE", "name": "Germany", "languages": ["deu"]},
  {"code": "QA", "name": "Qatar", "languages": ["ara"]},
  {"code": "JP", "name": "Japan", "languages": ["jpn"]},
  {"code": "IT", "name": "Italy", "languages": ["ita"]},
  {"code": "UA", "name": "Ukraine", "languages": ["ukr"]},
  {"code": "RU", "name": "Russia", "languages": ["rus"]},
]

MINI_IPTV_ORG_REGIONS: list[dict[str, Any]] = [
  {
    "code": "NORAM",
    "name": "North America",
    "countries": ["CA", "US", "MX"],
  },
  {
    "code": "NAM",
    "name": "Northern America",
    "countries": ["CA", "US"],
  },
  {
    "code": "LATAM",
    "name": "Latin America",
    "countries": [
      "MX",
      "AR",
      "CO",
      "CL",
      "PE",
      "VE",
      "EC",
      "UY",
      "PY",
      "BO",
      "DO",
      "PR",
      "CR",
      "PA",
      "GT",
      "HN",
      "SV",
      "NI",
      "CU",
    ],
  },
]

MINI_IPTV_ORG_SUBDIVISIONS: list[dict[str, Any]] = [
  {"code": "CA-QC", "name": "Quebec", "country": "CA"},
  {"code": "CA-ON", "name": "Ontario", "country": "CA"},
  {"code": "US-NY", "name": "New York", "country": "US"},
]

MINI_IPTV_ORG_CITIES: list[dict[str, Any]] = [
  {
    "code": "Q340",
    "name": "Montreal",
    "country": "CA",
    "subdivision": "CA-QC",
  },
  {
    "code": "Q172",
    "name": "Toronto",
    "country": "CA",
    "subdivision": "CA-ON",
  },
  {
    "code": "Q60",
    "name": "New York City",
    "country": "US",
    "subdivision": "US-NY",
  },
]

MINI_IPTV_ORG_LANGUAGES: list[dict[str, Any]] = [
  {"code": "eng", "name": "English"},
  {"code": "fra", "name": "French"},
  {"code": "spa", "name": "Spanish"},
  {"code": "deu", "name": "German"},
  {"code": "ara", "name": "Arabic"},
  {"code": "jpn", "name": "Japanese"},
  {"code": "ita", "name": "Italian"},
  {"code": "ukr", "name": "Ukrainian"},
  {"code": "rus", "name": "Russian"},
]


def make_test_matcher(
  raw_channels: Sequence[Mapping[str, Any]] = (),
  raw_feeds: Sequence[Mapping[str, Any]] = (),
  raw_logos: Sequence[Mapping[str, Any]] = (),
  *,
  extra_countries: Sequence[Mapping[str, Any]] = (),
  extra_regions: Sequence[Mapping[str, Any]] = (),
  extra_subdivisions: Sequence[Mapping[str, Any]] = (),
  extra_cities: Sequence[Mapping[str, Any]] = (),
  revision: str = "test-rev",
) -> ThreeBandMatcher:
  """Build a hermetic `ThreeBandMatcher` with full default language taxonomy."""
  from bellhop.pipeline.matching.engine import ThreeBandMatcher
  from bellhop.pipeline.matching.languages import (
    LanguageStripRegistry,
    default_languages_data_dir,
  )
  from bellhop.pipeline.matching.taxonomy import IptvOrgTaxonomy

  tax = IptvOrgTaxonomy.from_payloads(
    countries=[*MINI_IPTV_ORG_COUNTRIES, *[dict(c) for c in extra_countries]],
    regions=[*MINI_IPTV_ORG_REGIONS, *[dict(r) for r in extra_regions]],
    subdivisions=[
      *MINI_IPTV_ORG_SUBDIVISIONS,
      *[dict(s) for s in extra_subdivisions],
    ],
    cities=[*MINI_IPTV_ORG_CITIES, *[dict(c) for c in extra_cities]],
    languages=list(MINI_IPTV_ORG_LANGUAGES),
  )
  lang_reg = LanguageStripRegistry.from_dir(default_languages_data_dir(), tax)
  return ThreeBandMatcher.from_payloads(
    tax=tax,
    lang_registry=lang_reg,
    raw_channels=[dict(c) for c in raw_channels],
    raw_feeds=[dict(f) for f in raw_feeds],
    raw_logos=[dict(lg) for lg in raw_logos],
    revision=revision,
  )


def make_mini_iptv_org_dir(
  root: Path,
  *,
  extra_channels: Sequence[Mapping[str, Any]] = (),
  extra_feeds: Sequence[Mapping[str, Any]] = (),
  extra_logos: Sequence[Mapping[str, Any]] = (),
  revision: str = "mini-test-rev",
) -> Path:
  """Create a minimal complete `iptv-org` dataset directory with manifest."""
  root.mkdir(parents=True, exist_ok=True)
  datasets: dict[str, list[dict[str, Any]]] = {
    "countries": [dict(c) for c in MINI_IPTV_ORG_COUNTRIES],
    "subdivisions": [dict(s) for s in MINI_IPTV_ORG_SUBDIVISIONS],
    "cities": [dict(c) for c in MINI_IPTV_ORG_CITIES],
    "regions": [dict(r) for r in MINI_IPTV_ORG_REGIONS],
    "languages": [dict(lang) for lang in MINI_IPTV_ORG_LANGUAGES],
    "categories": [
      {"id": "general", "name": "General", "description": "General TV"},
      {"id": "news", "name": "News", "description": "News"},
      {"id": "sports", "name": "Sports", "description": "Sports"},
      {"id": "music", "name": "Music", "description": "Music"},
    ],
    "channels": [
      {
        "id": "ICITeleMontreal.ca",
        "name": "ICI Radio-Canada Télé",
        "alt_names": [
          "ICI Radio-Canada Télé (Montréal)",
          "ICI Radio-Canada Montreal",
          "Radio-Canada Montreal",
          "CBFT",
          "CBFTDT",
        ],
        "network": "ICI Radio-Canada Télé",
        "country": "CA",
        "subdivision": "CA-QC",
        "city": "Q340",
        "categories": ["general"],
        "is_nsfw": False,
        "closed": None,
        "replaced_by": None,
      },
      {
        "id": "ICIRDI.ca",
        "name": "ICI RDI",
        "alt_names": ["RDI"],
        "network": "Radio-Canada",
        "country": "CA",
        "categories": ["news"],
        "is_nsfw": False,
        "closed": None,
        "replaced_by": None,
      },
      {
        "id": "CBMT.ca",
        "name": "CBC Montreal",
        "alt_names": ["CBMT", "CBC Television Montreal"],
        "network": "CBC Television",
        "country": "CA",
        "subdivision": "CA-QC",
        "city": "Q340",
        "categories": ["general"],
        "is_nsfw": False,
        "closed": None,
        "replaced_by": None,
      },
      {
        "id": "CFCF.ca",
        "name": "CTV Montreal",
        "alt_names": ["CFCF", "CTV"],
        "network": "CTV",
        "country": "CA",
        "subdivision": "CA-QC",
        "city": "Q340",
        "categories": ["general"],
        "is_nsfw": False,
        "closed": None,
        "replaced_by": None,
      },
      {
        "id": "TSN1.ca",
        "name": "TSN1",
        "alt_names": ["TSN 1"],
        "network": "TSN",
        "country": "CA",
        "categories": ["sports"],
        "is_nsfw": False,
        "closed": None,
        "replaced_by": None,
      },
      {
        "id": "RDS.ca",
        "name": "RDS",
        "alt_names": [],
        "network": "RDS",
        "country": "CA",
        "categories": ["sports"],
        "is_nsfw": False,
        "closed": None,
        "replaced_by": None,
      },
      {
        "id": "CFTM.ca",
        "name": "TVA Montreal",
        "alt_names": ["TVA", "CFTM"],
        "network": "TVA",
        "country": "CA",
        "subdivision": "CA-QC",
        "city": "Q340",
        "categories": ["general"],
        "is_nsfw": False,
        "closed": None,
        "replaced_by": None,
      },
      {
        "id": "CNN.us",
        "name": "CNN",
        "alt_names": ["Cable News Network"],
        "network": "CNN",
        "country": "US",
        "categories": ["news"],
        "is_nsfw": False,
        "closed": None,
        "replaced_by": None,
      },
      {
        "id": "ESPN.us",
        "name": "ESPN",
        "alt_names": [],
        "network": "ESPN",
        "country": "US",
        "categories": ["sports"],
        "is_nsfw": False,
        "closed": None,
        "replaced_by": None,
      },
      {
        "id": "WNBC.us",
        "name": "NBC 4 New York",
        "alt_names": ["WNBC"],
        "network": "NBC",
        "country": "US",
        "subdivision": "US-NY",
        "city": "Q60",
        "categories": ["general"],
        "is_nsfw": False,
        "closed": None,
        "replaced_by": None,
      },
      {
        "id": "BBCOne.uk",
        "name": "BBC One",
        "alt_names": ["BBC 1"],
        "network": "BBC",
        "country": "UK",
        "categories": ["general"],
        "is_nsfw": False,
        "closed": None,
        "replaced_by": None,
      },
      *[dict(c) for c in extra_channels],
    ],
    "feeds": [
      {
        "channel": "ICITeleMontreal.ca",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "broadcast_area": ["s/CA-QC"],
        "languages": ["fra"],
        "timezones": ["America/Toronto"],
      },
      {
        "channel": "ICIRDI.ca",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "broadcast_area": ["c/CA"],
        "languages": ["fra"],
      },
      {
        "channel": "CBMT.ca",
        "id": "SD",
        "name": "SD",
        "is_main": True,
        "broadcast_area": ["s/CA-QC"],
        "languages": ["eng"],
      },
      {
        "channel": "CBMT.ca",
        "id": "HD",
        "name": "HD",
        "is_main": False,
        "broadcast_area": ["s/CA-QC"],
        "languages": ["eng"],
      },
      {
        "channel": "CFCF.ca",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "broadcast_area": ["s/CA-QC"],
        "languages": ["eng"],
      },
      {
        "channel": "TSN1.ca",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "broadcast_area": ["c/CA"],
        "languages": ["eng"],
      },
      {
        "channel": "RDS.ca",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "broadcast_area": ["c/CA"],
        "languages": ["fra"],
      },
      {
        "channel": "CFTM.ca",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "broadcast_area": ["s/CA-QC"],
        "languages": ["fra"],
      },
      {
        "channel": "CNN.us",
        "id": "East",
        "name": "East",
        "is_main": True,
        "broadcast_area": ["c/US"],
        "languages": ["eng"],
      },
      {
        "channel": "ESPN.us",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "broadcast_area": ["c/US"],
        "languages": ["eng"],
      },
      {
        "channel": "WNBC.us",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "broadcast_area": ["s/US-NY"],
        "languages": ["eng"],
      },
      {
        "channel": "BBCOne.uk",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "broadcast_area": ["c/UK"],
        "languages": ["eng"],
      },
      *[dict(f) for f in extra_feeds],
    ],
    "logos": [
      {
        "channel": "ICITeleMontreal.ca",
        "feed": "Main",
        "tags": [],
        "width": 512,
        "height": 512,
        "format": "PNG",
        "url": "https://logos.example/ici-tele.png",
      },
      {
        "channel": "TSN1.ca",
        "feed": "Main",
        "tags": [],
        "width": 512,
        "height": 256,
        "format": "PNG",
        "url": "https://logos.example/tsn1.png",
      },
      *[dict(lg) for lg in extra_logos],
    ],
  }
  files_manifest: dict[str, str] = {}
  counts: dict[str, int] = {}
  digest_parts: list[str] = [revision]
  for name, rows in datasets.items():
    raw_bytes = json.dumps(rows, ensure_ascii=False, indent=2).encode("utf-8")
    p = root / f"{name}.json"
    p.write_bytes(raw_bytes)
    sha = hashlib.sha256(raw_bytes).hexdigest()
    files_manifest[f"{name}.json"] = sha
    digest_parts.append(sha)
    counts[name] = len(rows)

  manifest = {
    "schema_version": 1,
    "upstream_repository": "https://github.com/iptv-org/database",
    "upstream_commit": revision,
    "content_digest": hashlib.sha256(
      ":".join(digest_parts).encode()
    ).hexdigest(),
    "datasets": sorted(datasets),
    "counts": counts,
    "files": files_manifest,
  }
  (root / "manifest.json").write_text(
    json.dumps(manifest, indent=2), encoding="utf-8"
  )
  return root

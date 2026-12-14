"""Tests for multi-lineup config, subchannels, pipeline, EPG, and serving."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit
from xml.etree import ElementTree

import aiohttp
import pytest
from aiohttp import web

from bellhop.common.dial import (
  SUBCHANNEL_CHNO_BASE,
  DialNumber,
  decode_subchannel_chno,
  default_channel_number,
  dial_sort_key,
  encode_subchannel_chno,
  m3u_tvg_chno,
  parse_dial_spec,
  parse_sd_map_channel,
)
from bellhop.common.http_utils import redact_url_secrets
from bellhop.config import (
  AppConfig,
  ConfigManager,
  LineupConfig,
  StateConfig,
  ValidationConfig,
  load_config,
)
from bellhop.epg.db import EPG_DB_SCHEMA_VERSION, EpgDatabase
from bellhop.epg.models import (
  ProgramItem,
  compute_multi_guide_fingerprint,
)
from bellhop.pipeline.iptv_org import IptvOrgStore
from bellhop.pipeline.lineup_loader import CableLineup, RawSdLineup
from bellhop.pipeline.mapping_state import reconcile_two_sided_mapping
from bellhop.pipeline.matching import (
  SideACacheDocument,
  SideACacheEntry,
  SideBCacheDocument,
  SideBCacheEntry,
  ThreeBandMatcher,
  project_raw_sd_lineup,
  run_side_a_cached,
  run_side_b_cached,
)
from bellhop.pipeline.models import (
  LineupChannel,
  ProbeResult,
  XtreamStream,
)
from bellhop.pipeline.providers import SchedulesDirectLineupProvider
from bellhop.pipeline.runner import PipelineRunner, PipelineRunOptions
from bellhop.pipeline.validator import StreamValidator
from bellhop.serve import UnifiedServeServer
from bellhop.xtream.client import XtreamAccountInfo, XtreamCatalog
from tests.conftest import (
  TEST_PASSWORD_HASH,
  await_until,
  make_mini_iptv_org_dir,
  make_mock_sd_lineup_payload,
  make_test_matcher,
  write_mock_sd_snapshot,
)
from tests.fake_xtream_server import (
  FakeProgram,
  FakeStreamDef,
  FakeXtreamServer,
)
from tests.http_mock import MockHttpServer, TestHttpClient, new_test_session


@dataclass(frozen=True, slots=True)
class _EpgStubChannel:
  chno: int
  name: str
  callsign: str | None
  epg_channel_id: str
  channel_number: str = ""
  sd_chno: int | None = None
  logo: str = ""
  language: str = "en"
  epg_aliases: tuple[str, ...] = ()
  gracenote_station_id: str = ""

  def __post_init__(self) -> None:
    if not self.channel_number:
      object.__setattr__(
        self, "channel_number", default_channel_number(self.chno)
      )


@dataclass(frozen=True, slots=True)
class _EpgStubSnapshot:
  channels: tuple[_EpgStubChannel, ...]
  lineup_id: str = "CAN-0000001-X"
  provider: str = "Sample Cable"
  market: str = "Sample City"
  postal_prefix: str = "H3B"
  xmltv_url: str = ""

  def build_epg_channel_lookup(self) -> dict[str, str]:
    return {
      ch.epg_channel_id.lower(): ch.epg_channel_id
      for ch in self.channels
      if ch.epg_channel_id
    }

  def build_epg_candidate_chains(self) -> dict[str, tuple[str, ...]]:
    return {
      ch.epg_channel_id: (ch.epg_channel_id, *ch.epg_aliases)
      for ch in self.channels
      if ch.epg_channel_id
    }


class _CountingValidator(StreamValidator):
  """Deterministic test validator recording uncached per-stream probes."""

  def __init__(self, *args: Any, **kwargs: Any) -> None:
    super().__init__(*args, **kwargs)
    self.probed_stream_ids: list[int] = []

  async def _execute_two_stage_probe(
    self,
    stream: XtreamStream,
    client: aiohttp.ClientSession,
    *,
    allow_audio_only: bool = False,
  ) -> ProbeResult:
    _ = (client, allow_audio_only)
    self.probed_stream_ids.append(stream.stream_id)
    return ProbeResult(
      stream_id=stream.stream_id,
      url=redact_url_secrets(
        self.build_stream_url(stream),
        secret=self._upstream_secret,
      ),
      ok=True,
      http_status=200,
      content_type="video/mp2t",
      bytes_read=16384,
      latency_ms=12.0,
      is_hls=False,
      ts_sync_verified=True,
      ffprobe_checked=True,
      video_codec="h264",
      audio_codec="aac",
      audio_languages=["en"],
      width=1920,
      height=1080,
      fps=60.0,
      checked_at="2026-11-28T00:00:00+00:00",
    )


def test_subchannel_dial_encoding_sorting_and_normalizer_guards() -> None:
  """Verify fractional dials encode cleanly and bypass HD offset/pairing."""
  enc = encode_subchannel_chno(206, 1)
  assert enc == SUBCHANNEL_CHNO_BASE + 206 * 100 + 1
  assert enc == 1_020_601
  assert decode_subchannel_chno(enc) == (206, 1)
  assert encode_subchannel_chno(5, 0) == 5
  assert decode_subchannel_chno(5) == (5, 0)

  with pytest.raises(ValueError):
    encode_subchannel_chno(5, -1)
  with pytest.raises(ValueError):
    encode_subchannel_chno(5, 100)

  assert m3u_tvg_chno(enc) == "206.1"
  assert m3u_tvg_chno(encode_subchannel_chno(5, 2)) == "5.2"
  assert m3u_tvg_chno(5) == "5"

  p_dash = parse_dial_spec("206-1")
  p_dot = parse_dial_spec("206.1")
  assert p_dash == DialNumber(chno=enc, major=206, minor=1, display="206-1")
  assert p_dot == DialNumber(chno=enc, major=206, minor=1, display="206.1")

  assert parse_sd_map_channel(
    {"channel": "206-1", "stationID": "100"}, fallback_seq=1
  ) == DialNumber(chno=enc, major=206, minor=1, display="206-1")
  assert parse_sd_map_channel(
    {"channel": "5", "atscMajor": 5, "atscMinor": 2, "stationID": "101"},
    fallback_seq=2,
  ) == DialNumber(
    chno=encode_subchannel_chno(5, 2), major=5, minor=2, display="5.2"
  )
  assert parse_sd_map_channel(
    {"atscMajor": 44, "atscMinor": 3, "stationID": "102"}, fallback_seq=3
  ) == DialNumber(
    chno=encode_subchannel_chno(44, 3), major=44, minor=3, display="44.3"
  )
  assert parse_sd_map_channel(
    {"uhfVhf": 19, "stationID": "103"}, fallback_seq=4
  ) == DialNumber(chno=19, major=19, minor=0, display="19")

  unordered = [
    1002,
    206,
    encode_subchannel_chno(206, 1),
    5,
    encode_subchannel_chno(5, 2),
    encode_subchannel_chno(5, 1),
  ]
  ordered = sorted(unordered, key=lambda c: dial_sort_key(c))
  assert ordered == [
    5,
    encode_subchannel_chno(5, 1),
    encode_subchannel_chno(5, 2),
    206,
    encode_subchannel_chno(206, 1),
    1002,
  ]

  # Test 602 + 2 SD/HD pairing & subchannel isolation via raw SD projection
  # using Side A matching on 20001/20002 -> ICITeleMontreal.ca.
  matcher = make_test_matcher(
    raw_channels=[
      {
        "id": "ICITeleMontreal.ca",
        "name": "SRC Montreal",
        "country": "CA",
        "categories": ["general"],
      },
      {
        "id": "WeatherFeed.us",
        "name": "Weather Feed",
        "country": "US",
        "categories": ["weather"],
      },
    ],
    raw_feeds=[
      {
        "channel": "ICITeleMontreal.ca",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "broadcast_area": ["c/CA"],
        "languages": ["fra"],
      },
      {
        "channel": "WeatherFeed.us",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "broadcast_area": ["c/US"],
        "languages": ["eng"],
      },
    ],
  )
  raw_lu = RawSdLineup.from_payload(
    "CAN-0000002-X",
    {
      "metadata": {
        "lineup": "CAN-0000002-X",
        "name": "Cableco",
        "location": "Montreal",
      },
      "stations": [
        {
          "stationID": "20001",
          "name": "SRC Montreal",
          "callsign": "CBFT",
          "broadcastLanguage": ["fr"],
        },
        {
          "stationID": "20002",
          "name": "SRC Montreal HD",
          "callsign": "CBFTHD",
          "broadcastLanguage": ["fr"],
          "isHD": True,
        },
        {
          "stationID": "20003",
          "name": "Weather Feed",
          "callsign": "WX1",
          "broadcastLanguage": ["en"],
        },
        {
          "stationID": "20004",
          "name": "Weather Feed West",
          "callsign": "WX2",
          "broadcastLanguage": ["en"],
        },
      ],
      "map": [
        {"stationID": "20001", "channel": "2"},
        {"stationID": "20002", "channel": "602"},
        {"stationID": "20003", "channel": "206.1"},
        {"stationID": "20004", "channel": "206.2"},
      ],
    },
  )
  sa = SideACacheDocument(
    fingerprint="sa-sub",
    iptv_org_revision=matcher.revision,
    languages_digest="l1",
    overrides_digest="none",
    entries={
      "20001": SideACacheEntry(
        station_id="20001",
        status="matched",
        channel_id="ICITeleMontreal.ca",
        feed_id="Main",
      ),
      "20002": SideACacheEntry(
        station_id="20002",
        status="matched",
        channel_id="ICITeleMontreal.ca",
        feed_id="Main",
      ),
      "20003": SideACacheEntry(
        station_id="20003",
        status="matched",
        channel_id="WeatherFeed.us",
        feed_id="Main",
      ),
      "20004": SideACacheEntry(
        station_id="20004",
        status="matched",
        channel_id="WeatherFeed.us",
        feed_id="Main",
      ),
    },
  )
  channels = project_raw_sd_lineup(raw_lu, side_a=sa, matcher=matcher).channels
  by_chno = {ch.chno: ch for ch in channels}
  assert 2 in by_chno and 602 in by_chno
  assert by_chno[602].sd_chno is None
  assert by_chno[602].channel_number == "602"
  sub1 = encode_subchannel_chno(206, 1)
  sub2 = encode_subchannel_chno(206, 2)
  assert by_chno[sub1].sd_chno is None
  assert by_chno[sub1].channel_number == "206.1"
  assert by_chno[sub2].channel_number == "206.2"
  assert by_chno[sub1].gracenote_station_id == "20003"


@pytest.mark.asyncio
async def test_sd_provider_subchannel_collision_and_multi_lineup_fetching(
  tmp_path: Path,
) -> None:
  """Allocate distinct minor subchannels on colliding SD major dials."""

  def _handler(request: web.Request) -> web.StreamResponse:
    path = request.path
    if path == "/20141201/token":
      return web.json_response({"code": 0, "token": "mock-sd-tok"})
    if path == "/20141201/lineups":
      return web.json_response(
        {
          "code": 0,
          "lineups": [
            {
              "lineup": "USA-DITV500-X",
              "name": "Satellite US",
              "transport": "Satellite",
              "location": "Metro",
            }
          ],
        }
      )
    if path == "/20141201/lineups/USA-DITV500-X":
      return web.json_response(
        {
          "metadata": {
            "lineup": "USA-DITV500-X",
            "transport": "Satellite",
            "location": "",
          },
          "map": [
            {"stationID": "5001", "channel": "206"},
            {"stationID": "5002", "channel": "206"},
            {"stationID": "5003", "channel": "206-2"},
            {"stationID": "5004", "atscMajor": 5, "atscMinor": 1},
          ],
          "stations": [
            {
              "stationID": "5001",
              "name": "ESPN HD",
              "callsign": "ESPNHD",
              "broadcastLanguage": ["en"],
            },
            {
              "stationID": "5002",
              "name": "ESPN Alternate",
              "callsign": "ESPNA",
              "broadcastLanguage": ["en"],
            },
            {
              "stationID": "5003",
              "name": "ESPN Extra",
              "callsign": "ESPNX",
              "broadcastLanguage": ["en"],
            },
            {
              "stationID": "5004",
              "name": "WPTZ DT",
              "callsign": "WPTZ",
              "broadcastLanguage": ["en"],
            },
          ],
        }
      )
    return web.Response(status=404, text="not found")

  async with (
    MockHttpServer(_handler) as mock,
    mock.session_factory(timeout=aiohttp.ClientTimeout(total=5.0)) as sd_client,
  ):
    provider = SchedulesDirectLineupProvider(
      username="sd_user",
      password="sd_password",
      token_cache_path=tmp_path / "sd_token.json",
      base_url=f"{mock.base_url}/20141201",
      client=sd_client,
    )
    raw_lu = await provider.fetch_raw_lineup(
      "USA-DITV500-X",
      postal_code="10001",
    )

  matcher = ThreeBandMatcher.from_store(
    IptvOrgStore(make_mini_iptv_org_dir(tmp_path / "iptv_sub"))
  )
  sa, _ = run_side_a_cached(
    [raw_lu], matcher=matcher, cache_path=tmp_path / "sa_sub.json"
  )
  lineup = project_raw_sd_lineup(raw_lu, side_a=sa, matcher=matcher)

  by_sid = {ch.gracenote_station_id: ch for ch in lineup.channels}
  assert len(lineup.channels) == 4
  assert by_sid["5001"].chno == 206
  assert by_sid["5001"].channel_number == "206"
  assert by_sid["5002"].chno == encode_subchannel_chno(206, 1)
  assert by_sid["5002"].channel_number == "206.1"
  assert by_sid["5003"].chno == encode_subchannel_chno(206, 2)
  assert by_sid["5003"].channel_number == "206-2"
  assert by_sid["5004"].chno == encode_subchannel_chno(5, 1)
  assert by_sid["5004"].channel_number == "5.1"


@pytest.mark.asyncio
async def test_sd_provider_collapses_same_dial_sd_hd_simulcast_and_skips_barker(
  tmp_path: Path,
) -> None:
  """Collapse same-dial SD/HD pairs to HD while disqualifying barker feeds."""

  def _handler(request: web.Request) -> web.StreamResponse:
    path = request.path
    if path == "/20141201/token":
      return web.json_response({"code": 0, "token": "mock-sd-tok"})
    if path == "/20141201/lineups/USA-DITV500-X":
      return web.json_response(
        {
          "metadata": {
            "lineup": "Satellite US",
            "transport": "Satellite",
            "location": "Metro",
          },
          "map": [
            {"stationID": "10142", "channel": "202"},
            {"stationID": "58646", "channel": "202"},
            {"stationID": "10178", "channel": "70"},
            {"stationID": "10269", "channel": "70"},
          ],
          "stations": [
            {
              "stationID": "10142",
              "name": "CNN",
              "callsign": "CNN",
              "broadcastLanguage": ["en"],
            },
            {
              "stationID": "58646",
              "name": "CNN HD",
              "callsign": "CNNHD",
              "videoType": "HDTV",
              "broadcastLanguage": ["en"],
            },
            {
              "stationID": "10178",
              "name": "QVC",
              "callsign": "QVC",
              "broadcastLanguage": ["en"],
            },
            {
              "stationID": "10269",
              "name": "HSN",
              "callsign": "HSN",
              "broadcastLanguage": ["en"],
            },
          ],
        }
      )
    return web.Response(status=404, text="not found")

  async with (
    MockHttpServer(_handler) as mock,
    mock.session_factory(timeout=aiohttp.ClientTimeout(total=5.0)) as sd_client,
  ):
    provider = SchedulesDirectLineupProvider(
      username="sd_user",
      password="sd_password",
      token_cache_path=tmp_path / "sd_token.json",
      base_url=f"{mock.base_url}/20141201",
      client=sd_client,
    )
    raw_lu = await provider.fetch_raw_lineup(
      "USA-DITV500-X",
      postal_code="10001",
    )

  matcher = ThreeBandMatcher.from_store(
    IptvOrgStore(make_mini_iptv_org_dir(tmp_path / "iptv_sub"))
  )
  sa, _ = run_side_a_cached(
    [raw_lu], matcher=matcher, cache_path=tmp_path / "sa_sub.json"
  )
  lineup = project_raw_sd_lineup(raw_lu, side_a=sa, matcher=matcher)

  # Same-dial SD+HD CNN pair collapses into a single HD whole-number channel.
  ch_202 = [ch for ch in lineup.channels if ch.channel_number.startswith("202")]
  assert len(ch_202) == 1
  assert ch_202[0].chno == 202
  assert ch_202[0].gracenote_station_id == "58646"
  assert ch_202[0].channel_id == "58646"

  # Distinct networks sharing dial "70" preserve 70 and allocate 70.1.
  by_num = {ch.channel_number: ch for ch in lineup.channels}
  assert by_num["70"].gracenote_station_id == "10178"
  assert by_num["70.1"].gracenote_station_id == "10269"

  # Generic Gracenote barker/origination placeholder streams are disqualified.
  from bellhop.pipeline.matching.preprocessor import build_default_preprocessor

  barker_streams = [
    XtreamStream(
      stream_id=9901,
      name="US: EPG Local Origination",
      category_id="1",
      category_name="US",
    ),
    XtreamStream(
      stream_id=9902,
      name="US: Local Barker Feed",
      category_id="1",
      category_name="US",
    ),
  ]
  prep = build_default_preprocessor(matcher.taxonomy)
  assert all(
    matcher.match(prep.parse(s.category_name, s.name)).status != "matched"
    for s in barker_streams
  )
  sb_barker, _ = run_side_b_cached(
    barker_streams, matcher=matcher, cache_path=tmp_path / "sb_barker.json"
  )
  assert all(e.status != "matched" for e in sb_barker.entries.values())


def test_multi_lineup_config_validation_and_account_lineup_persistence(
  tmp_path: Path,
) -> None:
  """Validate multi-lineup YAML schema, rejections, and account persistence."""
  creds_path = tmp_path / "credentials.yaml"
  creds_path.write_text(
    f"""\
accounts:
  alice:
    # Keep Alice's comment intact
    email: "alice@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    xtream_username: "alicex01"
    xtream_password: "alicep01"
    upstream_username: "up_alice"
    upstream_password: "up_alice_pw"
    pipeline: true
    lineup_id: "alpha"
  bob:
    email: "bob@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    xtream_username: "bobx0001"
    xtream_password: "bobp0001"
    upstream_username: "up_bob"
    upstream_password: "up_bob_pw"
""",
    encoding="utf-8",
  )

  cfg_path = tmp_path / "config.yaml"
  cfg_path.write_text(
    """\
credentials_file: "credentials.yaml"
pipeline:
  default_lineup: "beta"
  lineups:
    alpha:
      label: "Cable Alpha"
      lineup_id: "CAN-0000001-X"
      postal_code: "H3B1A1"
    beta:
      label: "Sat Beta"
      lineup_id: "USA-DITV500-X"
      postal_code: "10001"
      excluded_channels:
        - "5.2"
        - 10
""",
    encoding="utf-8",
  )

  cfg = load_config(cfg_path, persist_credential_updates=False)
  assert cfg.default_lineup == "beta"
  assert list(cfg.lineups.keys()) == ["alpha", "beta"]
  assert cfg.lineup.lineup_id == "USA-DITV500-X"
  assert cfg.for_lineup("alpha").lineup.lineup_id == "CAN-0000001-X"
  beta_lu = cfg.for_lineup("beta").lineup
  assert beta_lu.excluded_channels == {encode_subchannel_chno(5, 2), 10}
  assert cfg.mapping_path_for("alpha") == (
    cfg.resolve_path(cfg.state.state_dir) / "channel_mapping.json"
  )
  assert cfg.report_path_for("beta") == (
    cfg.resolve_path(cfg.output.report_path).parent / "reports" / "beta.json"
  )
  assert cfg.xtream_dir_for("alpha") == (
    cfg.resolve_path(cfg.output.xtream_dir) / "alpha"
  )
  accts = {a.account_id: a for a in cfg.accounts}
  assert accts["alice"].lineup_id == "alpha"
  assert accts["bob"].lineup_id is None

  mgr = ConfigManager(cfg_path)
  updated = mgr.set_account_xtream_lineup("alice", "beta")
  assert updated.lineup_id == "beta"
  reloaded = load_config(cfg_path, persist_credential_updates=False)
  reloaded_accts = {a.account_id: a for a in reloaded.accounts}
  assert reloaded_accts["alice"].lineup_id == "beta"
  assert "# Keep Alice's comment intact" in creds_path.read_text(
    encoding="utf-8"
  )

  cleared = mgr.set_account_xtream_lineup("alice", None)
  assert cleared.lineup_id is None
  with pytest.raises(ValueError):
    mgr.set_account_xtream_lineup("alice", "missing_lineup")

  bad_strict_unknown = tmp_path / "bad_strict_unknown.yaml"
  bad_strict_unknown.write_text(
    """\
credentials_file: "credentials.yaml"
strict: true
pipeline:
  lineup:
    backend: "tvguide"
    lineup_id: "CAN-0000001-X"
""",
    encoding="utf-8",
  )
  with pytest.raises(ValueError):
    load_config(bad_strict_unknown, persist_credential_updates=False)

  bad_key = tmp_path / "bad_key.yaml"
  bad_key.write_text(
    """\
credentials_file: "credentials.yaml"
pipeline:
  lineups:
    "../escape":
      lineup_id: "CAN-0000001-X"
""",
    encoding="utf-8",
  )
  with pytest.raises(ValueError):
    load_config(bad_key, persist_credential_updates=False)

  bad_default = tmp_path / "bad_default.yaml"
  bad_default.write_text(
    """\
credentials_file: "credentials.yaml"
pipeline:
  default_lineup: "nonexistent"
  lineups:
    alpha:
      lineup_id: "CAN-0000001-X"
""",
    encoding="utf-8",
  )
  with pytest.raises(ValueError):
    load_config(bad_default, persist_credential_updates=False)

  bad_acct_creds = tmp_path / "bad_acct_creds.yaml"
  bad_acct_creds.write_text(
    f"""\
accounts:
  alice:
    email: "alice@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    xtream_username: "alicex01"
    xtream_password: "alicep01"
    upstream_username: "up_alice"
    upstream_password: "up_alice_pw"
    lineup_id: "ghost_lineup"
""",
    encoding="utf-8",
  )
  bad_acct_cfg = tmp_path / "bad_acct_cfg.yaml"
  bad_acct_cfg.write_text(
    """\
credentials_file: "bad_acct_creds.yaml"
pipeline:
  default_lineup: "beta"
  lineups:
    beta:
      lineup_id: "USA-DITV500-X"
""",
    encoding="utf-8",
  )
  stale_acct_cfg = load_config(bad_acct_cfg, persist_credential_updates=False)
  stale_acct = {a.account_id: a for a in stale_acct_cfg.accounts}["alice"]
  assert stale_acct.lineup_id == "ghost_lineup"
  assert stale_acct_cfg.resolve_lineup_key(stale_acct.lineup_id) == "beta"


@pytest.mark.asyncio
async def test_multi_lineup_pipeline_runner_v2_shared_probes_and_bundles(
  tmp_path: Path,
) -> None:
  """Preserve v2 global mapping, deduplicate probes, and export bundles."""
  seed_catalog = tmp_path / "seed.json"
  seed_catalog.write_text(
    json.dumps(
      [
        {
          "stream_id": 7001,
          "name": "CA EN: Shared Sports Network HD",
          "category_name": "Sports",
          "epg_channel_id": "SHARED.ca",
        },
        {
          "stream_id": 7002,
          "name": "US: Subchannel News",
          "category_name": "News",
          "epg_channel_id": "SUBNEWS.us",
        },
      ]
    ),
    encoding="utf-8",
  )

  state_dir = tmp_path / "state"
  write_mock_sd_snapshot(
    state_dir,
    make_mock_sd_lineup_payload(
      lineup_id="CAN-0000001-X",
      provider="Alpha Cable",
      market="Montreal",
      stations=[
        {
          "stationID": "id-shared.ca",
          "name": "Shared Sports Network",
          "callsign": "SHRD",
          "broadcastLanguage": ["en"],
        }
      ],
      channel_map=[{"stationID": "id-shared.ca", "channel": "1108"}],
    ),
  )
  write_mock_sd_snapshot(
    state_dir,
    make_mock_sd_lineup_payload(
      lineup_id="USA-DITV500-X",
      provider="Beta Satellite",
      market="Metro",
      stations=[
        {
          "stationID": "id-shared.ca",
          "name": "Shared Sports Network",
          "callsign": "SHRD",
          "broadcastLanguage": ["en"],
        },
        {
          "stationID": "id-subnews.us",
          "name": "Subchannel News",
          "callsign": "SUBN",
          "broadcastLanguage": ["en"],
        },
      ],
      channel_map=[
        {"stationID": "id-shared.ca", "channel": "608"},
        {"stationID": "id-subnews.us", "channel": "206.1"},
      ],
    ),
  )
  iptv_store = IptvOrgStore(
    make_mini_iptv_org_dir(
      tmp_path / "iptv_v2",
      extra_channels=[
        {
          "id": "SharedSports.ca",
          "name": "Shared Sports Network",
          "country": "CA",
          "categories": ["sports"],
        },
        {
          "id": "SubchannelNews.us",
          "name": "Subchannel News",
          "country": "US",
          "categories": ["news"],
        },
      ],
      extra_feeds=[
        {
          "channel": "SharedSports.ca",
          "id": "Main",
          "is_main": True,
          "languages": ["eng"],
        },
        {
          "channel": "SubchannelNews.us",
          "id": "Main",
          "is_main": True,
          "languages": ["eng"],
        },
      ],
    )
  )

  map_path = tmp_path / "state" / "channel_mapping.json"
  v2_payload = {
    "schema_version": 2,
    "lineup_id": "CAN-0000001-X",
    "provider": "Alpha Cable",
    "market": "Montreal",
    "created_at": "2026-11-27T00:00:00+00:00",
    "updated_at": "2026-11-27T00:00:00+00:00",
    "channels": {
      "id-shared.ca": {
        "chno": 1108,
        "channel_id": "id-shared.ca",
        "name": "Shared Sports Network",
        "group": "Sports",
        "language": "en",
        "sd_chno": 108,
        "tvg_id": "SHARED.ca",
        "pinned_stream_id": 7001,
        "preferred_stream_id": 7001,
        "preferred_source": "pinned",
        "change_status": "unchanged",
        "candidates": [
          {
            "stream_id": 7001,
            "name": "CA EN: Shared Sports Network HD",
            "epg_channel_id": "SHARED.ca",
            "has_native_epg": True,
            "quality_tier": "hd",
            "score": 1000.0,
          }
        ],
      },
      "id-subnews.us": {
        "chno": 1020601,
        "channel_id": "id-subnews.us",
        "channel_number": "206.1",
        "name": "Subchannel News",
        "group": "News",
        "language": "en",
        "tvg_id": "SUBNEWS.us",
        "preferred_stream_id": 7002,
        "preferred_source": "validated",
        "candidates": [
          {
            "stream_id": 7002,
            "name": "US: Subchannel News",
            "validation_status": "valid",
            "score": 950.0,
          }
        ],
      },
    },
    "last_summary": {
      "was_empty_initial_run": False,
      "total_lineup_slots": 2,
      "matched_slots": 2,
    },
  }
  map_path.parent.mkdir(parents=True, exist_ok=True)
  map_path.write_text(json.dumps(v2_payload), encoding="utf-8")

  creds_path = tmp_path / "credentials.yaml"
  creds_path.write_text(
    f"""\
accounts:
  alice:
    email: "alice@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    xtream_username: "alicex01"
    xtream_password: "alicep01"
    upstream_username: "up_alice"
    upstream_password: "up_alice_pw"
    pipeline: true
""",
    encoding="utf-8",
  )

  cfg_path = tmp_path / "config.yaml"
  cfg_path.write_text(
    f"""\
credentials_file: "credentials.yaml"
paths:
  cache_dir: "{tmp_path / "cache"}"
  state_dir: "{tmp_path / "state"}"
  report_path: "{tmp_path / "output" / "lineup_report.json"}"
  xtream_output_dir: "{tmp_path / "output" / "xtream"}"
  seed_json: "{seed_catalog}"
upstream_xtream:
  server_url: ""
  stream_format: "ts"
pipeline:
  default_lineup: "alpha"
  lineups:
    alpha:
      label: "Alpha Cable"
      lineup_id: "CAN-0000001-X"
    beta:
      label: "Beta Satellite"
      lineup_id: "USA-DITV500-X"
  validation:
    enabled: true
  logos:
    enabled: false
  epg:
    verify: false
""",
    encoding="utf-8",
  )

  cfg = load_config(cfg_path, persist_credential_updates=False)
  validator = _CountingValidator(cfg)
  runner = PipelineRunner(cfg, validator=validator, iptv_org_store=iptv_store)
  res = await runner.run(PipelineRunOptions(reprobe_all=True))

  assert set(res.lineup_runs.keys()) == {"alpha", "beta"}
  global_map_file = tmp_path / "state" / "channel_mapping.json"
  assert global_map_file.is_file()
  global_saved = json.loads(global_map_file.read_text(encoding="utf-8"))
  assert global_saved["schema_version"] == 2
  assert "id-shared.ca" in global_saved["channels"]
  assert "id-subnews.us" in global_saved["channels"]
  shared_slot = global_saved["channels"]["id-shared.ca"]
  assert "pinned_stream_id" not in shared_slot
  assert shared_slot["preferred_stream_id"] == 7001
  assert shared_slot["preferred_source"] == "validated"

  # `stream_id=7001` matched across BOTH lineups but probed once.
  assert validator.probed_stream_ids.count(7001) == 1
  assert validator.probed_stream_ids.count(7002) == 1
  probes_file = tmp_path / "state" / "stream_probes.json"
  assert probes_file.is_file()
  probes_doc = json.loads(probes_file.read_text(encoding="utf-8"))
  assert "7001" in probes_doc["probes"]
  assert "7002" in probes_doc["probes"]

  assert (tmp_path / "output" / "reports" / "alpha.json").is_file()
  assert (tmp_path / "output" / "reports" / "beta.json").is_file()
  alpha_bundle = json.loads(
    (
      tmp_path / "output" / "xtream" / "alpha" / "bellhop_xtream_playlist.json"
    ).read_text(encoding="utf-8")
  )
  beta_bundle = json.loads(
    (
      tmp_path / "output" / "xtream" / "beta" / "bellhop_xtream_playlist.json"
    ).read_text(encoding="utf-8")
  )
  by_cid_alpha = {
    s["guide"]["channel_id"]: s for s in alpha_bundle["live_streams"]
  }
  by_cid_beta = {
    s["guide"]["channel_id"]: s for s in beta_bundle["live_streams"]
  }
  assert by_cid_alpha["id-shared.ca"]["stream_id"] == 1108
  assert by_cid_alpha["id-shared.ca"]["guide"]["upstream_stream_id"] == 7001
  assert by_cid_beta["id-shared.ca"]["stream_id"] == 608
  assert by_cid_beta["id-shared.ca"]["guide"]["upstream_stream_id"] == 7001
  by_num = {s["num"]: s for s in beta_bundle["live_streams"]}
  assert by_num[1020601]["stream_id"] == 1020601
  assert by_num[1020601]["guide"]["upstream_stream_id"] == 7002
  assert by_num[1020601]["guide"]["channel_number"] == "206.1"
  assert by_num[1020601]["guide"]["channel_id"] == "id-subnews.us"


def test_epg_db_multi_lineup_station_dedup_and_chno_isolation(
  tmp_path: Path,
) -> None:
  """Deduplicate shared stations in SQLite v4 without `lineup_channels`."""
  db_path = tmp_path / "cache" / "epg.sqlite3"
  db = EpgDatabase(db_path)
  now_ts = 1_764_000_000

  snap_alpha = _EpgStubSnapshot(
    lineup_id="CAN-0000001-X",
    provider="Alpha Cable",
    channels=(
      _EpgStubChannel(
        chno=101,
        name="Shared News",
        callsign="SHRD",
        epg_channel_id="sd.10001",
        gracenote_station_id="10001",
      ),
      _EpgStubChannel(
        chno=5,
        name="Alpha Local 5",
        callsign="ALF5",
        epg_channel_id="A5.ca",
        gracenote_station_id="20001",
      ),
    ),
  )
  snap_beta = _EpgStubSnapshot(
    lineup_id="USA-DITV500-X",
    provider="Beta Sat",
    channels=(
      _EpgStubChannel(
        chno=601,
        name="Shared News HD",
        callsign="SHRD",
        epg_channel_id="sd.10001",
        gracenote_station_id="10001",
      ),
      _EpgStubChannel(
        chno=5,
        name="Beta Local 5",
        callsign="BET5",
        epg_channel_id="B5.us",
        gracenote_station_id="30001",
      ),
      _EpgStubChannel(
        chno=encode_subchannel_chno(206, 1),
        channel_number="206.1",
        name="Beta Subchannel",
        callsign="BSUB",
        epg_channel_id="SUB.us",
        gracenote_station_id="30002",
      ),
    ),
  )

  airing_shared = ProgramItem(
    id="prog-shared",
    channel_id="sd.10001",
    title="National Shared Hour",
    start_timestamp=now_ts - 300,
    stop_timestamp=now_ts + 3300,
  )
  airing_a5 = ProgramItem(
    id="prog-a5",
    channel_id="A5.ca",
    title="Alpha Five News",
    start_timestamp=now_ts - 300,
    stop_timestamp=now_ts + 3300,
  )
  airing_b5 = ProgramItem(
    id="prog-b5",
    channel_id="B5.us",
    title="Beta Five News",
    start_timestamp=now_ts - 300,
    stop_timestamp=now_ts + 3300,
  )
  airing_sub = ProgramItem(
    id="prog-sub",
    channel_id="SUB.us",
    title="Subchannel Weather Special",
    start_timestamp=now_ts - 300,
    stop_timestamp=now_ts + 3300,
  )

  db.replace_guide_schedules(
    snapshots={"alpha": snap_alpha, "beta": snap_beta},
    programs_by_channel_id={
      "10001": [airing_shared],
      "20001": [airing_a5],
      "30001": [airing_b5],
      "30002": [airing_sub],
    },
    fetched_at=float(now_ts),
  )

  assert EPG_DB_SCHEMA_VERSION == 4
  with contextlib.closing(sqlite3.connect(db_path)) as conn:
    tables = {
      str(r[0])
      for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'"
      ).fetchall()
    }
    assert "lineup_channels" not in tables
    shared_rows = conn.execute(
      "SELECT COUNT(*) FROM guide_airings WHERE channel_id = '10001'"
    ).fetchone()
    assert shared_rows == (1,)

  assert [p.title for p in db.query_channel_schedule("10001", "sd.10001")] == [
    "National Shared Hour"
  ]
  assert [p.title for p in db.query_channel_schedule("20001", "A5.ca")] == [
    "Alpha Five News"
  ]
  assert [p.title for p in db.query_channel_schedule("30001", "B5.us")] == [
    "Beta Five News"
  ]
  assert [p.title for p in db.query_channel_schedule("30002", "SUB.us")] == [
    "Subchannel Weather Special"
  ]

  alpha_win = db.query_channels_window(
    ["10001", "20001"], min_stop_ts=now_ts, max_start_ts=now_ts + 3600
  )
  beta_win = db.query_channels_window(
    ["10001", "30001", "30002"],
    min_stop_ts=now_ts,
    max_start_ts=now_ts + 3600,
  )
  assert set(alpha_win.keys()) == {"10001", "20001"}
  assert alpha_win["20001"][0].title == "Alpha Five News"
  assert set(beta_win.keys()) == {"10001", "30001", "30002"}
  assert beta_win["30001"][0].title == "Beta Five News"
  assert beta_win["30002"][0].title == "Subchannel Weather Special"

  beta_xml = b"".join(db.iter_xmltv_chunks(snap_beta)).decode("utf-8")
  root = ElementTree.fromstring(beta_xml)
  titles = {el.text for el in root.findall("./programme/title")}
  assert "Alpha Five News" not in titles
  assert {
    "National Shared Hour",
    "Beta Five News",
    "Subchannel Weather Special",
  } <= titles

  # Confirm single-lineup storage remains station-keyed as well.
  db_single = EpgDatabase(tmp_path / "cache" / "single.sqlite3")
  db_single.replace_guide_schedules(
    snap=snap_alpha,
    programs_by_id={"A5.ca": [airing_a5]},
    fetched_at=float(now_ts),
  )
  single_win = db_single.query_channels_window(
    ["20001"], min_stop_ts=now_ts, max_start_ts=now_ts + 3600
  )
  assert single_win["20001"][0].title == "Alpha Five News"


def _write_bundle(
  out_dir: Path,
  *,
  lineup_id: str,
  provider: str,
  categories: list[dict[str, Any]],
  streams: list[dict[str, Any]],
) -> None:
  out_dir.mkdir(parents=True, exist_ok=True)
  (out_dir / "get_live_categories.json").write_text(
    json.dumps(categories), encoding="utf-8"
  )
  (out_dir / "get_live_streams.json").write_text(
    json.dumps(streams), encoding="utf-8"
  )
  bundle = {
    "user_info": {
      "username": "bellhop",
      "status": "Active",
      "max_connections": "1",
      "allowed_output_formats": ["m3u8", "ts"],
    },
    "server_info": {"timezone": "UTC", "xmltv_url": ""},
    "lineup_info": {
      "lineup_id": lineup_id,
      "provider": provider,
      "market": "Sample Market",
      "postal_prefix": "H3B",
    },
    "live_categories": categories,
    "live_streams": streams,
  }
  (out_dir / "bellhop_xtream_playlist.json").write_text(
    json.dumps(bundle), encoding="utf-8"
  )


@pytest.mark.asyncio
async def test_unified_serve_multi_lineup_web_and_xtream_choosers_e2e(
  tmp_path: Path,
) -> None:
  """Verify Web `?lineup=` switching and independent Xtream account routing."""
  now_ts = int(time.time())
  fake = FakeXtreamServer(
    username="up_alice",
    password="up_alice_pw",
    extra_accounts={"up_bob": "up_bob_pw"},
    max_connections=1,
    ts_chunks_per_stream=6,
    streams=[
      FakeStreamDef(
        stream_id=8101,
        name="Cable Local 5",
        category_id="1",
        epg_channel_id="CABLE5.ca",
        marker_byte=0xA1,
      ),
      FakeStreamDef(
        stream_id=8206,
        name="Sat Sub 206.1",
        category_id="2",
        epg_channel_id="SAT206.us",
        marker_byte=0xB2,
      ),
    ],
    programs=[
      FakeProgram(
        channel_id="CABLE5.ca",
        title="Cable Five Morning",
        start_ts=now_ts - 600,
        stop_ts=now_ts + 2400,
      ),
      FakeProgram(
        channel_id="SAT206.us",
        title="Satellite Subchannel Live",
        start_ts=now_ts - 600,
        stop_ts=now_ts + 2400,
      ),
    ],
  )

  async with fake:
    xt_root = tmp_path / "output" / "xtream"
    _write_bundle(
      xt_root / "cable_a",
      lineup_id="CAN-0000001-X",
      provider="Cable A",
      categories=[
        {"category_id": "1", "category_name": "Local", "parent_id": 0}
      ],
      streams=[
        {
          "num": 5,
          "channel_number": "5",
          "name": "Cable Local 5",
          "stream_type": "live",
          "stream_id": 8101,
          "stream_icon": "",
          "epg_channel_id": "CABLE5.ca",
          "category_id": "1",
          "category_name": "Local",
          "callsign": "CBL5",
          "direct_source": "",
          "guide": {
            "language": "en",
            "quality_tier": "hd",
            "has_native_epg": True,
            "gracenote_station_id": "71001",
          },
        }
      ],
    )
    _write_bundle(
      xt_root / "sat_b",
      lineup_id="USA-DITV500-X",
      provider="Sat B",
      categories=[{"category_id": "2", "category_name": "Sub", "parent_id": 0}],
      streams=[
        {
          "num": encode_subchannel_chno(206, 1),
          "channel_number": "206.1",
          "name": "Sat Sub 206.1",
          "stream_type": "live",
          "stream_id": 8206,
          "stream_icon": "",
          "epg_channel_id": "SAT206.us",
          "category_id": "2",
          "category_name": "Sub",
          "callsign": "SATSUB",
          "direct_source": "",
          "guide": {
            "language": "en",
            "quality_tier": "hd",
            "has_native_epg": True,
            "gracenote_station_id": "72001",
          },
        }
      ],
    )

    creds_path = tmp_path / "credentials.yaml"
    creds_path.write_text(
      f"""\
accounts:
  alice:
    email: "alice@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    xtream_username: "alicex01"
    xtream_password: "alicep01"
    upstream_username: "up_alice"
    upstream_password: "up_alice_pw"
    pipeline: true
    lineup_id: "cable_a"
  bob:
    email: "bob@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    xtream_username: "bobx0001"
    xtream_password: "bobp0001"
    upstream_username: "up_bob"
    upstream_password: "up_bob_pw"
    lineup_id: "cable_a"
""",
      encoding="utf-8",
    )

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
      f"""\
credentials_file: "credentials.yaml"
paths:
  cache_dir: "{tmp_path / "cache"}"
  state_dir: "{tmp_path / "state"}"
  report_path: "{tmp_path / "output" / "lineup_report.json"}"
  xtream_output_dir: "{xt_root}"
web_server:
  enabled: true
  host: "127.0.0.1"
  port: 0
  settle_ms: 10
upstream_xtream:
  server_url: "{fake.base_url}"
  stream_format: "ts"
xtream_server:
  enabled: true
pipeline:
  default_lineup: "cable_a"
  lineups:
    cable_a:
      label: "Cable A"
      lineup_id: "CAN-0000001-X"
    sat_b:
      label: "Sat B"
      lineup_id: "USA-DITV500-X"
  epg:
    verify: false
    refresh_hours: 24.0
""",
      encoding="utf-8",
    )

    mgr = ConfigManager(cfg_path)
    cfg = mgr.get()
    srv = UnifiedServeServer.from_config(cfg, config_manager=mgr)
    assert srv.web_app is not None
    assert srv.web_app.epg_refresher is not None
    snaps = srv.web_app.store.get_all_snapshots()
    srv.web_app.epg_refresher.db.replace_guide_schedules(
      snapshots=snaps,
      programs_by_channel_id={
        "71001": [
          ProgramItem(
            id="p-cable",
            channel_id="sd.71001",
            title="Cable Five Morning",
            start_timestamp=now_ts - 600,
            stop_timestamp=now_ts + 2400,
          )
        ],
        "72001": [
          ProgramItem(
            id="p-sat",
            channel_id="sd.72001",
            title="Satellite Subchannel Live",
            start_timestamp=now_ts - 600,
            stop_timestamp=now_ts + 2400,
          )
        ],
      },
      fetched_at=float(now_ts),
      guide_fingerprint=compute_multi_guide_fingerprint(snaps),
    )

    await srv.start()
    try:
      base_url = f"http://127.0.0.1:{srv.bound_port}"
      async with TestHttpClient(base_url=base_url, timeout=5.0) as client:
        r_login = await client.post(
          "/api/auth/login",
          json={"email": "alice@example.com", "password": "test_web_password"},
        )
        assert r_login.status_code == 200

        r_lu_default = await client.get("/api/lineup")
        assert r_lu_default.status_code == 200
        lu_def_json = r_lu_default.json()
        assert lu_def_json["active_lineup"] == "cable_a"
        assert [opt["key"] for opt in lu_def_json["available_lineups"]] == [
          "cable_a",
          "sat_b",
        ]
        assert [ch["chno"] for ch in lu_def_json["channels"]] == [5]
        assert lu_def_json["channels"][0]["channel_id"] == "71001"

        r_lu_sat = await client.get("/api/lineup", params={"lineup": "sat_b"})
        assert r_lu_sat.status_code == 200
        lu_sat_json = r_lu_sat.json()
        assert lu_sat_json["active_lineup"] == "sat_b"
        assert lu_sat_json["channels"][0]["chno"] == 1_020_601
        assert lu_sat_json["channels"][0]["channel_number"] == "206.1"
        assert lu_sat_json["channels"][0]["channel_id"] == "72001"
        assert (
          lu_sat_json["channels"][0]["stream_url"] == "/api/stream/72001.ts"
        )
        assert (
          lu_sat_json["channels"][0]["hls_url"] == "/api/hls/72001/index.m3u8"
        )

        # Station-keyed EPG & HLS routes resolve cleanly without `?lineup=`.
        r_epg_ok = await client.get("/api/epg/72001")
        assert r_epg_ok.status_code == 200
        assert r_epg_ok.json()["channel_id"] == "72001"
        assert (
          r_epg_ok.json()["programs"][0]["title"] == "Satellite Subchannel Live"
        )
        r_epg_wrong = await client.get(
          "/api/epg/1020601", params={"lineup": "cable_a"}
        )
        assert r_epg_wrong.status_code == 404

        r_hls = await client.get("/api/hls/72001/index.m3u8")
        assert r_hls.status_code == 200
        hls_body = r_hls.text
        asset_line = next(
          ln for ln in hls_body.splitlines() if ln.startswith("/api/hls/")
        )
        assert asset_line.startswith("/api/hls/72001/asset?u=")
        assert "lineup=" not in asset_line
        r_seg_ok = await client.get(asset_line)
        assert r_seg_ok.status_code == 200
        assert r_seg_ok.content.startswith(b"\x47")

        # Station-scoped HLS token must not replay against another channel.
        parsed_asset = urlsplit(asset_line)
        tok = parse_qs(parsed_asset.query)["u"][0]
        r_seg_cross = await client.get(
          "/api/hls/71001/asset",
          params={"u": tok},
        )
        assert r_seg_cross.status_code == 403

        # Segment token continues working cleanly regardless of UI `?lineup=`.
        r_seg_lineup_agnostic = await client.get(
          "/api/hls/72001/asset",
          params={"u": tok, "lineup": "cable_a"},
        )
        assert r_seg_lineup_agnostic.status_code == 200

        r_acct = await client.get("/api/account")
        assert r_acct.status_code == 200
        acct_json = r_acct.json()
        assert acct_json["xtream_lineup"] == "cable_a"
        assert acct_json["effective_xtream_lineup"] == "cable_a"
        assert [o["key"] for o in acct_json["available_lineups"]] == [
          "cable_a",
          "sat_b",
        ]

        # Switch ONLY Alice's Xtream API lineup to `sat_b`.
        r_set = await client.post(
          "/api/account/lineup", json={"lineup": "sat_b"}
        )
        assert r_set.status_code == 200
        assert r_set.json()["xtream_lineup"] == "sat_b"
        assert r_set.json()["effective_xtream_lineup"] == "sat_b"
        mgr_accts = {a.account_id: a for a in mgr.get().accounts}
        assert mgr_accts["alice"].lineup_id == "sat_b"
        assert mgr_accts["bob"].lineup_id == "cable_a"

        # Web UI default stays `cable_a`.
        assert (await client.get("/api/lineup")).json()[
          "active_lineup"
        ] == "cable_a"

        # Alice's Xtream API endpoints now serve `sat_b`.
        r_pa = await client.get(
          "/player_api.php",
          params={
            "username": "alicex01",
            "password": "alicep01",
            "action": "get_live_streams",
          },
        )
        assert r_pa.status_code == 200
        pa_rows = r_pa.json()
        assert [row["stream_id"] for row in pa_rows] == [8206]
        assert pa_rows[0]["num"] == 1_020_601

        r_m3u = await client.get(
          "/get.php",
          params={
            "username": "alicex01",
            "password": "alicep01",
            "type": "m3u_plus",
            "output": "ts",
          },
        )
        assert r_m3u.status_code == 200
        assert 'tvg-chno="206.1"' in r_m3u.text
        assert "Sat Sub 206.1" in r_m3u.text

        r_xml = await client.get(
          "/xmltv.php", params={"username": "alicex01", "password": "alicep01"}
        )
        assert r_xml.status_code == 200
        assert "Satellite Subchannel Live" in r_xml.text
        assert "Cable Five Morning" not in r_xml.text

        # Bob remains pinned to `cable_a` concurrently.
        r_bob_pa = await client.get(
          "/player_api.php",
          params={
            "username": "bobx0001",
            "password": "bobp0001",
            "action": "get_live_streams",
          },
        )
        assert r_bob_pa.status_code == 200
        assert [row["stream_id"] for row in r_bob_pa.json()] == [8101]

      # Non-redirect Xtream `/live` + chunked `/api/stream` MPEG-TS checks.
      async with new_test_session(base_url) as raw_sess:
        async with raw_sess.post(
          "/api/auth/login",
          json={"email": "alice@example.com", "password": "test_web_password"},
        ) as r_web_login:
          assert r_web_login.status == 200
        async with raw_sess.get("/api/stream/72001.ts") as r_ts:
          assert r_ts.status == 200
          chunk = await r_ts.content.readexactly(188)
          assert chunk[0] == 0x47
        await await_until(
          lambda: len(fake.stream_requests_by_user) >= 1,
          description="upstream fake TS request",
        )
        async with raw_sess.get(
          "/live/alicex01/alicep01/8206.ts",
          allow_redirects=False,
        ) as r_redir:
          assert r_redir.status == 302
          assert "/up_alice/up_alice_pw/8206.ts" in r_redir.headers["Location"]
    finally:
      await srv.stop()


def _multi_lineup_test_matcher(tmp_path: Path, name: str) -> ThreeBandMatcher:
  iptv_dir = make_mini_iptv_org_dir(
    tmp_path / name,
    extra_channels=[
      {
        "id": "FX.us",
        "name": "FX",
        "country": "US",
        "categories": ["entertainment"],
      },
      {
        "id": "FX.ca",
        "name": "FX Canada",
        "alt_names": ["FX"],
        "country": "CA",
        "categories": ["entertainment"],
      },
      {
        "id": "GolfChannel.us",
        "name": "Golf Channel",
        "alt_names": ["Golf Channel Canada"],
        "country": "US",
        "categories": ["sports"],
      },
      {
        "id": "ParamountNetwork.us",
        "name": "Paramount Network",
        "country": "US",
        "categories": ["entertainment"],
      },
      {
        "id": "History.us",
        "name": "History",
        "country": "US",
        "categories": ["documentary"],
      },
      {
        "id": "TeleQuebec.ca",
        "name": "Télé-Québec",
        "alt_names": ["Tele-Quebec"],
        "country": "CA",
        "categories": ["general"],
      },
    ],
    extra_feeds=[
      {"channel": "FX.us", "id": "Main", "is_main": True, "languages": ["eng"]},
      {"channel": "FX.ca", "id": "Main", "is_main": True, "languages": ["eng"]},
      {
        "channel": "GolfChannel.us",
        "id": "Main",
        "is_main": True,
        "languages": ["eng"],
      },
      {
        "channel": "ParamountNetwork.us",
        "id": "Main",
        "is_main": True,
        "languages": ["eng"],
      },
      {
        "channel": "History.us",
        "id": "Main",
        "is_main": True,
        "languages": ["eng"],
      },
      {
        "channel": "TeleQuebec.ca",
        "id": "Main",
        "is_main": True,
        "languages": ["fra"],
      },
    ],
  )
  return ThreeBandMatcher.from_store(IptvOrgStore(iptv_dir))


def test_multi_lineup_independent_matching_and_consensus_overlap(
  tmp_path: Path,
) -> None:
  """Verify two-sided multi-lineup join order-invariance and unique merge."""
  cfg = AppConfig(
    project_root=tmp_path,
    state=StateConfig(state_dir=tmp_path / "state"),
    validation=ValidationConfig(max_candidates_per_channel=5),
    lineup=LineupConfig(lineup_id="LU-US"),
  )
  matcher = _multi_lineup_test_matcher(tmp_path, "iptv_cons")

  lu_us = CableLineup(
    lineup_id="LU-US",
    provider="US Sat",
    market="US",
    postal_prefix="10001",
    channels=[
      LineupChannel(
        chno=248,
        channel_id="14321",
        gracenote_station_id="14321",
        name="FX",
        group="Entertainment",
        callsign="FX",
        language="en",
      ),
      LineupChannel(
        chno=218,
        channel_id="14899",
        gracenote_station_id="14899",
        name="Golf Channel",
        group="Sports",
        callsign="GOLF",
        language="en",
      ),
      LineupChannel(
        chno=241,
        channel_id="2001",
        gracenote_station_id="2001",
        name="Paramount Network",
        group="Entertainment",
        callsign="PARUS",
        language="en",
      ),
      LineupChannel(
        chno=290,
        channel_id="3001",
        gracenote_station_id="3001",
        name="History",
        group="Documentary",
        callsign="HIST",
        language="en",
      ),
    ],
  )
  lu_ca = CableLineup(
    lineup_id="LU-CA",
    provider="CA Fiber",
    market="Montréal, QC",
    postal_prefix="H3B",
    channels=[
      LineupChannel(
        chno=1285,
        channel_id="71190",
        gracenote_station_id="71190",
        name="FX Canada",
        group="Entertainment",
        callsign="FXC",
        language="en",
      ),
      LineupChannel(
        chno=1424,
        channel_id="14899",
        gracenote_station_id="14899",
        name="Golf Channel Canada",
        group="Sports",
        callsign="GOLF",
        language="en",
      ),
      LineupChannel(
        chno=1295,
        channel_id="2002",
        gracenote_station_id="2002",
        name="Paramount Network",
        group="Entertainment",
        callsign="PARCA",
        language="en",
      ),
      LineupChannel(
        chno=1401,
        channel_id="34313",
        gracenote_station_id="34313",
        name="TSN1",
        group="Sports",
        callsign="TSN1",
        language="en",
      ),
      LineupChannel(
        chno=1510,
        channel_id="3001",
        gracenote_station_id="3001",
        name="History",
        group="Documentary",
        callsign="HIST",
        language="en",
      ),
    ],
  )
  lu_uk = CableLineup(
    lineup_id="LU-THIRD",
    provider="Third Cable",
    market="Toronto, ON",
    postal_prefix="M5V",
    channels=[
      LineupChannel(
        chno=510,
        channel_id="3001",
        gracenote_station_id="3001",
        name="History",
        group="Documentary",
        callsign="HIST",
        language="en",
      ),
    ],
  )

  catalog = XtreamCatalog(
    account=XtreamAccountInfo(username="u"),
    categories={},
    streams=[
      XtreamStream(stream_id=801, name="US: FX HD", category_name="US"),
      XtreamStream(
        stream_id=802, name="CA EN: FX CANADA HD", category_name="CA"
      ),
      XtreamStream(
        stream_id=810, name="US: GOLF CHANNEL HD", category_name="US"
      ),
      XtreamStream(stream_id=811, name="FR: GOLF+ HD", category_name="FR"),
      XtreamStream(
        stream_id=902,
        name="US: PARAMOUNT NETWORK HD",
        category_name="US",
        epg_channel_id="PARUS.us",
      ),
      XtreamStream(
        stream_id=903, name="US: PARAMOUNT NETWORK RAW", category_name="US"
      ),
      XtreamStream(stream_id=920, name="CA EN: TSN 1 HD", category_name="CA"),
      XtreamStream(stream_id=921, name="CA EN: TSN 2 HD", category_name="CA"),
      XtreamStream(stream_id=930, name="US: HISTORY HD", category_name="US"),
      XtreamStream(
        stream_id=931, name="US: H2 HISTORY FHD", category_name="US"
      ),
    ],
  )

  side_a = SideACacheDocument(
    fingerprint="sa-cons",
    iptv_org_revision=matcher.revision,
    languages_digest="l1",
    overrides_digest="none",
    entries={
      "14321": SideACacheEntry(
        station_id="14321", status="matched", channel_id="FX.us", feed_id="Main"
      ),
      "71190": SideACacheEntry(
        station_id="71190", status="matched", channel_id="FX.ca", feed_id="Main"
      ),
      "14899": SideACacheEntry(
        station_id="14899",
        status="matched",
        channel_id="GolfChannel.us",
        feed_id="Main",
      ),
      "2001": SideACacheEntry(
        station_id="2001",
        status="matched",
        channel_id="ParamountNetwork.us",
        feed_id="Main",
      ),
      "2002": SideACacheEntry(
        station_id="2002",
        status="matched",
        channel_id="ParamountNetwork.us",
        feed_id="Main",
      ),
      "34313": SideACacheEntry(
        station_id="34313",
        status="matched",
        channel_id="TSN1.ca",
        feed_id="Main",
      ),
      "3001": SideACacheEntry(
        station_id="3001",
        status="matched",
        channel_id="History.us",
        feed_id="Main",
      ),
    },
  )
  side_b, _ = run_side_b_cached(
    catalog.streams, matcher=matcher, cache_path=tmp_path / "sb_cons.json"
  )

  doc_ab = reconcile_two_sided_mapping(
    None,
    [lu_us, lu_ca, lu_uk],
    catalog,
    cfg,
    side_a=side_a,
    side_b=side_b,
    matcher=matcher,
  )
  doc_ba = reconcile_two_sided_mapping(
    None,
    [lu_uk, lu_ca, lu_us],
    catalog,
    cfg,
    side_a=side_a,
    side_b=side_b,
    matcher=matcher,
  )

  assert doc_ab.channels["14321"].preferred_stream_id == 801
  assert doc_ab.channels["71190"].preferred_stream_id == 802
  assert doc_ab.channels["14899"].preferred_stream_id == 810
  assert doc_ab.channels["2001"].preferred_stream_id == 902
  assert doc_ab.channels["2002"].preferred_stream_id == 902
  assert doc_ab.channels["34313"].preferred_stream_id == 920
  assert doc_ab.channels["3001"].preferred_stream_id == 930

  # Permutation invariance across lineup ordering
  assert set(doc_ab.channels) == set(doc_ba.channels)
  for cid in doc_ab.channels:
    assert (
      doc_ab.channels[cid].preferred_stream_id
      == doc_ba.channels[cid].preferred_stream_id
    )
    assert [c.stream_id for c in doc_ab.channels[cid].candidates] == [
      c.stream_id for c in doc_ba.channels[cid].candidates
    ]
    assert [c.score for c in doc_ab.channels[cid].candidates] == [
      c.score for c in doc_ba.channels[cid].candidates
    ]


def test_multi_lineup_preserves_audio_language_mismatch_fallback(
  tmp_path: Path,
) -> None:
  """Keep ok=True audio-mismatch streams in multi-lineup candidates."""
  cfg = AppConfig(
    project_root=tmp_path,
    state=StateConfig(state_dir=tmp_path / "state"),
    validation=ValidationConfig(
      max_candidates_per_channel=5,
      check_audio_language=True,
    ),
    lineup=LineupConfig(lineup_id="LU-QC"),
  )
  matcher = _multi_lineup_test_matcher(tmp_path, "iptv_aud")
  lu_qc = CableLineup(
    lineup_id="LU-QC",
    provider="Provider QC",
    market="Montreal",
    postal_prefix="H3B",
    channels=[
      LineupChannel(
        chno=146,
        channel_id="id-tq",
        gracenote_station_id="id-tq",
        name="Télé-Québec",
        group="General",
        language="fr",
      ),
      LineupChannel(
        chno=147,
        channel_id="id-rdi",
        gracenote_station_id="id-rdi",
        name="ICI RDI",
        group="News",
        language="fr",
      ),
    ],
  )
  lu_on = CableLineup(
    lineup_id="LU-ON",
    provider="Provider ON",
    market="Ottawa",
    postal_prefix="K1A",
    channels=[
      LineupChannel(
        chno=246,
        channel_id="id-tq",
        gracenote_station_id="id-tq",
        name="Télé-Québec",
        group="General",
        language="fr",
      ),
      LineupChannel(
        chno=247,
        channel_id="id-rdi",
        gracenote_station_id="id-rdi",
        name="ICI RDI",
        group="News",
        language="fr",
      ),
    ],
  )
  catalog = XtreamCatalog(
    account=XtreamAccountInfo(username="u", max_connections=1),
    categories={},
    streams=[
      XtreamStream(stream_id=950, name="CA FR: TELE QUEBEC"),
      XtreamStream(stream_id=951, name="CA FR: ICI RDI HD"),
      XtreamStream(stream_id=952, name="CA FR: ICI RDI"),
      XtreamStream(stream_id=953, name="CA FR: ICI RDI FHD"),
    ],
  )
  shared_validation = {
    950: (
      "valid",
      ProbeResult(
        stream_id=950,
        url="http://example.invalid/950.ts",
        ok=True,
        audio_languages=["en"],
      ),
    ),
    951: (
      "valid",
      ProbeResult(
        stream_id=951,
        url="http://example.invalid/951.ts",
        ok=True,
        audio_languages=["fr"],
      ),
    ),
    952: (
      "valid",
      ProbeResult(
        stream_id=952,
        url="http://example.invalid/952.ts",
        ok=True,
        audio_languages=["en"],
      ),
    ),
    953: (
      "invalid",
      ProbeResult(
        stream_id=953,
        url="http://example.invalid/953.ts",
        ok=False,
        error="HTTP 404",
      ),
    ),
  }

  side_a = SideACacheDocument(
    fingerprint="sa-aud",
    iptv_org_revision=matcher.revision,
    languages_digest="l1",
    overrides_digest="none",
    entries={
      "id-tq": SideACacheEntry(
        station_id="id-tq",
        status="matched",
        channel_id="TeleQuebec.ca",
        feed_id="Main",
      ),
      "id-rdi": SideACacheEntry(
        station_id="id-rdi",
        status="matched",
        channel_id="ICIRDI.ca",
        feed_id="Main",
      ),
    },
  )
  side_b = SideBCacheDocument(
    fingerprint="sb-aud",
    iptv_org_revision=matcher.revision,
    languages_digest="l1",
    preprocess_digest="none",
    overrides_digest="none",
    entries={
      ("", "CA FR: TELE QUEBEC"): SideBCacheEntry(
        category_name="",
        stream_name="CA FR: TELE QUEBEC",
        status="matched",
        channel_id="TeleQuebec.ca",
        feed_id="Main",
      ),
      ("", "CA FR: ICI RDI HD"): SideBCacheEntry(
        category_name="",
        stream_name="CA FR: ICI RDI HD",
        status="matched",
        channel_id="ICIRDI.ca",
        feed_id="Main",
        tech_tags=("HD",),
      ),
      ("", "CA FR: ICI RDI"): SideBCacheEntry(
        category_name="",
        stream_name="CA FR: ICI RDI",
        status="matched",
        channel_id="ICIRDI.ca",
        feed_id="Main",
      ),
      ("", "CA FR: ICI RDI FHD"): SideBCacheEntry(
        category_name="",
        stream_name="CA FR: ICI RDI FHD",
        status="matched",
        channel_id="ICIRDI.ca",
        feed_id="Main",
        tech_tags=("FHD",),
      ),
    },
  )

  doc = reconcile_two_sided_mapping(
    None,
    [lu_qc, lu_on],
    catalog,
    cfg,
    side_a=side_a,
    side_b=side_b,
    matcher=matcher,
    shared_validation=shared_validation,
  )

  # Solo ok=True mismatch stream survives as last-resort working fallback.
  tq_slot = doc.channels["id-tq"]
  assert tq_slot.preferred_stream_id == 950
  assert len(tq_slot.candidates) == 1
  assert tq_slot.candidates[0].probe is not None
  assert tq_slot.candidates[0].probe.ok is True
  assert tq_slot.candidates[0].probe.audio_language_mismatch is True

  # Order: fr-compatible (951) > ok=True mismatch (952) > dead (953).
  rdi_slot = doc.channels["id-rdi"]
  assert rdi_slot.preferred_stream_id == 951
  assert [c.stream_id for c in rdi_slot.candidates] == [951, 952, 953]

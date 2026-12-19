"""Tests for the stateful pipeline phases and incremental tracking.

Covers monthly lineup, daily catalog, matching, candidate validation,
and M3U8 exports.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web

from bellhop.config import (
  AppConfig,
  LineupConfig,
  StateConfig,
  ValidationConfig,
  XtreamConfig,
)
from bellhop.pipeline.catalog_fetcher import (
  compute_catalog_diff,
  fetch_daily_iptv_catalog,
)
from bellhop.pipeline.iptv_org import IptvOrgStore
from bellhop.pipeline.lineup_loader import CableLineup, RawSdLineup
from bellhop.pipeline.lineup_retriever import (
  GracenoteLineupId,
  LineupRetrieverError,
  compute_raw_sd_diff,
  retrieve_raw_lineup,
)
from bellhop.pipeline.mapping_state import (
  CandidateRecord,
  ChannelMappingSlot,
  MappingDocument,
  MappingUpdateSummary,
  build_validation_plan,
  compute_catalog_membership_digest,
  mapping_document_to_mapped_channels,
  reconcile_two_sided_mapping,
  validate_mapping_candidates,
)
from bellhop.pipeline.matching import (
  JOIN_ALGO_VERSION,
  SideACacheDocument,
  SideACacheEntry,
  SideBCacheDocument,
  SideBCacheEntry,
  ThreeBandMatcher,
  is_backup_stream,
  join_two_sided_candidates,
  load_side_b_cache,
  run_side_b_cached,
)
from bellhop.pipeline.models import (
  LineupChannel,
  ProbeResult,
  XtreamAccountInfo,
  XtreamStream,
)
from bellhop.pipeline.providers.base import LineupProvider
from bellhop.pipeline.validator import StreamValidator
from bellhop.pipeline.xtream_exporter import build_xtream_export_bundle
from bellhop.xtream import XtreamCatalog
from tests.conftest import (
  make_mini_iptv_org_dir,
  make_mock_sd_lineup_payload,
  make_test_account,
)
from tests.http_mock import MockHttpServer


def _ts_payload(packets: int = 50) -> bytes:
  return (bytes([0x47, 0x40, 0x00, 0x10]) + b"\xff" * 184) * packets


def _slot_by_chno(doc: MappingDocument, chno: int) -> ChannelMappingSlot:
  return next(sl for sl in doc.channels.values() if sl.chno == chno)


class _StubSdProvider(LineupProvider):
  def __init__(self, payload: dict[str, object]) -> None:
    self.payload = payload
    self.calls = 0

  async def fetch_raw_lineup(
    self,
    lineup_id: str,
    *,
    postal_code: str = "",
  ) -> RawSdLineup:
    _ = postal_code
    self.calls += 1
    return RawSdLineup.from_payload(lineup_id, self.payload)


@pytest.mark.asyncio
async def test_gracenote_lineup_retriever_monthly_cadence_and_diff(
  tmp_path: Path,
) -> None:
  parsed = GracenoteLineupId.parse("can-0000002-x")
  assert parsed.raw_id == "CAN-0000002-X"
  assert parsed.country == "CAN"
  assert parsed.headend == "0000002"
  assert parsed.device == "X"

  with pytest.raises(LineupRetrieverError):
    GracenoteLineupId.parse("not_gracenote")

  cfg = AppConfig(
    project_root=tmp_path,
    lineup=LineupConfig(
      lineup_id="CAN-0000001-X",
      postal_code="H3B 1A1",
      refresh_days=30.0,
    ),
    state=StateConfig(state_dir=Path("state")),
  )
  stub = _StubSdProvider(make_mock_sd_lineup_payload())

  res1 = await retrieve_raw_lineup(cfg, provider=stub)
  assert not res1.from_cache
  assert stub.calls == 1
  assert res1.raw_lineup.lineup_id == "CAN-0000001-X"
  assert len(res1.diff.added_chnos) == 4

  # Second call within 30 days hits monthly state snapshot
  res2 = await retrieve_raw_lineup(cfg, provider=stub)
  assert res2.from_cache
  assert stub.calls == 1
  assert res2.raw_lineup.raw_digest == res1.raw_lineup.raw_digest

  # Verify LineupDiff detects added, removed, and modified dials
  raw_a = RawSdLineup.from_payload(
    "CAN-0000001-X",
    {
      "metadata": {"name": "Sample", "location": "City"},
      "stations": [
        {"stationID": "101", "name": "ICI Radio-Canada"},
        {"stationID": "102", "name": "Noovo"},
      ],
      "map": [
        {"stationID": "101", "channel": "1101"},
        {"stationID": "102", "channel": "1102"},
      ],
    },
  )
  raw_b = RawSdLineup.from_payload(
    "CAN-0000001-X",
    {
      "metadata": {"name": "Sample", "location": "City"},
      "stations": [
        {"stationID": "101", "name": "ICI Radio-Canada Télé"},
        {"stationID": "108", "name": "RDS"},
      ],
      "map": [
        {"stationID": "101", "channel": "1101"},
        {"stationID": "108", "channel": "1108"},
      ],
    },
  )
  diff = compute_raw_sd_diff(raw_a, raw_b)
  assert diff.added_chnos == [1108]
  assert diff.removed_chnos == [1102]
  assert diff.modified_chnos == [1101]


@pytest.mark.asyncio
async def test_daily_iptv_fetcher_cadence_and_diff(tmp_path: Path) -> None:
  s1 = [
    XtreamStream(
      stream_id=1, name="CA FR: RDS", category_name="CA", epg_channel_id=""
    ),
    XtreamStream(
      stream_id=2,
      name="CA FR: TVA",
      category_name="CA",
      epg_channel_id="TVA.ca",
    ),
  ]
  s2 = [
    XtreamStream(
      stream_id=1,
      name="CA FR: RDS HD",
      category_name="CA",
      epg_channel_id="RDS.ca",
    ),
    XtreamStream(
      stream_id=3,
      name="CA: TSN 2 FHD",
      category_name="CA",
      epg_channel_id="TSN2.ca",
    ),
  ]
  cdiff = compute_catalog_diff(s1, s2)
  assert cdiff.added_stream_ids == [3]
  assert cdiff.removed_stream_ids == [2]
  assert cdiff.renamed_stream_ids == [1]

  calls = {"n": 0}

  def api_handler(request: web.Request) -> web.Response:
    calls["n"] += 1
    action = request.query.get("action")
    if action is None:
      return web.json_response(
        {
          "user_info": {
            "username": "u",
            "auth": 1,
            "status": "Active",
            "max_connections": "1",
          }
        }
      )
    if action == "get_live_categories":
      return web.json_response(
        [{"category_id": "1", "category_name": "CA| FR"}]
      )
    return web.json_response(
      [
        {
          "stream_id": 10,
          "name": "CA FR: RDS HD",
          "category_id": "1",
          "epg_channel_id": "RDS.ca",
        }
      ]
    )

  cfg = AppConfig(
    project_root=tmp_path,
    accounts=(make_test_account(upstream_username="u", upstream_password="p"),),
    xtream=XtreamConfig(
      server_url="http://panel.example",
      cache_ttl_hours=24.0,
    ),
    state=StateConfig(state_dir=Path("state")),
  )

  async with MockHttpServer(api_handler) as mock, mock.new_session() as client:
    r1 = await fetch_daily_iptv_catalog(cfg, client=client)
    assert not r1.from_cache
    assert calls["n"] == 3

    # Subsequent run within 24h reuses daily snapshot with 0 HTTP calls
    r2 = await fetch_daily_iptv_catalog(cfg, client=client)
    assert r2.from_cache
    assert calls["n"] == 3


def test_matcher_prefers_higher_quality_and_ignores_native_epg(
  tmp_path: Path,
) -> None:
  ch_noovo = LineupChannel(
    chno=1102,
    sd_chno=102,
    name="Noovo (Montréal)",
    callsign="CFJP",
    tvg_id="CFJP.ca",
    group="Francophone",
    language="fr",
  )
  ch_se4 = LineupChannel(
    chno=1164,
    sd_chno=164,
    name="Super Écran 4",
    tvg_id="SuperEcran4.ca",
    group="Cinéma",
    language="fr",
  )
  ch_telemag = LineupChannel(
    chno=1119,
    sd_chno=119,
    name="Télé-Mag",
    tvg_id="TeleMag.ca",
    group="Francophone",
    language="fr",
  )

  streams = [
    XtreamStream(
      stream_id=1,
      name="CA FR: NOOVO SD",
      category_name="CA| FR",
      epg_channel_id="",
    ),
    XtreamStream(
      stream_id=2,
      name="CA FR: NOOVO HD",
      category_name="CA| FR",
      epg_channel_id="Noovo.ca",
    ),
    XtreamStream(
      stream_id=3,
      name="CA FR: NOOVO FHD 60FPS",
      category_name="CA| FR",
      epg_channel_id="",
    ),
    # Mislabeled EPG from real provider panel
    XtreamStream(
      stream_id=412880,
      name="CA FR: SUPER ECRAN 4",
      category_name="CA| FR",
      epg_channel_id="Telemag.ca",
    ),
    XtreamStream(
      stream_id=412881,
      name="CA FR: SUPER ECRAN 4 HD",
      category_name="CA| FR",
      epg_channel_id="",
    ),
  ]

  iptv_dir = make_mini_iptv_org_dir(
    tmp_path / "iptv_rank",
    extra_channels=[
      {"id": "Noovo.ca", "name": "Noovo", "country": "CA"},
      {"id": "SuperEcran4.ca", "name": "Super Ecran 4", "country": "CA"},
      {"id": "TeleMag.ca", "name": "Tele-Mag", "country": "CA"},
    ],
    extra_feeds=[
      {
        "channel": "Noovo.ca",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "languages": ["fra"],
      },
      {
        "channel": "SuperEcran4.ca",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "languages": ["fra"],
      },
      {
        "channel": "TeleMag.ca",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "languages": ["fra"],
      },
    ],
  )
  matcher = ThreeBandMatcher.from_store(IptvOrgStore(iptv_dir))
  side_a = SideACacheDocument(
    fingerprint="sa-rank",
    iptv_org_revision="mini-test-rev",
    languages_digest="l1",
    overrides_digest="none",
    entries={
      ch_noovo.channel_id: SideACacheEntry(
        station_id=ch_noovo.channel_id,
        status="matched",
        channel_id="Noovo.ca",
        feed_id="Main",
      ),
      ch_se4.channel_id: SideACacheEntry(
        station_id=ch_se4.channel_id,
        status="matched",
        channel_id="SuperEcran4.ca",
        feed_id="Main",
      ),
      ch_telemag.channel_id: SideACacheEntry(
        station_id=ch_telemag.channel_id,
        status="matched",
        channel_id="TeleMag.ca",
        feed_id="Main",
      ),
    },
  )
  side_b, _ = run_side_b_cached(
    streams,
    matcher=matcher,
    cache_path=tmp_path / "sb_rank.json",
  )
  joined = join_two_sided_candidates(
    [ch_noovo, ch_se4, ch_telemag],
    streams,
    side_a=side_a,
    side_b=side_b,
    matcher=matcher,
    invalid_by_cid={},
    globally_invalid_ids=set(),
    prior_validation={},
  )
  noovo_cands = joined[ch_noovo.channel_id]
  assert [c.stream.stream_id for c in noovo_cands] == [3, 2, 1]
  assert all("native_epg" not in c.reasons for c in noovo_cands)
  assert noovo_cands[0].quality_tier == "fhd"
  assert noovo_cands[2].quality_tier == "sd"

  # Télé-Mag must NOT match SUPER ECRAN 4 despite epg_channel_id="Telemag.ca"
  assert joined[ch_telemag.channel_id] == []

  # Super Écran 4 prefers #412881 (HD, no EPG) over #412880 (unknown tier,
  # bogus EPG)
  se4_cands = joined[ch_se4.channel_id]
  assert se4_cands[0].stream.stream_id == 412881


def test_join_two_sided_prefers_primary_name_over_alt_and_band3_on_tie(
  tmp_path: Path,
) -> None:
  iptv_dir = make_mini_iptv_org_dir(
    tmp_path / "iptv_precision",
    extra_channels=[
      {
        "id": "CartoonNetwork.ca",
        "name": "Cartoon Network",
        "alt_names": ["Teletoon"],
        "country": "CA",
      },
      {
        "id": "Boomerang.ca",
        "name": "Boomerang",
        "alt_names": ["Cartoon Network Classic"],
        "country": "CA",
      },
    ],
    extra_feeds=[
      {
        "channel": "CartoonNetwork.ca",
        "id": "SD",
        "name": "SD",
        "is_main": True,
        "broadcast_area": ["c/CA"],
        "languages": ["eng"],
      },
      {
        "channel": "Boomerang.ca",
        "id": "SD",
        "name": "SD",
        "is_main": True,
        "broadcast_area": ["c/CA"],
        "languages": ["eng"],
      },
    ],
  )
  matcher = ThreeBandMatcher.from_store(IptvOrgStore(iptv_dir))

  ch_cn = LineupChannel(
    chno=555,
    name="Cartoon Network Canada",
    group="Kids",
    language="en",
    channel_id="17563",
    gracenote_station_id="17563",
    callsign="CRTSP",
  )
  ch_boom = LineupChannel(
    chno=556,
    name="Boomerang Canada",
    group="Kids",
    language="en",
    channel_id="17564",
    gracenote_station_id="17564",
    callsign="BOOM",
  )
  side_a = SideACacheDocument(
    fingerprint="sa-precision",
    iptv_org_revision="mini-test-rev",
    languages_digest="l1",
    overrides_digest="none",
    entries={
      "17563": SideACacheEntry(
        station_id="17563",
        status="matched",
        channel_id="CartoonNetwork.ca",
        feed_id="SD",
      ),
      "17564": SideACacheEntry(
        station_id="17564",
        status="matched",
        channel_id="Boomerang.ca",
        feed_id="SD",
      ),
    },
  )

  # Lower stream_id uses alt_name ("Teletoon") and Band3 ("Tele Toon East"),
  # while equal-quality primary-name stream has a higher stream_id.
  streams = [
    XtreamStream(stream_id=10, name="CA EN: TELETOON"),
    XtreamStream(stream_id=20, name="CA: TELE TOON EAST"),
    XtreamStream(stream_id=30, name="CA: CARTOON NETWORK"),
    # Higher quality tier (+5 HD vs unknown) still beats unknown primary.
    XtreamStream(stream_id=40, name="CA EN: CARTOON NETWORK CLASSIC HD"),
    XtreamStream(stream_id=50, name="CA: BOOMERANG"),
  ]
  side_b, _ = run_side_b_cached(
    streams, matcher=matcher, cache_path=tmp_path / "sb_precision.json"
  )
  assert side_b.entries[("", "CA EN: TELETOON")].step == "L1_exact_alt_active"
  assert side_b.entries[("", "CA: CARTOON NETWORK")].step == (
    "L0_exact_primary_active"
  )
  assert (side_b.entries[("", "CA: TELE TOON EAST")].band or "").startswith(
    "Band3"
  )

  joined = join_two_sided_candidates(
    [ch_cn, ch_boom],
    streams,
    side_a=side_a,
    side_b=side_b,
    matcher=matcher,
    invalid_by_cid={},
    globally_invalid_ids=set(),
    prior_validation={},
  )
  assert [c.stream.stream_id for c in joined["17563"]] == [30, 10, 20]
  assert "match:primary" in joined["17563"][0].reasons
  assert "match:alt" in joined["17563"][1].reasons
  assert "match:band3" in joined["17563"][2].reasons
  assert joined["17564"][0].stream.stream_id == 40


def _build_incremental_env(
  tmp_path: Path,
) -> tuple[ThreeBandMatcher, SideACacheDocument]:
  iptv_dir = make_mini_iptv_org_dir(
    tmp_path / "iptv_inc",
    extra_channels=[
      {
        "id": "TSN2.ca",
        "name": "TSN2",
        "alt_names": ["TSN 2"],
        "country": "CA",
      },
      {"id": "LCN.ca", "name": "LCN", "country": "CA"},
    ],
    extra_feeds=[
      {
        "channel": "TSN2.ca",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "broadcast_area": ["c/CA"],
        "languages": ["eng"],
      },
      {
        "channel": "LCN.ca",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "broadcast_area": ["c/CA"],
        "languages": ["fra"],
      },
    ],
  )
  matcher = ThreeBandMatcher.from_store(IptvOrgStore(iptv_dir))
  side_a = SideACacheDocument(
    fingerprint="sa-inc",
    iptv_org_revision="mini-test-rev",
    languages_digest="l1",
    overrides_digest="none",
    entries={
      "1108": SideACacheEntry(
        station_id="1108", status="matched", channel_id="RDS.ca", feed_id="Main"
      ),
      "1201": SideACacheEntry(
        station_id="1201",
        status="matched",
        channel_id="CFCF.ca",
        feed_id="Main",
      ),
      "1402": SideACacheEntry(
        station_id="1402",
        status="matched",
        channel_id="TSN2.ca",
        feed_id="Main",
      ),
      "1115": SideACacheEntry(
        station_id="1115", status="matched", channel_id="LCN.ca", feed_id="Main"
      ),
    },
  )
  return matcher, side_a


def test_incremental_rough_mapping_updates(tmp_path: Path) -> None:
  cfg = AppConfig(project_root=tmp_path)
  matcher, side_a = _build_incremental_env(tmp_path)
  lineup_v1 = CableLineup(
    provider="Sample Fiber TV",
    market="Montréal, QC",
    postal_prefix="H3B",
    channels=[
      LineupChannel(
        chno=1108,
        name="RDS",
        group="Sports",
        language="fr",
        gracenote_station_id="1108",
      ),
      LineupChannel(
        chno=1201,
        name="CTV (Montréal)",
        group="EN",
        language="en",
        gracenote_station_id="1201",
      ),
      LineupChannel(
        chno=1402,
        name="TSN2",
        group="Sports",
        language="en",
        gracenote_station_id="1402",
      ),
    ],
  )
  cat_day1 = XtreamCatalog(
    account=XtreamAccountInfo(username="u", max_connections=1),
    categories={},
    streams=[
      XtreamStream(
        stream_id=10, name="CA FR: RDS", category_name="CA", epg_channel_id=""
      ),
      XtreamStream(
        stream_id=20,
        name="CA: CTV MONTREAL HD",
        category_name="CA",
        epg_channel_id="CFCF.ca",
      ),
      XtreamStream(
        stream_id=30, name="CA: TSN 2 HD", category_name="CA", epg_channel_id=""
      ),
    ],
  )

  sb_path = tmp_path / "sb_inc.json"
  sb1, _ = run_side_b_cached(
    cat_day1.streams, matcher=matcher, cache_path=sb_path
  )

  # Run 1: empty initial mapping
  doc1 = reconcile_two_sided_mapping(
    MappingDocument.empty(),
    lineup_v1,
    cat_day1,
    cfg,
    side_a=side_a,
    side_b=sb1,
    matcher=matcher,
    side_a_recomputed=True,
    side_b_recomputed=True,
  )
  assert doc1.last_summary.was_empty_initial_run is True
  assert doc1.last_summary.new_slots == 3
  assert _slot_by_chno(doc1, 1108).preferred_stream_id == 10

  # Run 2: identical catalog & lineup -> all 3 unchanged (fast path!)
  sb2, sb2_rec = run_side_b_cached(
    cat_day1.streams, matcher=matcher, cache_path=sb_path
  )
  assert not sb2_rec
  doc2 = reconcile_two_sided_mapping(
    doc1,
    lineup_v1,
    cat_day1,
    cfg,
    side_a=side_a,
    side_b=sb2,
    matcher=matcher,
    side_a_recomputed=False,
    side_b_recomputed=sb2_rec,
  )
  assert doc2.last_summary.was_empty_initial_run is False
  assert doc2.last_summary.unchanged_slots == 3
  assert doc2.last_summary.fast_path == "unchanged"

  # Run 3:
  # - RDS gets a new FHD + native EPG stream (#11) -> upgraded!
  # - TSN2's old stream (#30) disappears, replaced by #31 -> replaced_missing!
  # - Lineup drops 1201 and adds 1115 LCN -> removed_lineup_chnos=[1201],
  # new_slots=1!
  lineup_v2 = CableLineup(
    provider="Sample Fiber TV",
    market="Montréal, QC",
    postal_prefix="H3B",
    channels=[
      LineupChannel(
        chno=1108,
        name="RDS",
        group="Sports",
        language="fr",
        gracenote_station_id="1108",
      ),
      LineupChannel(
        chno=1115,
        name="LCN",
        group="News",
        language="fr",
        gracenote_station_id="1115",
      ),
      LineupChannel(
        chno=1402,
        name="TSN2",
        group="Sports",
        language="en",
        gracenote_station_id="1402",
      ),
    ],
  )
  cat_day2 = XtreamCatalog(
    account=XtreamAccountInfo(username="u", max_connections=1),
    categories={},
    streams=[
      XtreamStream(
        stream_id=10, name="CA FR: RDS", category_name="CA", epg_channel_id=""
      ),
      XtreamStream(
        stream_id=11,
        name="CA FR: RDS FHD 60FPS",
        category_name="CA",
        epg_channel_id="RDS.ca",
      ),
      XtreamStream(
        stream_id=31,
        name="CA: TSN 2 HD",
        category_name="CA",
        epg_channel_id="TSN2.ca",
      ),
      XtreamStream(
        stream_id=40,
        name="CA FR: LCN HD",
        category_name="CA",
        epg_channel_id="LCN.ca",
      ),
    ],
  )

  sb3, sb3_rec = run_side_b_cached(
    cat_day2.streams, matcher=matcher, cache_path=sb_path
  )
  doc3 = reconcile_two_sided_mapping(
    doc2,
    lineup_v2,
    cat_day2,
    cfg,
    side_a=side_a,
    side_b=sb3,
    matcher=matcher,
    side_a_recomputed=False,
    side_b_recomputed=sb3_rec,
  )
  assert doc3.last_summary.removed_lineup_chnos == [1201]
  assert _slot_by_chno(doc3, 1108).change_status == "upgraded"
  assert _slot_by_chno(doc3, 1108).preferred_stream_id == 11
  assert _slot_by_chno(doc3, 1402).change_status == "replaced_missing"
  assert _slot_by_chno(doc3, 1402).preferred_stream_id == 31
  assert _slot_by_chno(doc3, 1115).change_status == "new"
  assert _slot_by_chno(doc3, 1115).preferred_stream_id == 40


@pytest.mark.asyncio
async def test_candidate_only_validation_and_xtream_export(
  tmp_path: Path,
) -> None:
  lineup = CableLineup(
    lineup_id="CAN-0000001-X",
    provider="Sample Fiber TV",
    market="Montréal, QC",
    postal_prefix="H3B",
    channels=[
      LineupChannel(
        chno=1101,
        sd_chno=101,
        name="ICI Radio-Canada Télé (Montréal)",
        tvg_id="ICITeleMontreal.ca",
        group="Francophone",
        language="fr",
      )
    ],
  )

  # 200 unrelated raw streams + 2 candidate streams for 1101
  unrelated = [
    XtreamStream(
      stream_id=5000 + i, name=f"AR: RANDOM CHANNEL {i}", category_name="AR"
    )
    for i in range(200)
  ]
  cands = [
    XtreamStream(
      stream_id=901,
      name="CA FR: ICI RADIO-CANADA MONTREAL FHD",
      category_name="CA",
      epg_channel_id="ICITeleMontreal.ca",
    ),
    XtreamStream(
      stream_id=902,
      name="CA FR: ICI RADIO-CANADA MONTREAL HD",
      category_name="CA",
      epg_channel_id="ICITeleMontreal.ca",
    ),
  ]
  catalog = XtreamCatalog(
    account=XtreamAccountInfo(username="u", max_connections=1),
    categories={},
    streams=unrelated + cands,
  )

  cfg = AppConfig(
    project_root=tmp_path,
    accounts=(make_test_account(upstream_username="u", upstream_password="p"),),
    xtream=XtreamConfig(server_url="provider.example"),
    validation=ValidationConfig(),
  )

  matcher = ThreeBandMatcher.from_store(
    IptvOrgStore(make_mini_iptv_org_dir(tmp_path / "iptv_val"))
  )
  sa = SideACacheDocument(
    fingerprint="sa-val",
    iptv_org_revision="mini-test-rev",
    languages_digest="l1",
    overrides_digest="none",
    entries={
      lineup.channels[0].channel_id: SideACacheEntry(
        station_id=lineup.channels[0].channel_id,
        status="matched",
        channel_id="ICITeleMontreal.ca",
        feed_id="Main",
      )
    },
  )
  sb, _ = run_side_b_cached(
    catalog.streams, matcher=matcher, cache_path=tmp_path / "sb_val.json"
  )
  doc = reconcile_two_sided_mapping(
    None,
    lineup,
    catalog,
    cfg,
    side_a=sa,
    side_b=sb,
    matcher=matcher,
  )
  # Candidate pool contains ONLY the 2 matched streams (99% reduction from 202
  # raw streams!)
  assert doc.unique_candidate_stream_ids() == {901, 902}

  probed_urls: list[str] = []
  ts_data = _ts_payload(40)

  def mock_stream(req: web.Request) -> web.Response:
    probed_urls.append(str(req.url))
    if req.path.endswith("/901.ts"):
      return web.Response(status=503, text="Offline")
    if req.path.endswith("/902.ts"):
      return web.Response(
        status=200, headers={"Content-Type": "video/mp2t"}, body=ts_data
      )
    return web.Response(status=404)

  async with MockHttpServer(mock_stream) as mock:
    validator = StreamValidator(
      cfg,
      catalog.account,
      session_factory=mock.session_factory,
      inter_probe_delay_sec=0.0,
      min_bytes_to_read=2048,
      use_ffprobe=False,
    )
    count = await validate_mapping_candidates(
      doc, lineup, cfg, catalog.account, validator=validator
    )
    assert count == 2
    assert len(probed_urls) == 2
    assert _slot_by_chno(doc, 1101).preferred_stream_id == 902
    assert _slot_by_chno(doc, 1101).preferred_source == "validated"

    # Re-reconcile on next day with no changes + run
    # validate_mapping_candidates:
    # should perform ZERO probes because 1101 is validated & unchanged!
    doc_day2 = reconcile_two_sided_mapping(
      doc,
      lineup,
      catalog,
      cfg,
      side_a=sa,
      side_b=sb,
      matcher=matcher,
      side_a_recomputed=False,
      side_b_recomputed=False,
    )
    validator2 = StreamValidator(
      cfg,
      catalog.account,
      session_factory=mock.session_factory,
      inter_probe_delay_sec=0.0,
      min_bytes_to_read=2048,
      use_ffprobe=False,
    )
    count2 = await validate_mapping_candidates(
      doc_day2,
      lineup,
      cfg,
      catalog.account,
      validator=validator2,
    )
    assert count2 == 0
    assert len(probed_urls) == 2

  # Phase (5): Exported Xtream bundle preserves native epg_channel_id
  # ("ICITeleMontreal.ca") while omitting raw upstream credentials!
  mapped_list = mapping_document_to_mapped_channels(doc_day2, lineup)
  bundle = build_xtream_export_bundle(lineup, mapped_list, cfg)
  assert [s.num for s in bundle.streams] == [1101]
  assert bundle.streams[0].stream_id == 1101
  assert bundle.streams[0].guide.upstream_stream_id == 902
  assert bundle.streams[0].guide.upstream_epg_channel_id == "ICITeleMontreal.ca"
  assert bundle.streams[0].epg_channel_id == "ICITeleMontreal.ca"
  assert bundle.streams[0].direct_source == ""
  assert bundle.streams[0].guide.sd_chno is None
  assert bundle.streams[0].guide.fallback_stream_ids == [901]
  assert bundle.server_info["xmltv_url"] == ""


def test_probe_result_probed_quality_tier_and_is_backup_stream() -> None:
  """Verify measured resolution tiers and backup-tag detection helpers."""
  assert (
    ProbeResult(
      stream_id=1, url="", ok=False, width=1920, height=1080
    ).probed_quality_tier
    is None
  )
  assert ProbeResult(stream_id=2, url="", ok=True).probed_quality_tier is None
  assert (
    ProbeResult(
      stream_id=3, url="", ok=True, width=3840, height=2160
    ).probed_quality_tier
    == "4k"
  )
  assert (
    ProbeResult(
      stream_id=4, url="", ok=True, width=1920, height=1080
    ).probed_quality_tier
    == "fhd"
  )
  assert (
    ProbeResult(
      stream_id=5, url="", ok=True, width=1440, height=1080
    ).probed_quality_tier
    == "fhd"
  )
  assert (
    ProbeResult(
      stream_id=6, url="", ok=True, width=1280, height=720
    ).probed_quality_tier
    == "hd"
  )
  assert (
    ProbeResult(
      stream_id=7, url="", ok=True, width=720, height=576
    ).probed_quality_tier
    == "sd"
  )
  assert (
    ProbeResult(
      stream_id=8, url="", ok=True, width=640, height=360
    ).probed_quality_tier
    == "sd"
  )

  assert is_backup_stream([], "CA: TSN 1 ⁽ᴮᴷ⁾ ᴿᴬᵂ") is True
  assert is_backup_stream(["(BK)"], "CA: TSN 2 RAW") is True
  assert is_backup_stream([], "CA EN: CP24 HD (R) BACKUP") is True
  assert is_backup_stream([], "US: ESPN [ALT2]") is True
  assert is_backup_stream([], "Soccer: OL Lyonnes vs. BK Hacken FF") is False
  assert is_backup_stream([], "US: ALTITUDE SPORTS FHD") is False


def test_join_two_sided_prefers_probed_resolution_fps_and_demotes_backups(
  tmp_path: Path,
) -> None:
  """Verify probe-first resolution/FPS ranking, backup demotion, & 4K gate."""
  iptv_dir = make_mini_iptv_org_dir(
    tmp_path / "iptv_quality",
    extra_channels=[
      {"id": "AMC.us", "name": "AMC", "country": "US"},
      {"id": "TSN1.ca", "name": "TSN 1", "country": "CA"},
      {"id": "SportsnetOne.ca", "name": "Sportsnet One", "country": "CA"},
    ],
    extra_feeds=[
      {"channel": "AMC.us", "id": "SD", "name": "SD", "is_main": True},
      {"channel": "TSN1.ca", "id": "SD", "name": "SD", "is_main": True},
      {
        "channel": "SportsnetOne.ca",
        "id": "SD",
        "name": "SD",
        "is_main": True,
      },
    ],
  )
  matcher = ThreeBandMatcher.from_store(IptvOrgStore(iptv_dir))

  ch_amc = LineupChannel(
    chno=254,
    channel_id="amc_hd",
    gracenote_station_id="gn_amc",
    name="AMC HD",
    group="Movies",
    language="en",
    is_hd=True,
  )
  ch_tsn = LineupChannel(
    chno=1401,
    channel_id="tsn1_hd",
    gracenote_station_id="gn_tsn1",
    name="TSN HD",
    group="Sports",
    language="en",
    is_hd=True,
  )
  ch_sn1_hd = LineupChannel(
    chno=1409,
    channel_id="sn1_hd",
    gracenote_station_id="gn_sn1",
    name="Sportsnet One HD",
    group="Sports",
    language="en",
    is_hd=True,
  )
  ch_sn1_4k = LineupChannel(
    chno=1396,
    channel_id="sn1_4k",
    gracenote_station_id="gn_sn1_4k",
    name="Sportsnet One 4K",
    group="Sports",
    language="en",
    is_hd=True,
    is_4k=True,
  )

  streams = [
    # AMC: #101 claims "4K" but probed 576p25 -> must lose to unprobed #102 HD,
    # and #103 (probed 1080p60) must outrank unprobed #104 (claims "4K")!
    XtreamStream(stream_id=101, name="CA EN: AMC 4K", category_name="CA"),
    XtreamStream(stream_id=102, name="US: AMC HD", category_name="US"),
    # TSN1: #201 is (BK) probed 360p30 + RAW -> loses to unprobed primary #203
    XtreamStream(stream_id=201, name="CA: TSN 1 ⁽ᴮᴷ⁾ ᴿᴬᵂ", category_name="CA"),
    XtreamStream(stream_id=202, name="CA: TSN 1 60FPS", category_name="CA"),
    XtreamStream(stream_id=203, name="CA: TSN 1 ᴿᴬᵂ", category_name="CA"),
    XtreamStream(stream_id=204, name="CA: TSN 1 HD", category_name="CA"),
    # Sportsnet One: #301 claims "4K" but probed 1920x1080@59.94; #302 is HD.
    XtreamStream(
      stream_id=301, name="CA EN: SPORTSNET ONE 4K", category_name="CA"
    ),
    XtreamStream(
      stream_id=302, name="CA EN: SPORTSNET ONE HD", category_name="CA"
    ),
  ]

  side_a = SideACacheDocument(
    fingerprint="sa_q",
    iptv_org_revision="mini-test-rev",
    languages_digest="l1",
    overrides_digest="none",
    entries={
      "gn_amc": SideACacheEntry(
        station_id="gn_amc", status="matched", channel_id="AMC.us", feed_id="SD"
      ),
      "gn_tsn1": SideACacheEntry(
        station_id="gn_tsn1",
        status="matched",
        channel_id="TSN1.ca",
        feed_id="SD",
      ),
      "gn_sn1": SideACacheEntry(
        station_id="gn_sn1",
        status="matched",
        channel_id="SportsnetOne.ca",
        feed_id="SD",
      ),
      "gn_sn1_4k": SideACacheEntry(
        station_id="gn_sn1_4k",
        status="matched",
        channel_id="SportsnetOne.ca",
        feed_id="SD",
      ),
    },
  )
  side_b = SideBCacheDocument(
    fingerprint="sb_q",
    iptv_org_revision="mini-test-rev",
    languages_digest="l1",
    preprocess_digest="none",
    overrides_digest="none",
    entries={
      ("CA", "CA EN: AMC 4K"): SideBCacheEntry(
        category_name="CA",
        stream_name="CA EN: AMC 4K",
        status="matched",
        channel_id="AMC.us",
        feed_id="SD",
        tech_tags=("4K",),
      ),
      ("US", "US: AMC HD"): SideBCacheEntry(
        category_name="US",
        stream_name="US: AMC HD",
        status="matched",
        channel_id="AMC.us",
        feed_id="SD",
        tech_tags=("HD",),
      ),
      ("CA", "CA: TSN 1 ⁽ᴮᴷ⁾ ᴿᴬᵂ"): SideBCacheEntry(
        category_name="CA",
        stream_name="CA: TSN 1 ⁽ᴮᴷ⁾ ᴿᴬᵂ",
        status="matched",
        channel_id="TSN1.ca",
        feed_id="SD",
        tech_tags=("(BK)", "RAW"),
      ),
      ("CA", "CA: TSN 1 60FPS"): SideBCacheEntry(
        category_name="CA",
        stream_name="CA: TSN 1 60FPS",
        status="matched",
        channel_id="TSN1.ca",
        feed_id="SD",
        tech_tags=("60FPS",),
      ),
      ("CA", "CA: TSN 1 ᴿᴬᵂ"): SideBCacheEntry(
        category_name="CA",
        stream_name="CA: TSN 1 ᴿᴬᵂ",
        status="matched",
        channel_id="TSN1.ca",
        feed_id="SD",
        tech_tags=("RAW",),
      ),
      ("CA", "CA: TSN 1 HD"): SideBCacheEntry(
        category_name="CA",
        stream_name="CA: TSN 1 HD",
        status="matched",
        channel_id="TSN1.ca",
        feed_id="SD",
        tech_tags=("HD",),
      ),
      ("CA", "CA EN: SPORTSNET ONE 4K"): SideBCacheEntry(
        category_name="CA",
        stream_name="CA EN: SPORTSNET ONE 4K",
        status="matched",
        channel_id="SportsnetOne.ca",
        feed_id="SD",
        tech_tags=("4K",),
      ),
      ("CA", "CA EN: SPORTSNET ONE HD"): SideBCacheEntry(
        category_name="CA",
        stream_name="CA EN: SPORTSNET ONE HD",
        status="matched",
        channel_id="SportsnetOne.ca",
        feed_id="SD",
        tech_tags=("HD",),
      ),
    },
  )

  prior_validation: dict[int, tuple[str, ProbeResult | None]] = {
    101: (
      "valid",
      ProbeResult(
        stream_id=101, url="", ok=True, width=720, height=576, fps=25.0
      ),
    ),
    201: (
      "valid",
      ProbeResult(
        stream_id=201,
        url="",
        ok=True,
        width=640,
        height=360,
        fps=30.0,
        audio_languages=["en"],
      ),
    ),
    202: (
      "valid",
      ProbeResult(
        stream_id=202, url="", ok=True, width=1280, height=720, fps=30.0
      ),
    ),
    204: (
      "valid",
      ProbeResult(
        stream_id=204, url="", ok=True, width=1920, height=1080, fps=59.94
      ),
    ),
    301: (
      "valid",
      ProbeResult(
        stream_id=301, url="", ok=True, width=1920, height=1080, fps=59.94
      ),
    ),
  }

  joined = join_two_sided_candidates(
    [ch_amc, ch_tsn, ch_sn1_hd, ch_sn1_4k],
    streams,
    side_a=side_a,
    side_b=side_b,
    matcher=matcher,
    invalid_by_cid={},
    globally_invalid_ids=set(),
    prior_validation=prior_validation,
  )

  # AMC: unprobed HD (#102) beats fake-4K probed 576p (#101); #101 shows "sd".
  amc_cands = joined["amc_hd"]
  assert [c.stream.stream_id for c in amc_cands] == [102, 101]
  assert amc_cands[1].quality_tier == "sd"

  # TSN1: #204 (probed 1080p60) > #202 (probed 720p30; bogus 60FPS ignored)
  # > #203 (unprobed primary RAW) > #201 ((BK) probed 360p30, RAW omitted).
  tsn_cands = joined["tsn1_hd"]
  assert [c.stream.stream_id for c in tsn_cands] == [204, 202, 203, 201]
  assert tsn_cands[0].quality_tier == "fhd"
  assert "probed:hfr" in tsn_cands[0].reasons
  assert "tech:60fps" not in tsn_cands[1].reasons
  assert "tech:backup" in tsn_cands[3].reasons
  assert "tech:raw" not in tsn_cands[3].reasons
  assert "quality:probed_sd_low" in tsn_cands[3].reasons

  # Sportsnet One 4K rejects probed-1080p #301 and unprobed non-4K #302 -> [].
  assert joined["sn1_4k"] == []
  # Sportsnet One HD keeps #301 (1080p@59.94, updated quality_tier="fhd")!
  sn1_hd_cands = joined["sn1_hd"]
  assert sn1_hd_cands[0].stream.stream_id == 301
  assert sn1_hd_cands[0].quality_tier == "fhd"
  assert sn1_hd_cands[0].score > sn1_hd_cands[1].score


@pytest.mark.asyncio
async def test_fallback_overrides_and_normal_override_precision_ranking(
  tmp_path: Path,
) -> None:
  """Verify fallback overrides sort behind native streams and ties hold."""
  iptv_dir = make_mini_iptv_org_dir(
    tmp_path / "iptv_fb",
    extra_channels=[
      {"id": "WNetwork.ca", "name": "W Network", "country": "CA"},
      {"id": "StarzEncore.us", "name": "Starz Encore", "country": "US"},
      {"id": "OnlySwap.us", "name": "Only Swap Network", "country": "US"},
    ],
    extra_feeds=[
      {
        "channel": "WNetwork.ca",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "languages": ["eng"],
      },
      {
        "channel": "StarzEncore.us",
        "id": "East",
        "name": "East",
        "is_main": True,
        "languages": ["eng"],
      },
      {
        "channel": "OnlySwap.us",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "languages": ["eng"],
      },
    ],
  )
  matcher = ThreeBandMatcher.from_store(IptvOrgStore(iptv_dir))

  ov_path = tmp_path / "overrides.yaml"
  ov_path.write_text(
    """\
version: 1
playlist: "test"
overrides:
  - id: swap_showcase_is_w
    group_regex: "^CA$"
    title_regex: "SHOWCASE"
    channel: "WNetwork.ca@Main"
    fallback: true
  - id: normal_starz_alias
    group_regex: "^US$"
    title_regex: "ENCORE STARZ"
    channel: "StarzEncore.us@East"
  - id: swap_only_mislabeled
    group_regex: "^US$"
    title_regex: "MISLABELED SOURCE"
    channel: "OnlySwap.us@Main"
    fallback: true
""",
    encoding="utf-8",
  )

  streams = [
    # WNetwork: fallback override has 1080p60 + validated_healthy + EPG,
    # while native Band1 primary is unprobed SD with no EPG — native wins!
    XtreamStream(
      stream_id=1,
      name="CA: SHOWCASE",
      category_name="CA",
      epg_channel_id="Showcase.ca",
    ),
    XtreamStream(
      stream_id=2,
      name="CA: W Network SD",
      category_name="CA",
    ),
    # StarzEncore: normal override (HD) ties Band1 primary on precision so
    # higher-quality Band1 primary (FHD) wins without an artificial override
    # bonus. Also verify upstream epg_channel_id adds 0 points.
    XtreamStream(
      stream_id=3,
      name="US: ENCORE STARZ HD",
      category_name="US",
      epg_channel_id="StarzEncore.us",
    ),
    XtreamStream(
      stream_id=4,
      name="US: STARZ ENCORE FHD",
      category_name="US",
    ),
    # OnlySwap: swap-only salvage when no native stream exists
    XtreamStream(
      stream_id=5,
      name="US: MISLABELED SOURCE",
      category_name="US",
    ),
  ]

  sb_path = tmp_path / "sb_fb.json"
  side_b, recomputed = run_side_b_cached(
    streams,
    matcher=matcher,
    cache_path=sb_path,
    overrides_file=ov_path,
  )
  assert recomputed is True
  loaded_sb = load_side_b_cache(sb_path)
  assert loaded_sb is not None
  assert loaded_sb.entries[("CA", "CA: SHOWCASE")].is_fallback is True
  assert loaded_sb.entries[("US", "US: ENCORE STARZ HD")].is_fallback is False
  assert loaded_sb.entries[("CA", "CA: W Network SD")].is_fallback is False

  ch_w = LineupChannel(
    chno=1,
    name="W Network",
    group="Entertainment",
    language="en",
    channel_id="ch_w",
    gracenote_station_id="ch_w",
  )
  ch_starz = LineupChannel(
    chno=2,
    name="Starz Encore",
    group="Movies",
    language="en",
    channel_id="ch_starz",
    gracenote_station_id="ch_starz",
  )
  ch_swap = LineupChannel(
    chno=3,
    name="Only Swap",
    group="Entertainment",
    language="en",
    channel_id="ch_swap",
    gracenote_station_id="ch_swap",
  )
  side_a = SideACacheDocument(
    fingerprint="sa-fb",
    iptv_org_revision=matcher.revision,
    languages_digest="l1",
    overrides_digest="none",
    entries={
      "ch_w": SideACacheEntry(
        station_id="ch_w",
        status="matched",
        channel_id="WNetwork.ca",
        feed_id="Main",
      ),
      "ch_starz": SideACacheEntry(
        station_id="ch_starz",
        status="matched",
        channel_id="StarzEncore.us",
        feed_id="East",
      ),
      "ch_swap": SideACacheEntry(
        station_id="ch_swap",
        status="matched",
        channel_id="OnlySwap.us",
        feed_id="Main",
      ),
    },
  )
  prior = {
    1: (
      "valid",
      ProbeResult(
        stream_id=1, url="", ok=True, width=1920, height=1080, fps=59.94
      ),
    ),
  }

  joined = join_two_sided_candidates(
    [ch_w, ch_starz, ch_swap],
    streams,
    side_a=side_a,
    side_b=loaded_sb,
    matcher=matcher,
    invalid_by_cid={},
    globally_invalid_ids=set(),
    prior_validation=prior,
  )

  # Native #2 outranks validated 1080p60 fallback #1
  assert [c.stream.stream_id for c in joined["ch_w"]] == [2, 1]
  assert joined["ch_w"][0].is_fallback is False
  assert joined["ch_w"][1].is_fallback is True
  assert "match:override_fallback" in joined["ch_w"][1].reasons

  # Starz: normal override (#3) ties primary precision (+2.0), receives no
  # native_epg bonus, and loses cleanly to FHD primary (#4)
  assert [c.stream.stream_id for c in joined["ch_starz"]] == [4, 3]
  assert all("native_epg" not in c.reasons for c in joined["ch_starz"])
  assert "match:override" in joined["ch_starz"][1].reasons

  # Swap-only station keeps #5
  assert [c.stream.stream_id for c in joined["ch_swap"]] == [5]
  assert joined["ch_swap"][0].is_fallback is True

  # Reconcile upgrades validated fallback #1 -> unvalidated native #2 safely via
  # `upgraded_pending_validation` without ugly `+-` point diffs, AND immediately
  # upgrades to validated native #2 once validated!
  lu = CableLineup(
    lineup_id="CAN-0000001-X",
    provider="Test",
    market="MTL",
    postal_prefix="H3B",
    channels=[ch_w],
  )
  cfg = AppConfig(
    project_root=tmp_path,
    accounts=(make_test_account(upstream_username="u", upstream_password="p"),),
    xtream=XtreamConfig(server_url="http://panel.example"),
  )
  cat_w = XtreamCatalog(
    account=XtreamAccountInfo(username="u"),
    categories={},
    streams=streams[:2],
  )
  old_doc = MappingDocument(
    lineup_id="CAN-0000001-X",
    channels={
      "ch_w": ChannelMappingSlot(
        chno=1,
        channel_id="ch_w",
        name="W Network",
        preferred_stream_id=1,
        preferred_source="validated",
        change_status="unchanged",
        candidates=[
          CandidateRecord(
            stream_id=1,
            name="CA: SHOWCASE",
            category_name="CA",
            score=130.0,
            validation_status="valid",
            is_fallback=True,
          ),
        ],
      )
    },
  )
  rec_pending = reconcile_two_sided_mapping(
    old_doc,
    lu,
    cat_w,
    cfg,
    side_a=side_a,
    side_b=loaded_sb,
    matcher=matcher,
    shared_validation={1: prior[1]},
  )
  sl_pending = rec_pending.channels["ch_w"]
  assert sl_pending.change_status == "upgraded_pending_validation"
  assert sl_pending.preferred_stream_id == 1
  assert "native candidate replacing fallback #1" in sl_pending.change_detail
  assert "+-" not in sl_pending.change_detail

  # Fallback overrides must suppress bogus upstream_epg_channel_id on export,
  # while normal matched streams preserve it.
  pending_bundle = build_xtream_export_bundle(
    lu, mapping_document_to_mapped_channels(rec_pending, lu), cfg
  )
  assert pending_bundle.streams[0].guide.upstream_epg_channel_id is None

  probe_native_ok = ProbeResult(
    stream_id=2, url="", ok=True, width=1280, height=720, fps=29.97
  )
  rec_done = reconcile_two_sided_mapping(
    old_doc,
    lu,
    cat_w,
    cfg,
    side_a=side_a,
    side_b=loaded_sb,
    matcher=matcher,
    shared_validation={1: prior[1], 2: ("valid", probe_native_ok)},
  )
  sl_done = rec_done.channels["ch_w"]
  assert sl_done.change_status == "upgraded"
  assert sl_done.preferred_stream_id == 2
  assert sl_done.preferred_source == "validated"


@pytest.mark.asyncio
async def test_validator_prefers_native_sd_over_fallback_and_falls_back_when_all_native_fail(
  tmp_path: Path,
) -> None:
  """Verify validator avoids promoting fallback over working native SD."""
  ch_native_sd = LineupChannel(
    chno=10,
    name="Native SD Keeps",
    group="General",
    language="en",
    channel_id="ch_10",
  )
  ch_all_fail = LineupChannel(
    chno=11,
    name="Fallback Salvage",
    group="General",
    language="en",
    channel_id="ch_11",
  )
  ts_data = _ts_payload(40)
  probed: list[int] = []

  def handler(req: web.Request) -> web.Response:
    sid_str = req.path.rsplit("/", 1)[-1].split(".")[0]
    sid = int(sid_str)
    probed.append(sid)
    if sid in {101, 102, 202}:
      return web.Response(
        status=200, headers={"Content-Type": "video/mp2t"}, body=ts_data
      )
    return web.Response(status=503, text="Dead")

  cfg = AppConfig(
    project_root=tmp_path,
    accounts=(make_test_account(upstream_username="u", upstream_password="p"),),
    xtream=XtreamConfig(server_url="http://panel.example"),
    validation=ValidationConfig(),
  )

  lineup = CableLineup(
    lineup_id="TEST",
    provider="Test",
    market="Test",
    postal_prefix="H1A",
    channels=[ch_native_sd, ch_all_fail],
  )
  # Native candidate #101 probes SD, fallback candidate #102 probes HD; working
  # native SD must remain preferred over fallback HD.
  slot_10 = ChannelMappingSlot(
    chno=ch_native_sd.chno,
    name=ch_native_sd.name,
    group=ch_native_sd.group,
    language=ch_native_sd.language,
    channel_id=ch_native_sd.channel_id,
    candidates=[
      CandidateRecord(
        stream_id=101,
        name="Native SD",
        score=115.0,
        quality_tier="sd",
        is_fallback=False,
      ),
      CandidateRecord(
        stream_id=102,
        name="Swap Fallback",
        score=120.0,
        quality_tier="hd",
        is_fallback=True,
      ),
    ],
  )
  # All native candidates fail (#201 -> 503), so fallback #202 salvages slot.
  slot_11 = ChannelMappingSlot(
    chno=ch_all_fail.chno,
    name=ch_all_fail.name,
    group=ch_all_fail.group,
    language=ch_all_fail.language,
    channel_id=ch_all_fail.channel_id,
    candidates=[
      CandidateRecord(
        stream_id=201,
        name="Dead Native",
        score=120.0,
        quality_tier="hd",
        is_fallback=False,
      ),
      CandidateRecord(
        stream_id=202,
        name="Working Swap Fallback",
        score=100.0,
        quality_tier="hd",
        is_fallback=True,
      ),
    ],
  )
  doc = MappingDocument.empty(lineup_id="TEST")
  doc.channels[ch_native_sd.channel_id] = slot_10
  doc.channels[ch_all_fail.channel_id] = slot_11

  class _InjectSdValidator(StreamValidator):
    async def probe_stream(
      self,
      stream: XtreamStream,
      client: aiohttp.ClientSession,
      *,
      allow_audio_only: bool = False,
    ) -> ProbeResult:
      res = await super().probe_stream(
        stream, client, allow_audio_only=allow_audio_only
      )
      if stream.stream_id == 101 and res.ok:
        res.width = 720
        res.height = 480
      return res

  async with MockHttpServer(handler) as mock:
    validator = _InjectSdValidator(
      cfg,
      XtreamAccountInfo(username="u", max_connections=1),
      session_factory=mock.session_factory,
      inter_probe_delay_sec=0.0,
      min_bytes_to_read=2048,
      use_ffprobe=False,
    )
    await validate_mapping_candidates(doc, lineup, cfg, validator=validator)

  assert doc.channels["ch_10"].preferred_stream_id == 101
  assert doc.channels["ch_11"].preferred_stream_id == 202
  assert set(probed) == {101, 102, 201, 202}
  assert len(probed) == 4


def test_fast_path_reconcile_preserves_pending_and_unmatched_slots(
  tmp_path: Path,
) -> None:
  """URL-only fast path must preserve pending validation and unmatched slots."""
  iptv_dir = make_mini_iptv_org_dir(tmp_path / "iptv_fast")
  matcher = ThreeBandMatcher.from_store(IptvOrgStore(iptv_dir))

  ch_pending = LineupChannel(
    chno=1101,
    name="Pending Channel",
    group="General",
    language="en",
    gracenote_station_id="st_pending",
  )
  ch_unmatched = LineupChannel(
    chno=1102,
    name="Unmatched Channel",
    group="General",
    language="en",
    gracenote_station_id="st_unmatched",
  )
  ch_stable = LineupChannel(
    chno=1103,
    name="Stable Channel",
    group="General",
    language="en",
    gracenote_station_id="st_stable",
  )
  lineup = CableLineup(
    lineup_id="CAN-0000001-X",
    provider="Test",
    market="MTL",
    postal_prefix="H3B",
    channels=[ch_pending, ch_unmatched, ch_stable],
  )
  catalog = XtreamCatalog(
    account=XtreamAccountInfo(username="u"),
    categories={},
    streams=[
      XtreamStream(stream_id=1, name="Fallback", direct_source="http://s/1.ts"),
      XtreamStream(stream_id=2, name="Native", direct_source="http://s/2.ts"),
      XtreamStream(stream_id=3, name="Dead", direct_source="http://s/3.ts"),
      XtreamStream(stream_id=4, name="Stable", direct_source="http://s/4.ts"),
    ],
  )
  membership_digest = compute_catalog_membership_digest(catalog)
  side_a = SideACacheDocument(
    fingerprint="fp_a",
    iptv_org_revision=matcher.revision,
    languages_digest="lang_d",
    overrides_digest="ov_d",
  )
  side_b = SideBCacheDocument(
    fingerprint="fp_b",
    iptv_org_revision=matcher.revision,
    languages_digest="lang_d",
    preprocess_digest="prep_d",
    overrides_digest="ov_d",
  )

  existing = MappingDocument(
    lineup_id="CAN-0000001-X",
    channels={
      ch_pending.channel_id: ChannelMappingSlot(
        chno=ch_pending.chno,
        channel_id=ch_pending.channel_id,
        name=ch_pending.name,
        group=ch_pending.group,
        language=ch_pending.language,
        gracenote_station_id=ch_pending.gracenote_station_id,
        preferred_stream_id=1,
        preferred_source="validated",
        change_status="upgraded_pending_validation",
        candidates=[
          CandidateRecord(
            stream_id=2,
            name="Native",
            direct_source="http://s/2.ts",
            score=120.0,
            validation_status="unvalidated",
          ),
          CandidateRecord(
            stream_id=1,
            name="Fallback",
            direct_source="http://s/1.ts",
            score=110.0,
            validation_status="valid",
            is_fallback=True,
          ),
        ],
      ),
      ch_unmatched.channel_id: ChannelMappingSlot(
        chno=ch_unmatched.chno,
        channel_id=ch_unmatched.channel_id,
        name=ch_unmatched.name,
        group=ch_unmatched.group,
        language=ch_unmatched.language,
        gracenote_station_id=ch_unmatched.gracenote_station_id,
        preferred_stream_id=None,
        preferred_source="none",
        change_status="unmatched",
        candidates=[
          CandidateRecord(
            stream_id=3,
            name="Dead",
            direct_source="http://s/3.ts",
            score=100.0,
            validation_status="invalid",
          ),
        ],
      ),
      ch_stable.channel_id: ChannelMappingSlot(
        chno=ch_stable.chno,
        channel_id=ch_stable.channel_id,
        name=ch_stable.name,
        group=ch_stable.group,
        language=ch_stable.language,
        gracenote_station_id=ch_stable.gracenote_station_id,
        preferred_stream_id=4,
        preferred_source="validated",
        change_status="upgraded",
        candidates=[
          CandidateRecord(
            stream_id=4,
            name="Stable",
            direct_source="http://s/4.ts",
            score=125.0,
            validation_status="valid",
          ),
        ],
      ),
    },
    last_summary=MappingUpdateSummary(
      join_algo_version=JOIN_ALGO_VERSION,
      side_a_fingerprint=side_a.fingerprint,
      side_b_fingerprint=side_b.fingerprint,
      iptv_org_revision=side_a.iptv_org_revision,
      catalog_membership_digest=membership_digest,
    ),
  )

  cfg = AppConfig(
    project_root=tmp_path,
    lineups={"default": LineupConfig(lineup_id="CAN-0000001-X")},
    xtream=XtreamConfig(server_url=""),
  )
  doc_out = reconcile_two_sided_mapping(
    existing,
    lineup,
    catalog,
    cfg,
    side_a=side_a,
    side_b=side_b,
    matcher=matcher,
    side_a_recomputed=False,
    side_b_recomputed=False,
  )

  assert doc_out.last_summary.fast_path == "unchanged"
  pending_out = doc_out.channels[ch_pending.channel_id]
  assert pending_out.change_status == "upgraded_pending_validation"
  unmatched_out = doc_out.channels[ch_unmatched.channel_id]
  assert unmatched_out.change_status == "unmatched"
  stable_out = doc_out.channels[ch_stable.channel_id]
  assert stable_out.change_status == "unchanged"
  now_iso = datetime.now(timezone.utc).isoformat()
  shared_probes = {
    cand.stream_id: ProbeResult(
      stream_id=cand.stream_id,
      url="",
      ok=True,
      checked_at=now_iso,
      stream_fingerprint=cand.stream_fingerprint(),
    )
    for slot in doc_out.channels.values()
    if slot.channel_id != ch_pending.channel_id
    for cand in slot.candidates
  }
  plan = build_validation_plan(doc_out, shared_probes, cfg)
  assert pending_out.candidates
  assert plan.due_sids == {c.stream_id for c in pending_out.candidates}
  assert plan.affected_channel_ids == {ch_pending.channel_id}


@pytest.mark.asyncio
async def test_phase4_validation_reconciles_last_summary_deltas(
  tmp_path: Path,
) -> None:
  """Verify Phase (4) reconciles recovery, breakage, & Phase (3) flags."""
  now_dt = datetime.now(timezone.utc)
  old_iso = (now_dt - timedelta(hours=60)).isoformat()
  fresh_iso = (now_dt - timedelta(minutes=10)).isoformat()

  ch_recover = LineupChannel(
    chno=1, name="Recover", group="General", language="en", channel_id="1001"
  )
  ch_break = LineupChannel(
    chno=2, name="Break", group="General", language="en", channel_id="1002"
  )
  ch_new = LineupChannel(
    chno=3, name="NewCh", group="General", language="en", channel_id="1003"
  )
  ch_upgraded = LineupChannel(
    chno=4, name="UpgradedCh", group="General", language="en", channel_id="1004"
  )
  ch_stable = LineupChannel(
    chno=5, name="Stable", group="General", language="en", channel_id="1005"
  )
  lineup = CableLineup(
    lineup_id="CAN-0000001-X",
    provider="Test",
    market="MTL",
    postal_prefix="H3B",
    channels=[ch_recover, ch_break, ch_new, ch_upgraded, ch_stable],
  )

  cand_rec = CandidateRecord(
    stream_id=10,
    name="Recover Stream",
    direct_source="http://s/10.ts",
    score=120.0,
    validation_status="invalid",
  )
  cand_rec.probe = ProbeResult(
    stream_id=10,
    url=cand_rec.direct_source,
    ok=False,
    checked_at=old_iso,
    stream_fingerprint=cand_rec.stream_fingerprint(),
  )

  cand_brk = CandidateRecord(
    stream_id=20,
    name="Break Stream",
    direct_source="http://s/20.ts",
    score=120.0,
    validation_status="valid",
  )
  cand_brk.probe = ProbeResult(
    stream_id=20,
    url=cand_brk.direct_source,
    ok=True,
    checked_at=old_iso,
    stream_fingerprint=cand_brk.stream_fingerprint(),
  )

  cand_new = CandidateRecord(
    stream_id=30,
    name="New Stream",
    direct_source="http://s/30.ts",
    score=120.0,
  )

  cand_upg_old = CandidateRecord(
    stream_id=40,
    name="Upgraded Old",
    direct_source="http://s/40.ts",
    score=110.0,
    validation_status="valid",
  )
  cand_upg_old.probe = ProbeResult(
    stream_id=40,
    url=cand_upg_old.direct_source,
    ok=True,
    checked_at=fresh_iso,
    stream_fingerprint=cand_upg_old.stream_fingerprint(),
  )
  cand_upg_new = CandidateRecord(
    stream_id=41,
    name="Upgraded New",
    direct_source="http://s/41.ts",
    score=130.0,
  )

  cand_stable = CandidateRecord(
    stream_id=50,
    name="Stable Stream",
    direct_source="http://s/50.ts",
    score=120.0,
    validation_status="valid",
  )
  cand_stable.probe = ProbeResult(
    stream_id=50,
    url=cand_stable.direct_source,
    ok=True,
    checked_at=fresh_iso,
    stream_fingerprint=cand_stable.stream_fingerprint(),
  )

  fp_by_sid = {
    c.stream_id: c.stream_fingerprint()
    for c in (
      cand_rec,
      cand_brk,
      cand_new,
      cand_upg_old,
      cand_upg_new,
      cand_stable,
    )
  }

  doc = MappingDocument(
    lineup_id="CAN-0000001-X",
    channels={
      ch_recover.channel_id: ChannelMappingSlot(
        chno=1,
        channel_id=ch_recover.channel_id,
        name=ch_recover.name,
        preferred_stream_id=None,
        preferred_source="none",
        change_status="validation_failed",
        candidates=[cand_rec],
      ),
      ch_break.channel_id: ChannelMappingSlot(
        chno=2,
        channel_id=ch_break.channel_id,
        name=ch_break.name,
        preferred_stream_id=20,
        preferred_source="validated",
        change_status="unchanged",
        candidates=[cand_brk],
      ),
      ch_new.channel_id: ChannelMappingSlot(
        chno=3,
        channel_id=ch_new.channel_id,
        name=ch_new.name,
        preferred_stream_id=30,
        preferred_source="matched",
        change_status="new",
        candidates=[cand_new],
      ),
      ch_upgraded.channel_id: ChannelMappingSlot(
        chno=4,
        channel_id=ch_upgraded.channel_id,
        name=ch_upgraded.name,
        preferred_stream_id=40,
        preferred_source="validated",
        change_status="upgraded_pending_validation",
        candidates=[cand_upg_new, cand_upg_old],
      ),
      ch_stable.channel_id: ChannelMappingSlot(
        chno=5,
        channel_id=ch_stable.channel_id,
        name=ch_stable.name,
        preferred_stream_id=50,
        preferred_source="validated",
        change_status="unchanged",
        candidates=[cand_stable],
      ),
    },
    last_summary=MappingUpdateSummary(
      total_lineup_slots=5,
      matched_slots=4,
      unmatched_slots=1,
      new_slots=1,
      unchanged_slots=2,
      upgraded_slots=1,
    ),
  )

  class _Phase4StubValidator(StreamValidator):
    async def probe_stream(
      self,
      stream: XtreamStream,
      client: aiohttp.ClientSession,
      *,
      allow_audio_only: bool = False,
    ) -> ProbeResult:
      _ = client, allow_audio_only
      sid = stream.stream_id
      pr = ProbeResult(
        stream_id=sid,
        url=stream.direct_source,
        ok=(sid != 20),
        checked_at=now_dt.isoformat(),
        stream_fingerprint=fp_by_sid[sid],
        audio_languages=["en"] if sid != 20 else [],
      )
      self._probe_cache[sid] = pr
      return pr

  cfg = AppConfig(
    project_root=tmp_path,
    accounts=(make_test_account(upstream_username="u", upstream_password="p"),),
    lineups={"default": LineupConfig(lineup_id="CAN-0000001-X")},
    state=StateConfig(
      state_dir=tmp_path / "state",
      mapping_path=tmp_path / "state" / "channel_mapping.json",
    ),
    xtream=XtreamConfig(server_url=""),
    validation=ValidationConfig(enabled=True),
  )
  stub = _Phase4StubValidator(
    cfg,
    XtreamAccountInfo(username="u", max_connections=1),
    inter_probe_delay_sec=0.0,
  )

  probed_count = await validate_mapping_candidates(
    doc,
    lineup,
    cfg,
    validator=stub,
  )
  assert probed_count == 4

  # Recovery & breakage outcomes
  assert doc.channels["1001"].preferred_stream_id == 10
  assert doc.channels["1001"].change_status == "replaced_invalid"
  assert doc.channels["1002"].preferred_stream_id is None
  assert doc.channels["1002"].change_status == "unmatched"
  assert "failed" in doc.channels["1002"].change_detail.lower()

  # Preserve Phase (3) new / upgraded flags rather than overwriting to unchanged
  assert doc.channels["1003"].preferred_stream_id == 30
  assert doc.channels["1003"].change_status == "new"
  assert doc.channels["1004"].preferred_stream_id == 41
  assert doc.channels["1004"].change_status == "upgraded"
  assert doc.channels["1005"].change_status == "unchanged"

  summary = doc.last_summary
  assert summary.matched_slots == 4
  assert summary.unmatched_slots == 1
  assert summary.new_slots == 1
  assert summary.upgraded_slots == 1
  assert summary.unchanged_slots == 1
  # 1 recovery (`1001`) + 1 breakage (`1002`)
  assert summary.replaced_invalid_slots == 2

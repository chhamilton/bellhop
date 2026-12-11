"""Tests for Schedules Direct provider, projection, and SD/HD pairing."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from aiohttp import web

from bellhop.common.text_utils import (
  callsign_stem,
  dedupe_casefold,
  strip_accents,
  strip_xml_illegal_chars,
)
from bellhop.config import (
  AppConfig,
  LineupConfig,
  SchedulesDirectConfig,
  StateConfig,
)
from bellhop.pipeline.iptv_org import IptvOrgStore
from bellhop.pipeline.lineup_loader import RawSdLineup
from bellhop.pipeline.lineup_retriever import (
  GracenoteLineupId,
  LineupRetrieverError,
  build_default_provider,
  retrieve_raw_lineup,
)
from bellhop.pipeline.matching import (
  SdLineupImporter,
  SideACacheDocument,
  ThreeBandMatcher,
  apply_lineup_filters,
  join_two_sided_candidates,
  project_raw_sd_lineup,
  run_side_a_cached,
  run_side_b_cached,
)
from bellhop.pipeline.matching.two_sided import _raw_clean_simulcast_title
from bellhop.pipeline.models import XtreamStream
from bellhop.pipeline.providers import (
  SchedulesDirectLineupProvider,
  hash_sd_password,
)
from tests.conftest import (
  make_mini_iptv_org_dir,
  make_mock_sd_lineup_payload,
  make_test_matcher,
  write_mock_sd_snapshot,
)
from tests.http_mock import MockHttpServer


@pytest.mark.asyncio
async def test_schedules_direct_provider_discovery_pairing_and_matching(
  tmp_path: Path,
) -> None:
  def sd_handler(req: web.Request) -> web.Response:
    path = req.path
    if path == "/token":
      return web.json_response({"code": 0, "token": "sd-tok-main"})
    if path == "/lineups":
      return web.json_response(
        {
          "code": 0,
          "lineups": [
            {
              "lineup": "CAN-0000001-X",
              "name": "Bell Fibe TV - Montreal (Digital)",
              "location": "Montreal, QC",
            }
          ],
        }
      )
    if path == "/lineups/CAN-0000001-X":
      return web.json_response(
        {
          "metadata": {
            "lineup": "CAN-0000001-X",
            "location": "Montreal, QC",
            "transport": "Cable",
          },
          "map": [
            {"stationID": "11674", "channel": "101"},
            {"stationID": "11674", "channel": "1101"},
            {"stationID": "14873", "channel": "108"},
            {"stationID": "67291", "channel": "1108"},
            {"stationID": "11769", "channel": "1109"},
          ],
          "stations": [
            {
              "stationID": "11674",
              "name": "CBFT Montreal, Quebec (Radio-Canada)",
              "callsign": "CBFT",
              "broadcastLanguage": ["fr"],
            },
            {
              "stationID": "14873",
              "name": "Reseau Des Sports Channel 11 (Canada)",
              "callsign": "RDS",
              "broadcastLanguage": ["fr"],
            },
            {
              "stationID": "67291",
              "name": "Reseau Des Sports Channel 11 HD (Canada)",
              "callsign": "RDSHD",
              "broadcastLanguage": ["fr"],
              "isHD": True,
            },
            {
              "stationID": "11769",
              "name": "RDS2 HD (Canada)",
              "callsign": "RDS2HD",
              "broadcastLanguage": ["fr"],
              "isHD": True,
            },
          ],
        }
      )
    return web.Response(status=404)

  async with (
    MockHttpServer(sd_handler) as mock,
    mock.new_session() as client,
  ):
    sd = SchedulesDirectLineupProvider(
      username="u",
      password="p",
      base_url=mock.base_url,
      token_cache_path=tmp_path / "sd_tok.json",
      client=client,
    )

    # Retrieve raw lineup via Phase (1) `retrieve_raw_lineup` + verify
    # post-Side-A SD/HD pairing & monthly cache
    cfg = AppConfig(
      project_root=tmp_path,
      lineup=LineupConfig(
        lineup_id="CAN-0000001-X",
        postal_code="H3B",
      ),
      state=StateConfig(state_dir=Path("state")),
    )
    res1 = await retrieve_raw_lineup(cfg, provider=sd)
    assert res1.backend == "schedules_direct"
    assert not res1.from_cache
    assert res1.raw_lineup.provider == "Bell Fibe TV - Montreal (Digital)"

    iptv_dir = make_mini_iptv_org_dir(
      tmp_path / "iptv_sd1",
      extra_channels=[
        {
          "id": "RDS2.ca",
          "name": "RDS2",
          "alt_names": ["RDS 2", "RDS2 HD (Canada)"],
          "country": "CA",
          "categories": ["sports"],
        }
      ],
      extra_feeds=[
        {
          "channel": "RDS2.ca",
          "id": "Main",
          "name": "Main",
          "is_main": True,
          "languages": ["fra"],
        }
      ],
    )
    matcher = ThreeBandMatcher.from_store(IptvOrgStore(iptv_dir))
    sa, _ = run_side_a_cached(
      [res1.raw_lineup], matcher=matcher, cache_path=tmp_path / "sa1.json"
    )
    lineup = project_raw_sd_lineup(res1.raw_lineup, side_a=sa, matcher=matcher)

    # 5 raw slots (101, 1101, 108, 1108, 1109) paired into 3 unique networks
    # (total_dial_positions=5)!
    assert len(lineup.channels) == 3
    assert lineup.total_dial_positions == 5

    ch_by_no = {c.chno: c for c in lineup.channels}
    assert ch_by_no[1101].sd_chno == 101
    assert ch_by_no[1101].language == "fr"
    assert ch_by_no[1108].sd_chno == 108
    assert ch_by_no[1108].group == "Sports (1108–1109)"

    # Second call reuses monthly snapshot
    res2 = await retrieve_raw_lineup(cfg, provider=sd)
    assert res2.from_cache

    # Verify two-sided matching maps raw IPTV streams cleanly against
    # dynamic Gracenote channels without sibling cross-bleed.
    raw_streams = [
      XtreamStream(
        stream_id=1,
        name="CA FR: ICI RADIO-CANADA MONTREAL FHD",
        epg_channel_id="CBFT.ca",
      ),
      XtreamStream(
        stream_id=2, name="CA FR: RDS 2 FHD", epg_channel_id="RDS2.ca"
      ),
      XtreamStream(stream_id=3, name="CA FR: RDS FHD", epg_channel_id="RDS.ca"),
    ]
    sb, _ = run_side_b_cached(
      raw_streams, matcher=matcher, cache_path=tmp_path / "sb1.json"
    )
    joined = join_two_sided_candidates(
      lineup.channels,
      raw_streams,
      side_a=sa,
      side_b=sb,
      matcher=matcher,
      effective_pins={},
      invalid_by_cid={},
      globally_invalid_ids=set(),
      prior_validation={},
    )
    assert joined[ch_by_no[1101].channel_id][0].stream.stream_id == 1
    assert joined[ch_by_no[1108].channel_id][0].stream.stream_id == 3
    assert joined[ch_by_no[1109].channel_id][0].stream.stream_id == 2


@pytest.mark.asyncio
async def test_schedules_direct_provider_auth_reauth_auto_add_and_retrieval(
  tmp_path: Path,
) -> None:
  expected_sha1 = hashlib.sha1(b"my_sd_password").hexdigest().lower()
  assert hash_sd_password("my_sd_password") == expected_sha1
  # Passing an already-hashed SHA-1 string is idempotent
  assert hash_sd_password(expected_sha1) == expected_sha1

  state = {"token_calls": 0, "added_lineup": False}

  async def sd_handler(req: web.Request) -> web.Response:
    path = req.path
    if path.endswith("/token") and req.method == "POST":
      body = await req.json()
      assert body["username"] == "sd_user"
      assert body["password"] == expected_sha1
      state["token_calls"] += 1
      return web.json_response(
        {
          "code": 0,
          "message": "OK",
          "token": f"tok_{state['token_calls']}",
        }
      )

    tok = req.headers.get("token")
    if tok == "expired_tok":
      return web.json_response(
        {"code": 4003, "message": "INVALID_USER / EXPIRED_TOKEN"},
        status=403,
      )

    if path.endswith("/lineups/CAN-0000002-X") and req.method == "PUT":
      state["added_lineup"] = True
      return web.json_response({"code": 0, "response": "OK"})

    if path.endswith("/lineups/CAN-0000002-X") and req.method == "GET":
      if not state["added_lineup"]:
        return web.json_response(
          {
            "code": 2100,
            "message": "Lineup CAN-0000002-X not in user account.",
          },
          status=400,
        )
      return web.json_response(
        {
          "map": [
            {"stationID": "19001", "channel": "108"},
            {"stationID": "64201", "channel": "1108"},
            {"stationID": "55001", "channel": "1401"},
          ],
          "stations": [
            {
              "stationID": "19001",
              "name": "Réseau des sports",
              "callsign": "RDS",
              "broadcastLanguage": ["fr"],
              "logo": {"URL": "https://schedulesdirect.example/logos/rds.png"},
            },
            {
              "stationID": "64201",
              "name": "Réseau des sports HD",
              "callsign": "RDSHD",
              "broadcastLanguage": ["fr"],
              "isHD": True,
              "stationLogo": [
                {"URL": "https://schedulesdirect.example/logos/rds.png"}
              ],
            },
            {
              "stationID": "55001",
              "name": "The Sports Network",
              "callsign": "TSN1",
              "broadcastLanguage": ["en"],
              "isHD": True,
              "logo": {"URL": "https://schedulesdirect.example/logos/tsn1.png"},
            },
          ],
          "metadata": {
            "lineup": "Bell Fibe TV - Montreal",
            "modified": "2026-11-01T00:00:00Z",
            "transport": "Cable",
          },
        }
      )
    return web.Response(status=404)

  token_file = tmp_path / "cache" / "sd_token.json"
  # Pre-seed an expired token to verify automatic re-authentication on 4003/403!
  token_file.parent.mkdir(parents=True, exist_ok=True)
  token_file.write_text(
    json.dumps(
      {"username": "sd_user", "token": "expired_tok", "saved_at": 9999999999.0}
    ),
    encoding="utf-8",
  )

  async with MockHttpServer(sd_handler) as mock, mock.new_session() as client:
    sd = SchedulesDirectLineupProvider(
      username="sd_user",
      password="my_sd_password",
      base_url=f"{mock.base_url}/20141201",
      token_cache_path=token_file,
      auto_add_lineup=True,
      client=client,
    )

    cfg = AppConfig(
      project_root=tmp_path,
      lineup=LineupConfig(
        lineup_id="CAN-0000002-X",
        postal_code="H3B 1A1",
        schedules_direct=SchedulesDirectConfig(
          username="sd_user",
          password="my_sd_password",
          auto_add_lineup=True,
        ),
      ),
      state=StateConfig(state_dir=Path("state")),
    )

    # 1. Lineup retrieval re-authenticates expired token, auto-subscribes
    #    (`PUT /lineups/CAN-0000002-X`), and pairs 108 + 1108
    res = await retrieve_raw_lineup(cfg, provider=sd)
    assert state["token_calls"] == 1
    assert res.backend == "schedules_direct"
    assert state["added_lineup"] is True
    matcher = ThreeBandMatcher.from_store(
      IptvOrgStore(make_mini_iptv_org_dir(tmp_path / "iptv_sd2"))
    )
    sa, _ = run_side_a_cached(
      [res.raw_lineup], matcher=matcher, cache_path=tmp_path / "sa2.json"
    )
    lu = project_raw_sd_lineup(res.raw_lineup, side_a=sa, matcher=matcher)
    assert len(lu.channels) == 2
    assert lu.total_dial_positions == 3
    rds_ch = next(c for c in lu.channels if c.chno == 1108)
    assert rds_ch.sd_chno == 108
    assert rds_ch.gracenote_station_id == "64201"
    assert rds_ch.language == "fr"


def test_default_provider_construction_and_lineup_id_validation(
  tmp_path: Path,
) -> None:
  cfg = AppConfig(
    project_root=tmp_path,
    lineup=LineupConfig(
      lineup_id="CAN-0000001-X",
      schedules_direct=SchedulesDirectConfig(username="u", password="p"),
    ),
  )
  assert isinstance(build_default_provider(cfg), SchedulesDirectLineupProvider)
  assert hash_sd_password("secret")
  with pytest.raises(LineupRetrieverError):
    GracenoteLineupId.parse("TVG-9100000001")
  assert GracenoteLineupId.parse("SD:USA-NY10001-X").raw_id == "USA-NY10001-X"


@pytest.mark.asyncio
async def test_schedules_direct_real_world_pairing_and_ota_feed_enrichment(
  tmp_path: Path,
) -> None:
  """Verify Gracenote SD/HD pairing, mid-title HD cleanup, and OTA calls.

  Also asserts OTA feed callsign enrichment on dynamically retrieved slots.
  """

  async def sd_handler(req: web.Request) -> web.Response:
    if req.path.endswith("/token"):
      return web.json_response({"code": 0, "token": "tok"})
    if req.path.endswith("/lineups"):
      return web.json_response(
        {
          "code": 0,
          "lineups": [
            {
              "lineup": "CAN-0000001-X",
              "name": "Bell Fibe TV",
              "location": "Montréal",
            }
          ],
        }
      )
    if req.path.endswith("/lineups/CAN-0000001-X"):
      return web.json_response(
        {
          "metadata": {
            "lineup": "CAN-0000001-X",
            "transport": "Cable",
            "modified": "2026-11-23T21:02:41Z",
          },
          "map": [
            {"stationID": "10101", "channel": "101"},
            {"stationID": "11101", "channel": "1101"},
            {"stationID": "73141", "channel": "111"},
            {"stationID": "73142", "channel": "1111"},
            {"stationID": "55401", "channel": "554"},
            {"stationID": "55402", "channel": "1554"},
          ],
          "stations": [
            {
              "stationID": "10101",
              "name": "CBFT",
              "callsign": "CBFT",
              "broadcastLanguage": ["fr"],
            },
            {
              "stationID": "11101",
              "name": "CBFT-DT",
              "callsign": "CBFTDT",
              "broadcastLanguage": ["fr"],
              "isHD": True,
            },
            {
              "stationID": "73141",
              "name": "TVA Sports",
              "callsign": "TVASPRT",
              "broadcastLanguage": ["fr"],
            },
            {
              "stationID": "73142",
              "name": "TVA Sports HD",
              "callsign": "TVASPTH",
              "broadcastLanguage": ["fr"],
              "isHD": True,
            },
            {
              "stationID": "55401",
              "name": "Cartoon Network Canada",
              "callsign": "CRTS",
              "broadcastLanguage": ["en"],
            },
            {
              "stationID": "55402",
              "name": "Cartoon Network HD Canada",
              "callsign": "CRTN",
              "broadcastLanguage": ["en"],
              "isHD": True,
            },
          ],
        }
      )
    return web.Response(status=404)

  matcher = make_test_matcher(
    raw_channels=[
      {
        "id": "IciRadioCanadaTele.ca",
        "name": "ICI Radio-Canada Télé",
        "alt_names": ["ICI Télé", "CBFT"],
        "country": "CA",
        "categories": ["general"],
      },
      {
        "id": "TVASports.ca",
        "name": "TVA Sports",
        "alt_names": [],
        "country": "CA",
        "categories": ["sports"],
      },
      {
        "id": "CartoonNetwork.ca",
        "name": "Cartoon Network",
        "alt_names": [],
        "country": "CA",
        "categories": ["animation"],
      },
    ],
    raw_feeds=[
      {
        "channel": "IciRadioCanadaTele.ca",
        "id": "CBFTDT",
        "name": "CBFT-DT",
        "is_main": False,
        "broadcast_area": ["c/CA"],
        "languages": ["fra"],
      },
      {
        "channel": "TVASports.ca",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "broadcast_area": ["c/CA"],
        "languages": ["fra"],
      },
      {
        "channel": "CartoonNetwork.ca",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "broadcast_area": ["c/CA"],
        "languages": ["eng"],
      },
    ],
  )

  async with MockHttpServer(sd_handler) as mock, mock.new_session() as client:
    sd = SchedulesDirectLineupProvider(
      username="u",
      password="p",
      base_url=f"{mock.base_url}/20141201",
      token_cache_path=tmp_path / "sd_token.json",
      client=client,
    )
    raw_lu = await sd.fetch_raw_lineup("CAN-0000001-X", postal_code="H3B")
    assert raw_lu.provider == "Bell Fibe TV"
    assert raw_lu.market == "Montréal (Cable)"
    sa, _ = run_side_a_cached(
      [raw_lu], matcher=matcher, cache_path=tmp_path / "sa_pair.json"
    )
    lu = project_raw_sd_lineup(raw_lu, side_a=sa, matcher=matcher)
    # All 3 SD/HD pairs (101+1101, 111+1111, 554+1554) cleanly collapsed into 3
    # unique networks!
    assert [c.chno for c in lu.channels] == [1101, 1111, 1554]
    by_no = {c.chno: c for c in lu.channels}
    assert by_no[1101].sd_chno == 101
    assert by_no[1101].name == "CBFT-DT"
    assert by_no[1101].tvg_id == "IciRadioCanadaTele.ca"
    assert by_no[1111].sd_chno == 111
    assert by_no[1554].sd_chno == 554


@pytest.mark.asyncio
async def test_retrieve_cable_lineup_filters_excluded_channels_post_pairing_without_cache_poisoning(
  tmp_path: Path,
) -> None:
  """Verify cached snapshots stay unfiltered while post filters apply."""
  state_dir = tmp_path / "state"
  write_mock_sd_snapshot(
    state_dir,
    make_mock_sd_lineup_payload(
      lineup_id="CAN-0000099-X",
      provider="Pair Provider",
      market="Test",
      stations=[
        {
          "stationID": "101",
          "name": "News SD",
          "callsign": "NEWS",
          "broadcastLanguage": ["en"],
        },
        {
          "stationID": "1101",
          "name": "News HD",
          "callsign": "NEWSHD",
          "broadcastLanguage": ["en"],
          "isHD": True,
        },
        {
          "stationID": "901",
          "name": "Music Lounge",
          "callsign": "MUS",
          "broadcastLanguage": ["en"],
        },
      ],
      channel_map=[
        {"stationID": "101", "channel": "101"},
        {"stationID": "1101", "channel": "1101"},
        {"stationID": "901", "channel": "901"},
      ],
    ),
  )
  matcher = make_test_matcher(
    raw_channels=[
      {
        "id": "News.ca",
        "name": "News",
        "alt_names": ["News SD", "News HD"],
        "country": "CA",
        "categories": ["news"],
      },
      {
        "id": "MusicLounge.ca",
        "name": "Music Lounge",
        "country": "CA",
        "categories": ["music"],
      },
    ],
    raw_feeds=[
      {
        "channel": "News.ca",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "broadcast_area": ["c/CA"],
        "languages": ["eng"],
      },
      {
        "channel": "MusicLounge.ca",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "broadcast_area": ["c/CA"],
        "languages": ["eng"],
      },
    ],
  )

  # Run 1 reads snapshot & excludes paired SD/HD 101+1101 and music 901.
  cfg_excl_music = AppConfig(
    project_root=tmp_path,
    state=StateConfig(state_dir=state_dir),
    lineup=LineupConfig(
      lineup_id="CAN-0000099-X",
      collapse_sd_dupes=True,
      exclude_audio=True,
      excluded_channels={101},
    ),
  )
  res1 = await retrieve_raw_lineup(cfg_excl_music)
  sa1, _ = run_side_a_cached(
    [res1.raw_lineup], matcher=matcher, cache_path=state_dir / "sa1.json"
  )
  proj1 = project_raw_sd_lineup(res1.raw_lineup, side_a=sa1, matcher=matcher)
  filtered1 = apply_lineup_filters(
    proj1,
    excluded_channels=cfg_excl_music.lineup.excluded_channels,
    exclude_audio=cfg_excl_music.lineup.exclude_audio,
  )
  assert [c.chno for c in filtered1.channels] == []

  # Run 2 reads the SAME unfiltered snapshot -> uncollapsed & unfiltered has all
  # 3 channels; collapsing with excluded_channels={101} removes paired HD 1101.
  cfg_unfiltered = AppConfig(
    project_root=tmp_path,
    state=StateConfig(state_dir=state_dir),
    lineup=LineupConfig(
      lineup_id="CAN-0000099-X",
      collapse_sd_dupes=False,
      exclude_audio=False,
      excluded_channels=set(),
    ),
  )
  res2 = await retrieve_raw_lineup(cfg_unfiltered)
  assert res2.from_cache is True
  proj2 = project_raw_sd_lineup(res2.raw_lineup, side_a=sa1, matcher=matcher)
  filtered2 = apply_lineup_filters(
    proj2,
    excluded_channels=cfg_unfiltered.lineup.excluded_channels,
    exclude_audio=cfg_unfiltered.lineup.exclude_audio,
  )
  assert [(c.chno, c.sd_chno) for c in filtered2.channels] == [
    (901, None),
    (1101, 101),
  ]

  paired_excluded = apply_lineup_filters(
    proj2,
    excluded_channels={101},
    exclude_audio=False,
  )
  assert [c.chno for c in paired_excluded.channels] == [901]


def test_sd_simulcast_collapse_bounded_pairing_and_same_cid_exclusions() -> (
  None
):
  """Verify same-dial collapse, bounded <2000 pairing, & simulcast tokens."""
  # Same-dial SD/HD simulcast title normalization strips trailing wrapper nouns.
  assert _raw_clean_simulcast_title("FYI HD") == _raw_clean_simulcast_title(
    "FYI Channel"
  )

  matcher = make_test_matcher(
    raw_channels=[
      {
        "id": "CineplexAction.ca",
        "name": "Cineplex Action",
        "country": "CA",
        "categories": ["movies"],
      },
      {
        "id": "TSN.ca",
        "name": "TSN",
        "country": "CA",
        "categories": ["sports"],
      },
    ],
    raw_feeds=[
      {
        "channel": "CineplexAction.ca",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "broadcast_area": ["c/CA"],
        "languages": ["eng"],
      },
      {
        "channel": "TSN.ca",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "broadcast_area": ["c/CA"],
        "languages": ["eng"],
      },
    ],
  )
  empty_sa = SideACacheDocument(
    fingerprint="",
    iptv_org_revision="",
    languages_digest="",
    overrides_digest="",
  )

  # Pass 2 pairing stays `< 2000` so >= 2000 satellite mirrors don't pair <1000.
  raw_bounded = RawSdLineup.from_payload(
    "CAN-0000001-X",
    make_mock_sd_lineup_payload(
      stations=[
        {"stationID": "250", "name": "Cineplex Action", "callsign": "CPACT"},
        {
          "stationID": "4250",
          "name": "Cineplex Action HD",
          "callsign": "CPACT",
          "isHD": True,
        },
        {"stationID": "10", "name": "TSN", "callsign": "TSN"},
        {
          "stationID": "11",
          "name": "TSN HD",
          "callsign": "TSNHD",
          "isHD": True,
        },
      ],
      channel_map=[
        {"stationID": "250", "channel": "250"},
        {"stationID": "4250", "channel": "4250"},
        {"stationID": "10", "channel": "101"},
        {"stationID": "11", "channel": "101"},
      ],
    ),
  )
  lu = project_raw_sd_lineup(raw_bounded, side_a=empty_sa, matcher=matcher)
  by_chno = {c.chno: c for c in lu.channels}
  assert 250 in by_chno and 4250 in by_chno
  assert by_chno[4250].sd_chno is None
  # Same-dial SD+HD simulcast collapses to the HD feed on dial 101.
  assert by_chno[101].gracenote_station_id == "11"


def test_text_utils_and_closed_rebrand_safety_guards() -> None:
  """Cover `text_utils` helpers and closed/replaced short-name guard."""
  assert callsign_stem(None) == ""
  assert callsign_stem("  ") == ""
  assert callsign_stem("CBFT-HD") == "CBFT"
  assert strip_xml_illegal_chars("") == ""
  assert strip_accents("ꜰɪꜱʏ ᴿᴬᵂ") == "fisy RAW"
  assert dedupe_casefold([" RDS ", "rds", "", "RDS  2"]) == ["RDS", "RDS 2"]

  # Closed short-name channel (`Star.ca -> EEntertainment.ca`) resolves
  # canonical ID directly, without spuriously binding `"Star"` / `"STARBL"`
  # to `EEntertainment.ca` via its legacy secondary alias.
  matcher = make_test_matcher(
    raw_channels=[
      {
        "id": "Star.ca",
        "name": "Star!",
        "alt_names": ["Star"],
        "country": "CA",
        "closed": "2010-11-01",
        "replaced_by": "EEntertainment.ca",
      },
      {
        "id": "EEntertainment.ca",
        "name": "E!",
        "alt_names": ["Entertainment"],
        "country": "CA",
        "categories": ["entertainment"],
      },
    ],
    raw_feeds=[
      {
        "channel": "EEntertainment.ca",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "broadcast_area": ["c/CA"],
        "languages": ["eng"],
      },
    ],
  )
  assert matcher.resolve_canonical("Star.ca") == "EEntertainment.ca"
  imp = SdLineupImporter("CAN-0000001-X", matcher.taxonomy)
  res = matcher.match(
    imp.parse({"stationID": "9", "name": "Star", "callsign": "STARBL"})
  )
  assert res.status != "matched"

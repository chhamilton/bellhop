"""Tests for the pluggable `LineupProvider` interface and backends.

Covers `SchedulesDirectLineupProvider` and `YamlLineupProvider`.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from aiohttp import web

from bellhop.config import (
  AppConfig,
  LineupConfig,
  SchedulesDirectConfig,
  StateConfig,
)
from bellhop.pipeline.iptv_org import IptvOrgIndex
from bellhop.pipeline.lineup_retriever import (
  LineupRetrieverError,
  build_default_providers,
  retrieve_cable_lineup,
  select_lineup_provider,
)
from bellhop.pipeline.matcher import ChannelMatcher
from bellhop.pipeline.models import XtreamStream
from bellhop.pipeline.providers import (
  RawProviderSlot,
  SchedulesDirectLineupProvider,
  YamlLineupProvider,
  hash_sd_password,
  normalize_provider_slots,
)
from bellhop.pipeline.providers.schedules_direct import (
  _sd_clean_simulcast_title,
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

    # Retrieve lineup via Phase (1) `retrieve_cable_lineup` + verify SD/HD
    # pairing & monthly cache
    cfg = AppConfig(
      project_root=tmp_path,
      lineup=LineupConfig(
        backend="schedules_direct",
        lineup_id="CAN-0000001-X",
        postal_code="H3B",
      ),
      state=StateConfig(state_dir=Path("state")),
    )
    res1 = await retrieve_cable_lineup(cfg, providers=[sd])
    assert res1.backend == "schedules_direct"
    assert not res1.from_cache
    assert res1.lineup.provider == "Bell Fibe TV - Montreal (Digital)"
    # 5 raw slots (101, 1101, 108, 1108, 1109) paired into 3 unique networks
    # (total_dial_positions=5)!
    assert len(res1.lineup.channels) == 3
    assert res1.lineup.total_dial_positions == 5

    ch_by_no = {c.chno: c for c in res1.lineup.channels}
    assert ch_by_no[1101].sd_chno == 101
    assert ch_by_no[1101].language == "fr"
    assert ch_by_no[1108].sd_chno == 108
    assert ch_by_no[1108].group == "Sports (1108–1109)"
    # Automatic sibling exclusion inferred: RDS (1108) excludes "rds 2" so
    # RDS2 never bleeds into RDS!
    assert "rds 2" in ch_by_no[1108].exclude

    # Second call reuses monthly snapshot
    res2 = await retrieve_cable_lineup(cfg, providers=[sd])
    assert res2.from_cache

    # 4. Verify Phase (3) ChannelMatcher matches raw IPTV streams against
    #    dynamic Gracenote channels
    matcher = ChannelMatcher(
      [
        XtreamStream(
          stream_id=1,
          name="CA FR: ICI RADIO-CANADA MONTREAL FHD",
          epg_channel_id="CBFT.ca",
        ),
        XtreamStream(
          stream_id=2, name="CA FR: RDS 2 FHD", epg_channel_id="RDS2.ca"
        ),
        XtreamStream(
          stream_id=3, name="CA FR: RDS FHD", epg_channel_id="RDS.ca"
        ),
      ]
    )
    assert matcher.find_candidates(ch_by_no[1101])[0].stream.stream_id == 1
    assert matcher.find_candidates(ch_by_no[1108])[0].stream.stream_id == 3
    assert matcher.find_candidates(ch_by_no[1109])[0].stream.stream_id == 2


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
        backend="schedules_direct",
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
    res = await retrieve_cable_lineup(cfg, providers=[sd])
    assert state["token_calls"] == 1
    assert res.backend == "schedules_direct"
    assert state["added_lineup"] is True
    assert len(res.lineup.channels) == 2
    assert res.lineup.total_dial_positions == 3
    rds_ch = next(c for c in res.lineup.channels if c.chno == 1108)
    assert rds_ch.sd_chno == 108
    assert rds_ch.gracenote_station_id == "64201"
    assert rds_ch.language == "fr"


def test_provider_selection_registry_routing(tmp_path: Path) -> None:
  repo_yaml = (
    Path(__file__).resolve().parents[1]
    / "data"
    / "lineups"
    / "bell_fibe_montreal.yaml"
  )
  cfg = AppConfig(
    project_root=tmp_path,
    lineup=LineupConfig(
      file=repo_yaml,
      schedules_direct=SchedulesDirectConfig(username="u", password="p"),
    ),
  )
  providers = build_default_providers(cfg)

  with pytest.raises(LineupRetrieverError):
    select_lineup_provider(
      "TVG-9100000001", backend_hint="auto", providers=providers
    )
  assert isinstance(
    select_lineup_provider(
      "CAN-0000001-X", backend_hint="auto", providers=providers
    ),
    SchedulesDirectLineupProvider,
  )
  assert isinstance(
    select_lineup_provider(
      "CAN-BELLFIBE-MTL-X", backend_hint="auto", providers=providers
    ),
    YamlLineupProvider,
  )
  assert isinstance(
    select_lineup_provider(
      "CAN-0000002-X", backend_hint="schedules_direct", providers=providers
    ),
    SchedulesDirectLineupProvider,
  )
  assert isinstance(
    select_lineup_provider(
      "SD:USA-NY10001-X", backend_hint="auto", providers=providers
    ),
    SchedulesDirectLineupProvider,
  )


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

  iptv_idx = IptvOrgIndex.from_json_payloads(
    channels_raw=[
      {
        "id": "IciRadioCanadaTele.ca",
        "name": "ICI Radio-Canada Télé",
        "alt_names": ["ICI Télé"],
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
    feeds_raw=[
      {
        "channel": "IciRadioCanadaTele.ca",
        "id": "CBFTDT",
        "name": "CBFT-DT",
        "is_main": False,
        "languages": ["fra"],
      }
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
    lu = await sd.retrieve_lineup(
      "CAN-0000001-X", postal_code="H3B", iptv_org_index=iptv_idx
    )
    assert lu.provider == "Bell Fibe TV"
    assert lu.market == "Montréal (Cable)"
    # All 3 SD/HD pairs (101+1101, 111+1111, 554+1554) cleanly collapsed into 3
    # unique networks!
    assert [c.chno for c in lu.channels] == [1101, 1111, 1554]
    by_no = {c.chno: c for c in lu.channels}
    assert by_no[1101].sd_chno == 101
    assert by_no[1101].name == "ICI Radio-Canada Télé (CBFT)"
    assert by_no[1101].tvg_id == "IciRadioCanadaTele.ca"
    assert by_no[1111].sd_chno == 111
    assert by_no[1554].sd_chno == 554


@pytest.mark.asyncio
async def test_retrieve_cable_lineup_filters_excluded_channels_post_pairing_without_cache_poisoning(
  tmp_path: Path,
) -> None:
  """Verify cached lineups store unfiltered slots & apply cfg exclusions."""
  yam_path = tmp_path / "sample.yaml"
  yam_path.write_text(
    """\
lineup_id: "CAN-0000099-X"
provider: "Pair Provider"
market: "Test"
channels:
  - chno: 101
    name: "News SD"
    callsign: "NEWS"
    group: "News"
    language: "en"
  - chno: 1101
    sd_chno: 101
    name: "News HD"
    callsign: "NEWSHD"
    group: "News"
    language: "en"
  - chno: 901
    name: "Music Lounge"
    callsign: "MUS"
    group: "Music & Audio"
    language: "en"
""",
    encoding="utf-8",
  )

  # Run 1 caches unfiltered snapshot while returning filtered channels for cfg1.
  cfg_excl_music = AppConfig(
    project_root=tmp_path,
    state=StateConfig(state_dir=tmp_path / "state"),
    lineup=LineupConfig(
      backend="yaml",
      lineup_id="CAN-0000099-X",
      file=yam_path,
      numbering_mode="hd",
      exclude_audio=True,
      excluded_channels={101},
    ),
  )
  res1 = await retrieve_cable_lineup(cfg_excl_music)
  assert [c.chno for c in res1.lineup.channels] == []

  # Run 2 reads the SAME unfiltered cache -> returns all 3 unfiltered slots.
  cfg_unfiltered = AppConfig(
    project_root=tmp_path,
    state=StateConfig(state_dir=tmp_path / "state"),
    lineup=LineupConfig(
      backend="yaml",
      lineup_id="CAN-0000099-X",
      file=yam_path,
      numbering_mode="hd",
      exclude_audio=False,
      excluded_channels=set(),
    ),
  )
  res2 = await retrieve_cable_lineup(cfg_unfiltered)
  assert res2.from_cache is True
  assert sorted(c.chno for c in res2.lineup.channels) == [101, 901, 1101]

  # Post-pairing `excluded_channels={101}` in `normalize_provider_slots` also
  # excludes paired HD channel `1101` (`sd_chno=101`).
  paired_excluded = normalize_provider_slots(
    [
      RawProviderSlot(chno=101, raw_name="News SD", callsign="NEWS"),
      RawProviderSlot(chno=1101, raw_name="News HD", callsign="NEWSHD"),
    ],
    excluded_channels={101},
  )
  assert paired_excluded == []


def test_sd_simulcast_collapse_bounded_pairing_and_same_cid_exclusions() -> (
  None
):
  """Verify same-dial collapse, bounded <2000 pairing, & same-cid exclusion."""
  # Same-dial SD/HD simulcast title normalization strips trailing wrapper nouns.
  assert _sd_clean_simulcast_title("FYI HD") == _sd_clean_simulcast_title(
    "FYI Channel"
  )

  # Pass 2 pairing stays `< 2000` so >= 2000 satellite mirrors don't pair <1000.
  paired = normalize_provider_slots(
    [
      RawProviderSlot(chno=250, raw_name="Cineplex Action", callsign="CPACT"),
      RawProviderSlot(
        chno=4250, raw_name="Cineplex Action HD", callsign="CPACT"
      ),
    ],
  )
  by_chno = {c.chno: c for c in paired}
  assert 250 in by_chno and 4250 in by_chno
  assert by_chno[4250].sd_chno is None

  # Dual-dial channels sharing the same `channel_id` (e.g. TSN 1380 + TSN1 1401)
  # must not exclude each other's tokens.
  slots = normalize_provider_slots(
    [
      RawProviderSlot(
        chno=1380,
        raw_name="TSN",
        callsign="TSN",
        station_id="34313",
      ),
      RawProviderSlot(
        chno=1401,
        raw_name="TSN1",
        callsign="TSN1",
        station_id="34313",
      ),
      RawProviderSlot(
        chno=1402,
        raw_name="TSN2",
        callsign="TSN2",
        station_id="34314",
      ),
    ],
  )
  by_no = {c.chno: c for c in slots}
  assert "tsn 1" not in [e.lower() for e in by_no[1380].exclude]
  assert "tsn 2" in [e.lower() for e in by_no[1380].exclude]


def test_normalizer_and_iptv_org_alias_safety_guards() -> None:
  """Block nested acronyms, generic CS tokens, & short closed rebrands."""
  normed = normalize_provider_slots(
    [
      RawProviderSlot(chno=1, raw_name="ATN Music Channel", callsign="ATNMTVI"),
      RawProviderSlot(
        chno=2, raw_name="Fanatiz 1", callsign="FAN1", country="USA"
      ),
      RawProviderSlot(
        chno=3, raw_name="ESPNEWS", callsign="ESPNW", country="USA"
      ),
      RawProviderSlot(
        chno=4, raw_name="Télé-Mag", callsign="TELE", language="fr"
      ),
      RawProviderSlot(
        chno=5,
        raw_name="Living Faith Network",
        callsign="FAITH",
        country="USA",
      ),
      RawProviderSlot(chno=6, raw_name="Mega Cosmos", callsign="MEGATV"),
      RawProviderSlot(
        chno=7,
        raw_name="Ici Radio-Canada Première",
        callsign="CJBRRAD",
        network_name="Société Radio-Canada",
        language="fr",
      ),
      RawProviderSlot(
        chno=8, raw_name="TV5 Unis", callsign="UNIS", language="fr"
      ),
      RawProviderSlot(
        chno=9, raw_name="Télé-Mag", callsign="TELEHD", language="fr"
      ),
      RawProviderSlot(
        chno=10,
        raw_name="KIRO 7",
        callsign="KIRO7SD",
        country="CAN",
      ),
    ],
    postal_code="H3B",
    pair_sd_hd=False,
  )
  by_no = {c.chno: c for c in normed}
  assert "AMC" not in by_no[1].aliases
  assert "F1" not in by_no[2].aliases
  assert "ESPN" not in by_no[3].aliases
  assert "TELE" not in by_no[4].aliases
  assert "FAITH" not in by_no[5].aliases
  assert "MEGATV" not in by_no[6].aliases
  assert "ICI Radio-Canada Télé" not in by_no[7].aliases
  assert "UNIS" in by_no[8].aliases
  assert "TELEHD" not in by_no[9].aliases
  assert "TELE" not in by_no[9].aliases
  assert "KIRO" in by_no[10].aliases
  assert "seattle" in by_no[10].regions

  # Short generic active channel (`Star` / `STARBL`) must not map to defunct
  # closed chain (`Star!.ca -> E!.ca`) or secondary `alt_names` on `E!`.
  idx = IptvOrgIndex.from_json_payloads(
    channels_raw=[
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
        "alt_names": ["Entertainment", "Star!"],
        "country": "CA",
      },
    ],
    feeds_raw=[],
  )
  assert idx.lookup("Star", callsign="STARBL", country="CA") is None


def test_normalizer_and_text_utils_edge_cases() -> None:
  """Cover normalizer parens, Pacific suffixes, markets, pairing, & text."""
  from bellhop.common.text_utils import (
    callsign_stem,
    dedupe_casefold,
    strip_accents,
    strip_xml_illegal_chars,
  )

  # text_utils helpers (empty guards, small-cap folding, dedupe)
  assert callsign_stem(None) == ""
  assert callsign_stem("  ") == ""
  assert callsign_stem("CBFT-HD") == "CBFT"
  assert strip_xml_illegal_chars("") == ""
  assert strip_accents("ꜰɪꜱʏ ᴿᴬᵂ") == "fisy RAW"
  assert dedupe_casefold([" RDS ", "rds", "", "RDS  2"]) == ["RDS", "RDS 2"]

  slots = normalize_provider_slots(
    [
      RawProviderSlot(chno=0, raw_name="Skipped Zero"),
      RawProviderSlot(chno=1, raw_name="CTV (Toronto)", callsign="CFTO"),
      RawProviderSlot(chno=2, raw_name="CHCH (Independent)", callsign="CHCH"),
      RawProviderSlot(chno=3, raw_name="TSN Pacific", callsign="TSNHDP"),
      RawProviderSlot(chno=4, raw_name="HBO West", callsign="HBO-W"),
      RawProviderSlot(chno=5, raw_name="TMC", callsign="TMCW"),
      RawProviderSlot(chno=6, raw_name="TSN", callsign="TSNHW"),
      RawProviderSlot(
        chno=7, raw_name="DIRECTV Lifetime", callsign="LIFE", country="USA"
      ),
      RawProviderSlot(
        chno=8, raw_name="DIRECTV Cinema", callsign="DTVC", country="USA"
      ),
      RawProviderSlot(
        chno=9, raw_name="5Starmax East", callsign="5MAX", country="USA"
      ),
      RawProviderSlot(
        chno=10,
        raw_name="Historia - Canal Histoire",
        callsign="HIST",
        language="fr",
      ),
      RawProviderSlot(
        chno=11, raw_name="The Movie Channel", callsign="TMC", country="USA"
      ),
      RawProviderSlot(
        chno=12, raw_name="Oxygen True Crime", callsign="OXYG", country="USA"
      ),
      RawProviderSlot(
        chno=13, raw_name="SHO 2", callsign="SHO2", country="USA"
      ),
      RawProviderSlot(
        chno=14,
        raw_name="WNBC-DT",
        callsign="WNBC-DT",
        network_name="National Broadcasting Company",
        country="USA",
      ),
      RawProviderSlot(chno=15, raw_name="FX", callsign="FX", country="USA"),
      RawProviderSlot(
        chno=16, raw_name="Bravo East", callsign="BRAVO", country="USA"
      ),
      RawProviderSlot(
        chno=17,
        raw_name="Home & Garden Television",
        callsign="HGTV",
        country="USA",
      ),
      RawProviderSlot(
        chno=18,
        raw_name="World Fishing Network Plus",
        callsign="WFNP",
        country="USA",
      ),
      RawProviderSlot(
        chno=19, raw_name="Rai Italia", callsign="RAI", language="it"
      ),
      RawProviderSlot(
        chno=20, raw_name="Univision", callsign="UNI", country="USA"
      ),
      RawProviderSlot(chno=21, raw_name="TSN East", callsign="TSNE"),
      RawProviderSlot(
        chno=22, raw_name="Local US", callsign="KBOI", country="USA"
      ),
      RawProviderSlot(
        chno=23, raw_name="UK Sample", callsign="UKS", country="GBR"
      ),
      RawProviderSlot(chno=25, raw_name="TSN", callsign="TSN"),
      RawProviderSlot(chno=525, raw_name="TSN HD", callsign="TSNHD"),
      RawProviderSlot(chno=505, raw_name="Weather Network", callsign="CWM"),
      RawProviderSlot(
        chno=1505,
        raw_name="The Weather Network Canada HD",
        callsign="TWN",
      ),
    ],
    postal_code="K1A",
    market="Ottawa, ON",
  )
  by_no = {c.chno: c for c in slots}
  assert 0 not in by_no
  assert "CTV Toronto" in by_no[1].aliases
  assert "Toronto" not in by_no[1].aliases
  assert "Independent" in by_no[2].aliases
  assert "CHCH Independent" in by_no[2].aliases
  assert "west" in by_no[3].regions
  assert "west" in by_no[4].regions
  assert "TMC" in by_no[5].aliases and "west" in by_no[5].regions
  assert "TSN" in by_no[6].aliases and "west" in by_no[6].regions
  assert "Lifetime" in by_no[7].aliases
  assert "Cinema" not in by_no[8].aliases
  assert "Starmax East" in by_no[9].aliases
  assert "Historia" in by_no[10].aliases
  assert "TMC" in by_no[11].aliases
  assert "Oxygen" in by_no[12].aliases
  assert "Showtime 2" in by_no[13].aliases
  assert by_no[14].name == "NBC (WNBC)"
  assert "NBC WNBC" in by_no[14].aliases
  assert "FX" in by_no[15].aliases
  assert "BRAVO" not in by_no[16].aliases
  assert "HGTV" in by_no[17].aliases
  assert "WFN Plus" in by_no[18].aliases
  assert by_no[19].language == "it"
  assert by_no[20].language == "es"
  assert "ottawa" not in by_no[21].regions
  assert "ottawa" not in by_no[22].regions
  assert "gb" in by_no[23].regions
  assert by_no[525].sd_chno == 25
  assert by_no[1505].sd_chno == 505

  # Headend regional inference across Calgary, Burlington VT, and Chicago IL
  cal = normalize_provider_slots(
    [RawProviderSlot(chno=1, raw_name="Local Cable", country="CAN")],
    postal_code="T2P",
    market="Calgary, AB",
  )[0]
  assert {"calgary", "ab", "west"} <= set(cal.regions)

  vt = normalize_provider_slots(
    [RawProviderSlot(chno=1, raw_name="Local Cable", country="USA")],
    postal_code="05602",
    market="Burlington, VT",
  )[0]
  assert {"burlington", "vt", "us"} <= set(vt.regions)

  chi = normalize_provider_slots(
    [RawProviderSlot(chno=1, raw_name="Local Cable", country="USA")],
    postal_code="60601",
    market="Chicago, IL",
  )[0]
  assert {"chicago", "il", "us"} <= set(chi.regions)

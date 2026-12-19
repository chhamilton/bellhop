"""Tests for Phase (6) Xtream API JSON playlists and passthrough EPG."""

from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest
from aiohttp import web

from bellhop.cli import main as cli_main
from bellhop.config import (
  AppConfig,
  EpgConfig,
  LineupConfig,
  OutputConfig,
  XtreamConfig,
)
from bellhop.pipeline.iptv_org import IptvOrgStore
from bellhop.pipeline.lineup_loader import CableLineup
from bellhop.pipeline.mapping_state import (
  mapping_document_to_mapped_channels,
  reconcile_two_sided_mapping,
)
from bellhop.pipeline.matching import (
  SideACacheDocument,
  SideACacheEntry,
  SideBCacheDocument,
  SideBCacheEntry,
  ThreeBandMatcher,
  partition_lineup_filters,
)
from bellhop.pipeline.models import (
  LineupChannel,
  MappedChannel,
  MatchCandidate,
  XtreamAccountInfo,
  XtreamStream,
)
from bellhop.pipeline.xtream_exporter import (
  build_xtream_export_bundle,
  stage_xtream_playlist_and_guide,
)
from bellhop.xtream import XtreamCatalog, load_catalog_from_json
from tests.conftest import (
  TEST_PASSWORD_HASH,
  make_mini_iptv_org_dir,
  make_mock_sd_lineup_payload,
  make_test_account,
  write_mock_sd_snapshot,
)
from tests.http_mock import MockHttpServer

SAMPLE_XMLTV = """\
<?xml version="1.0" encoding="UTF-8"?>
<tv generator-info-name="MockProviderEPG">
  <channel id="ICITeleMontreal.ca">
    <display-name>CA FR: ICI MONTREAL RAW</display-name>
  </channel>
  <programme start="20261116180000 -0500" stop="20261116190000 -0500" channel="ICITeleMontreal.ca">
    <title lang="fr">Le Téléjournal 18h</title>
  </programme>
</tv>
"""


def _sample_lineup_and_catalog() -> tuple[CableLineup, XtreamCatalog]:
  lineup = CableLineup(
    lineup_id="CAN-BELLFIBE-MTL-X",
    provider="Bell Fibe TV",
    market="Montréal, QC",
    postal_prefix="H3B",
    channels=[
      LineupChannel(
        chno=1101,
        sd_chno=101,
        name="ICI Radio-Canada Télé (Montréal)",
        callsign="CBFT-DT",
        tvg_id="ICITeleMontreal.ca",
        gracenote_station_id="10101",
        logo="https://raw.githubusercontent.com/tv-logo/tv-logos/main/countries/canada/ici-tele-ca.png",
        group="Francophone — Généraliste (Montréal)",
        language="fr",
      ),
      LineupChannel(
        chno=1108,
        sd_chno=108,
        name="RDS",
        callsign="RDS",
        tvg_id="RDS.ca",
        gracenote_station_id="10108",
        logo="https://raw.githubusercontent.com/tv-logo/tv-logos/main/countries/canada/rds-ca.png",
        group="Sports",
        language="fr",
      ),
    ],
  )
  catalog = XtreamCatalog(
    account=XtreamAccountInfo(
      username="sub_user",
      status="Active",
      max_connections=1,
      server_protocol="http",
      server_port="80",
    ),
    categories={"99": "CA| FR RAW"},
    streams=[
      XtreamStream(
        stream_id=410101,
        name="CA FR: ICI RADIO-CANADA MONTREAL ᶠᴴᴰ",
        category_id="99",
        category_name="CA| FR RAW",
        stream_icon="http://raw-provider.example/ugly_icon_1.png",
        epg_channel_id="ICITeleMontreal.ca",
        num=8812,
      ),
      XtreamStream(
        stream_id=410108,
        name="CA FR: RDS ᴿᴬᵂ ⁶⁰ᶠᵖˢ",
        category_id="99",
        category_name="CA| FR RAW",
        stream_icon="http://raw-provider.example/ugly_icon_2.png",
        epg_channel_id="RDS.ca",
        num=8849,
      ),
    ],
  )
  return lineup, catalog


@pytest.mark.asyncio
async def test_phase6_xtream_export_collapsed_hd_and_passthrough_epg(
  tmp_path: Path,
) -> None:
  lineup, catalog = _sample_lineup_and_catalog()

  gzipped_body = gzip.compress(SAMPLE_XMLTV.encode("utf-8"))
  probed_urls: list[str] = []

  def mock_epg(req: web.Request) -> web.Response:
    probed_urls.append(str(req.url))
    assert req.path == "/xmltv.php"
    assert req.query.get("username") == "sub_user"
    assert req.query.get("password") == "secret_pw"
    return web.Response(
      status=200,
      headers={"Content-Type": "application/gzip"},
      body=gzipped_body,
    )

  from tests.conftest import make_test_account

  cfg = AppConfig(
    project_root=tmp_path,
    accounts=(
      make_test_account(
        upstream_username="sub_user", upstream_password="secret_pw"
      ),
    ),
    xtream=XtreamConfig(
      server_url="http://provider.example",
      stream_format="ts",
    ),
    lineup=LineupConfig(
      lineup_id="CAN-0000001-X",
    ),
    epg=EpgConfig(verify=True),
    output=OutputConfig(xtream_dir=Path("output/xtream")),
  )

  iptv_dir = make_mini_iptv_org_dir(tmp_path / "iptv_org")
  matcher = ThreeBandMatcher.from_store(IptvOrgStore(iptv_dir))
  side_a = SideACacheDocument(
    fingerprint="sa1",
    iptv_org_revision="mini-test-rev",
    languages_digest="l1",
    overrides_digest="none",
    entries={
      "10101": SideACacheEntry(
        station_id="10101",
        status="matched",
        channel_id="ICITeleMontreal.ca",
        feed_id="Main",
      ),
      "10108": SideACacheEntry(
        station_id="10108",
        status="matched",
        channel_id="RDS.ca",
        feed_id="Main",
      ),
    },
  )
  side_b = SideBCacheDocument(
    fingerprint="sb1",
    iptv_org_revision="mini-test-rev",
    languages_digest="l1",
    preprocess_digest="none",
    overrides_digest="none",
    entries={
      ("CA| FR RAW", "CA FR: ICI RADIO-CANADA MONTREAL ᶠᴴᴰ"): SideBCacheEntry(
        category_name="CA| FR RAW",
        stream_name="CA FR: ICI RADIO-CANADA MONTREAL ᶠᴴᴰ",
        status="matched",
        channel_id="ICITeleMontreal.ca",
        feed_id="Main",
        tech_tags=("FHD",),
      ),
      ("CA| FR RAW", "CA FR: RDS ᴿᴬᵂ ⁶⁰ᶠᵖˢ"): SideBCacheEntry(
        category_name="CA| FR RAW",
        stream_name="CA FR: RDS ᴿᴬᵂ ⁶⁰ᶠᵖˢ",
        status="matched",
        channel_id="RDS.ca",
        feed_id="Main",
        tech_tags=("RAW", "60FPS"),
      ),
    },
  )

  doc = reconcile_two_sided_mapping(
    None,
    lineup,
    catalog,
    cfg,
    side_a=side_a,
    side_b=side_b,
    matcher=matcher,
  )
  mappings = mapping_document_to_mapped_channels(doc, lineup)

  async with MockHttpServer(mock_epg) as mock, mock.new_session() as client:
    staged = await stage_xtream_playlist_and_guide(
      lineup,
      mappings,
      cfg,
      account=catalog.account,
      client=client,
    )
    staged.commit()
    res = staged.result

  assert len(probed_urls) == 1
  assert res.emitted_streams == 2
  assert res.emitted_categories == 3
  assert res.channels_with_official_logo == 2
  assert res.channels_with_guide_id == 2
  assert res.epg_verified is True
  assert res.epg_verification is not None
  assert res.epg_verification.format_detected == "xmltv_gzip"
  assert (
    res.xmltv_url
    == "http://provider.example/xmltv.php?username=sub_user&password=secret_pw"
  )
  assert "secret_pw" not in res.xmltv_url_redacted

  # Passthrough mode must NOT emit static get_epg.json or xmltv.xml files
  xt_dir = tmp_path / "output" / "xtream"
  assert not (xt_dir / "get_epg.json").exists()
  assert not (xt_dir / "xmltv.xml").exists()

  # 1. Inspect get_live_categories.json (Option 1A: "1": "All" + semantic)
  cats = json.loads(res.live_categories_path.read_text(encoding="utf-8"))
  assert cats == [
    {
      "category_id": "1",
      "category_name": "All",
      "parent_id": 0,
    },
    {
      "category_id": "2",
      "category_name": "Francophone — Généraliste (Montréal)",
      "parent_id": 0,
    },
    {
      "category_id": "3",
      "category_name": "Sports",
      "parent_id": 0,
    },
  ]

  # 2. Inspect get_live_streams.json (dial `stream_id = chno`, upstream ID in
  #    `guide.upstream_stream_id`)
  streams = json.loads(res.live_streams_path.read_text(encoding="utf-8"))
  assert len(streams) == 2

  s_ici = streams[0]
  assert s_ici["num"] == 1101
  assert s_ici["name"] == "ICI Radio-Canada Télé (Montréal)"
  assert s_ici["stream_type"] == "live"
  assert s_ici["stream_id"] == 1101
  assert s_ici["guide"]["upstream_stream_id"] == 410101
  assert s_ici["stream_icon"] == (
    "https://raw.githubusercontent.com/tv-logo/tv-logos/main/countries/canada/ici-tele-ca.png"
  )
  assert s_ici["epg_channel_id"] == "sd.10101"
  assert s_ici["guide"]["official_tvg_id"] == "ICITeleMontreal.ca"
  assert s_ici["category_id"] == "2"
  assert s_ici["category_ids"] == [1, 2]
  assert s_ici["custom_sid"] == "1101"
  assert s_ici["direct_source"] == ""
  assert s_ici["guide"]["fallback_stream_ids"] == []
  assert "epg_listings" not in s_ici["guide"]

  # 3. Inspect passthrough EPG metadata (no leaked URL creds) & round-trip.
  bundle = json.loads(res.bundle_path.read_text(encoding="utf-8"))
  assert bundle["lineup_info"]["all_category_id"] == "1"
  assert bundle["server_info"]["xmltv_url"] == ""
  assert bundle["epg_guide"]["mode"] == "passthrough"
  assert bundle["epg_guide"]["xmltv_url"] == ""
  assert bundle["epg_guide"]["verified"] is True
  assert "secret_pw" not in bundle["epg_guide"]["verification"]["url"]
  assert "secret_pw" not in json.dumps(bundle)
  assert bundle["missing_channels"] == []

  roundtrip = load_catalog_from_json(res.bundle_path)
  assert roundtrip.account.username == "sub_user"
  assert roundtrip.categories == {
    "1": "All",
    "2": "Francophone — Généraliste (Montréal)",
    "3": "Sports",
  }
  assert [(s.num, s.name, s.stream_id) for s in roundtrip.streams] == [
    (1101, "ICI Radio-Canada Télé (Montréal)", 1101),
    (1108, "RDS", 1108),
  ]


def test_phase6_both_sd_and_hd_dial_positions_and_cli_commands(
  tmp_path: Path,
) -> None:
  _, catalog = _sample_lineup_and_catalog()

  input_catalog_path = tmp_path / "raw_catalog.json"
  input_catalog_path.write_text(
    json.dumps(
      [
        {
          "stream_id": s.stream_id,
          "name": s.name,
          "category_id": s.category_id,
          "stream_icon": s.stream_icon,
          "epg_channel_id": s.epg_channel_id,
          "num": s.num,
        }
        for s in catalog.streams
      ]
    ),
    encoding="utf-8",
  )
  epg_xml_path = tmp_path / "guide.xml"
  epg_xml_path.write_text(SAMPLE_XMLTV, encoding="utf-8")

  creds_path = tmp_path / "credentials.yaml"
  creds_path.write_text(
    f"""\
accounts:
  pipeline_user:
    email: "pipe@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    xtream_username: "xtpipe01"
    xtream_password: "xtpass01"
    upstream_username: "u"
    upstream_password: "super_secret_upstream_pw"
    pipeline: true
""",
    encoding="utf-8",
  )

  state_dir = tmp_path / "state"
  write_mock_sd_snapshot(
    state_dir,
    make_mock_sd_lineup_payload(
      lineup_id="CAN-0000001-X",
      provider="Sample Fiber TV",
      market="Montréal, QC",
      stations=[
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
        },
        {
          "stationID": "10108",
          "name": "RDS",
          "callsign": "RDS",
          "affiliate": "RDS",
          "broadcastLanguage": ["fr"],
          "descriptionLanguage": ["fr"],
        },
      ],
      channel_map=[
        {"stationID": "10101", "channel": "101"},
        {"stationID": "10101", "channel": "1101"},
        {"stationID": "10108", "channel": "108"},
        {"stationID": "10108", "channel": "1108"},
      ],
    ),
  )
  out_report = tmp_path / "output" / "report.json"
  xtream_dir = tmp_path / "output" / "xtream_both"

  cfg_both_path = tmp_path / "config_both.yaml"
  cfg_both_path.write_text(
    f"""\
credentials_file: "{creds_path}"
paths:
  state_dir: "{state_dir}"
  seed_json: "{input_catalog_path}"
  xmltv_file: "{epg_xml_path}"
  report_path: "{out_report}"
  xtream_output_dir: "{xtream_dir}"
upstream_xtream:
  server_url: "http://provider.example"
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
  epg:
    verify: true
""",
    encoding="utf-8",
  )

  rc = cli_main(
    ["run", "--config", str(cfg_both_path), "--skip", "validate", "--quiet"]
  )
  assert rc == 0

  # Report exists cleanly without leaking secrets; Xtream bundle omits creds.
  assert out_report.is_file()
  assert "super_secret_upstream_pw" not in out_report.read_text(
    encoding="utf-8"
  )

  both_streams = json.loads(
    (xtream_dir / "get_live_streams.json").read_text(encoding="utf-8")
  )
  assert [s["num"] for s in both_streams] == [101, 108, 1101, 1108]
  assert all(s["direct_source"] == "" for s in both_streams)
  by_num = {int(s["num"]): s for s in both_streams}
  assert by_num[101]["guide"]["is_duplicate"] is True
  assert by_num[101]["guide"]["canonical_chno"] == 1101
  assert by_num[101]["category_ids"] == [1]
  assert by_num[101]["epg_channel_id"] == by_num[1101]["epg_channel_id"]
  assert by_num[1101]["guide"]["is_duplicate"] is False
  assert len(by_num[1101]["category_ids"]) == 2
  assert by_num[108]["guide"]["is_duplicate"] is True
  assert by_num[108]["guide"]["canonical_chno"] == 1108
  assert by_num[108]["epg_channel_id"] == by_num[1108]["epg_channel_id"]

  bundle = json.loads(
    (xtream_dir / "bellhop_xtream_playlist.json").read_text(encoding="utf-8")
  )
  assert bundle["server_info"]["xmltv_url"] == ""
  assert bundle["epg_guide"]["mode"] == "passthrough"
  assert bundle["epg_guide"]["verified"] is True
  assert not (xtream_dir / "xmltv.xml").exists()
  assert not (xtream_dir / "get_epg.json").exists()

  # Re-running `--phase export` deterministically preserves Option 1A export.
  xtream_reexport_dir = tmp_path / "output" / "xtream_reexport"
  cfg_re_path = tmp_path / "config_re.yaml"
  cfg_re_path.write_text(
    f"""\
credentials_file: "{creds_path}"
paths:
  state_dir: "{state_dir}"
  xtream_output_dir: "{xtream_reexport_dir}"
upstream_xtream:
  server_url: "http://provider.example"
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
  epg:
    verify: false
""",
    encoding="utf-8",
  )
  rc2 = cli_main(
    ["run", "--config", str(cfg_re_path), "--phase", "export", "--quiet"]
  )
  assert rc2 == 0
  re_streams = json.loads(
    (xtream_reexport_dir / "get_live_streams.json").read_text(encoding="utf-8")
  )
  assert [s["num"] for s in re_streams] == [101, 108, 1101, 1108]
  assert [s["num"] for s in re_streams if not s["guide"]["is_duplicate"]] == [
    1101,
    1108,
  ]


@pytest.mark.asyncio
async def test_verify_epg_endpoint_redacts_secrets_in_error_and_bundle(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  """Verify failed `verify_epg_endpoint` error strings never leak passwords."""
  import aiohttp

  from bellhop.epg.xmltv import verify_epg_endpoint

  cfg = AppConfig(
    project_root=tmp_path,
    accounts=(
      make_test_account(
        upstream_username="sub_user", upstream_password="s3cr3t_epg_pw"
      ),
    ),
    xtream=XtreamConfig(
      server_url="http://provider.example",
      stream_format="ts",
    ),
    output=OutputConfig(xtream_dir=tmp_path / "output" / "xtream"),
  )

  def _fail_get(*_args: object, **_kwargs: object) -> object:
    raise aiohttp.ClientError(
      "Cannot connect to "
      "http://provider.example/xmltv.php?username=sub_user&password=s3cr3t_epg_pw"
    )

  monkeypatch.setattr(aiohttp.ClientSession, "get", _fail_get)

  from bellhop.pipeline.models import MappedChannel, MatchCandidate

  lineup, catalog = _sample_lineup_and_catalog()
  mappings = [
    MappedChannel(
      channel=ch,
      candidates=(
        [MatchCandidate(stream=catalog.streams[0], score=100.0)]
        if i == 0 and catalog.streams
        else []
      ),
      selected=(
        MatchCandidate(stream=catalog.streams[0], score=100.0)
        if i == 0 and catalog.streams
        else None
      ),
    )
    for i, ch in enumerate(lineup.channels)
  ]

  async with aiohttp.ClientSession() as client:
    ver = await verify_epg_endpoint(cfg, client=client)
    assert ver.verified is False
    assert ver.error is not None
    assert "s3cr3t_epg_pw" not in ver.error
    assert "***" in ver.error

    staged = await stage_xtream_playlist_and_guide(
      lineup,
      mappings,
      cfg,
      account=catalog.account,
      verify_epg=True,
      client=client,
    )
    staged.commit()
    res = staged.result
  bundle = json.loads(res.bundle_path.read_text(encoding="utf-8"))
  ver_err = bundle["epg_guide"]["verification"]["error"]
  assert "s3cr3t_epg_pw" not in ver_err


@pytest.mark.asyncio
async def test_export_missing_channels_classification_and_xtream_isolation(
  tmp_path: Path,
) -> None:
  active_ch = LineupChannel(
    chno=1101,
    name="ICI Tele",
    callsign="CBFT",
    tvg_id="ICITeleMontreal.ca",
    gracenote_station_id="10101",
    group="General",
    language="fr",
  )
  failed_ch = LineupChannel(
    chno=334,
    name="Adult Swim",
    callsign="ADSM",
    tvg_id="AdultSwim.ca",
    gracenote_station_id="70001",
    group="Entertainment",
    language="en",
  )
  dropped_ch = LineupChannel(
    chno=100,
    name="EPG Local Origination",
    callsign="EPGLO",
    tvg_id=None,
    gracenote_station_id="27733",
    group="General",
    language="en",
  )
  no_stream_ch = LineupChannel(
    chno=102,
    name="Noovo",
    callsign="CFJP",
    tvg_id="Noovo.ca",
    gracenote_station_id="15988",
    group="General",
    language="fr",
  )
  unmatched_ch = LineupChannel(
    chno=999,
    name="Barker 999",
    callsign="BRK999",
    tvg_id=None,
    gracenote_station_id="99999",
    group="General",
    language="en",
  )
  audio_ch = LineupChannel(
    chno=550,
    name="Stingray Jazz",
    callsign="SJAZZ",
    tvg_id=None,
    gracenote_station_id="88550",
    group="Music & Audio",
    macro_genre="Music & Audio",
    language="en",
  )
  manual_excl_ch = LineupChannel(
    chno=2,
    name="Aquarium",
    callsign="AQUA",
    tvg_id=None,
    gracenote_station_id="88002",
    group="General",
    language="en",
  )

  raw_lineup = CableLineup(
    lineup_id="CAN-TEST-X",
    provider="Test Cable",
    market="Montreal",
    postal_prefix="H3B",
    channels=[
      manual_excl_ch,
      dropped_ch,
      no_stream_ch,
      failed_ch,
      audio_ch,
      unmatched_ch,
      active_ch,
    ],
  )
  filtered_lineup, excluded_items = partition_lineup_filters(
    raw_lineup,
    excluded_channels={2},
    exclude_audio=True,
  )
  assert [c.chno for c, _ in excluded_items] == [2, 550]

  stream_ok = XtreamStream(
    stream_id=410101,
    name="CA FR: ICI",
    category_id="1",
    category_name="FR",
    stream_icon="",
    epg_channel_id="ICITeleMontreal.ca",
    num=1,
  )
  stream_bad = XtreamStream(
    stream_id=410334,
    name="CA EN: ADULT SWIM",
    category_id="2",
    category_name="EN",
    stream_icon="",
    epg_channel_id="AdultSwim.ca",
    num=2,
  )

  mappings = [
    MappedChannel(
      channel=active_ch,
      candidates=[MatchCandidate(stream=stream_ok, score=100.0)],
      selected=MatchCandidate(stream=stream_ok, score=100.0),
    ),
    MappedChannel(
      channel=failed_ch,
      candidates=[MatchCandidate(stream=stream_bad, score=100.0)],
      selected=None,
      probes_attempted=1,
    ),
    MappedChannel(channel=dropped_ch),
    MappedChannel(channel=no_stream_ch),
    MappedChannel(channel=unmatched_ch),
  ]

  cfg = AppConfig(
    project_root=tmp_path,
    accounts=(make_test_account(),),
    xtream=XtreamConfig(
      server_url="http://provider.example", stream_format="ts"
    ),
    lineup=LineupConfig(lineup_id="CAN-TEST-X"),
    epg=EpgConfig(verify=False),
    output=OutputConfig(xtream_dir=Path("output/xtream")),
  )

  bundle_obj = build_xtream_export_bundle(
    filtered_lineup,
    mappings,
    cfg,
    excluded_channels=excluded_items,
    dropped_station_ids=frozenset({"27733"}),
    failed_reasons={failed_ch.channel_id: "HTTP 503"},
  )
  assert [(m.chno, m.status) for m in bundle_obj.missing_channels] == [
    (2, "excluded"),
    (100, "dropped"),
    (102, "no_stream"),
    (334, "failed_validation"),
    (550, "excluded"),
    (999, "unmatched"),
  ]
  by_chno = {m.chno: m for m in bundle_obj.missing_channels}
  assert by_chno[334].reason == "Stream validation failed: HTTP 503"
  assert "Noovo.ca" in by_chno[102].reason
  assert "Excluded" in by_chno[2].reason
  assert "Audio channel excluded" in by_chno[550].reason

  staged = await stage_xtream_playlist_and_guide(
    filtered_lineup,
    mappings,
    cfg,
    verify_epg=False,
    excluded_channels=excluded_items,
    dropped_station_ids=frozenset({"27733"}),
    failed_reasons={failed_ch.channel_id: "HTTP 503"},
  )
  staged.commit()
  res = staged.result
  bundle_json = json.loads(res.bundle_path.read_text(encoding="utf-8"))
  live_streams_json = json.loads(
    res.live_streams_path.read_text(encoding="utf-8")
  )
  cats_json = json.loads(res.live_categories_path.read_text(encoding="utf-8"))
  assert [s["stream_id"] for s in live_streams_json] == [1101]
  assert [s["stream_id"] for s in bundle_json["live_streams"]] == [1101]
  assert sum(1 for c in cats_json if c["category_id"] != "1") == 1
  assert len(bundle_json["missing_channels"]) == 6

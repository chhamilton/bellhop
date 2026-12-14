"""Tests for static pinned `iptv-org` store, closures, and semantic grouping."""

from __future__ import annotations

import gzip
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web

from bellhop.common.text_utils import strip_accents
from bellhop.config import (
  AppConfig,
  LineupConfig,
  StateConfig,
  XtreamConfig,
)
from bellhop.pipeline.iptv_org import (
  IptvOrgError,
  IptvOrgStore,
  clear_iptv_org_cache,
)
from bellhop.pipeline.lineup_loader import CableLineup, RawSdLineup
from bellhop.pipeline.matching import (
  SdLineupImporter,
  ThreeBandMatcher,
  apply_lineup_filters,
  join_two_sided_candidates,
  project_raw_sd_lineup,
  run_side_a_cached,
  run_side_b_cached,
)
from bellhop.pipeline.matching.preprocessor import build_default_preprocessor
from bellhop.pipeline.models import (
  LineupChannel,
  MappedChannel,
  MatchCandidate,
  XtreamStream,
)
from bellhop.pipeline.providers import SchedulesDirectLineupProvider
from bellhop.pipeline.runner import PipelineRunner, PipelineRunOptions
from bellhop.pipeline.semantic_grouping import (
  assign_semantic_groups,
  dedup_cluster_key,
  resolve_emitted_groups_and_dedup,
  select_macro_genre,
)
from tests.conftest import (
  MINI_IPTV_ORG_CITIES,
  MINI_IPTV_ORG_COUNTRIES,
  MINI_IPTV_ORG_LANGUAGES,
  MINI_IPTV_ORG_REGIONS,
  MINI_IPTV_ORG_SUBDIVISIONS,
  make_test_account,
  make_test_matcher,
)
from tests.http_mock import MockHttpServer


def _assert_dial_sorted(channels: list[LineupChannel]) -> None:
  """Assert channels are globally `chno`-sorted."""
  chnos = [c.chno for c in channels]
  assert chnos == sorted(chnos)


def _write_gz_bundle(
  bundle_dir: Path,
  *,
  commit: str,
  channels: list[dict[str, Any]],
  feeds: list[dict[str, Any]],
) -> None:
  bundle_dir.mkdir(parents=True, exist_ok=True)
  extras: dict[str, list[dict[str, Any]]] = {
    "countries": [dict(c) for c in MINI_IPTV_ORG_COUNTRIES],
    "subdivisions": [dict(s) for s in MINI_IPTV_ORG_SUBDIVISIONS],
    "cities": [dict(c) for c in MINI_IPTV_ORG_CITIES],
    "regions": [dict(r) for r in MINI_IPTV_ORG_REGIONS],
    "languages": [dict(lang) for lang in MINI_IPTV_ORG_LANGUAGES],
    "categories": [
      {"id": "general", "name": "General"},
      {"id": "sports", "name": "Sports"},
      {"id": "news", "name": "News"},
      {"id": "movies", "name": "Movies"},
    ],
    "channels": channels,
    "feeds": feeds,
  }
  files: dict[str, str] = {}
  counts: dict[str, int] = {}
  hash_parts: list[str] = [commit]
  for name, rows in extras.items():
    gz = gzip.compress(json.dumps(rows).encode("utf-8"), mtime=0)
    (bundle_dir / f"{name}.json.gz").write_bytes(gz)
    sha = hashlib.sha256(gz).hexdigest()
    files[f"{name}.json.gz"] = sha
    hash_parts.append(sha)
    counts[name] = len(rows)
  digest = hashlib.sha256(":".join(hash_parts).encode()).hexdigest()
  manifest = {
    "schema_version": 1,
    "upstream_repository": "https://github.com/iptv-org/database",
    "upstream_commit": commit,
    "license": "Unlicense",
    "patch": "",
    "patch_sha256": hashlib.sha256(b"").hexdigest(),
    "content_digest": digest,
    "datasets": sorted(extras),
    "counts": counts,
    "files": files,
  }
  (bundle_dir / "manifest.json").write_text(
    json.dumps(manifest), encoding="utf-8"
  )


def _matcher_from_lists(
  *,
  channels_raw: list[dict[str, Any]],
  feeds_raw: list[dict[str, Any]] | None = None,
) -> ThreeBandMatcher:
  return make_test_matcher(
    channels_raw,
    feeds_raw or [],
    extra_cities=[
      {
        "code": "CAMTR",
        "name": "Montreal",
        "country": "CA",
        "subdivision": "CA-QC",
      }
    ],
  )


@pytest.mark.asyncio
async def test_iptv_org_static_store_revision_change_and_lineup_regroup(
  tmp_path: Path,
) -> None:
  clear_iptv_org_cache()
  channels_v1 = [
    {
      "id": "CBFT.ca",
      "name": "ICI Radio-Canada Télé",
      "alt_names": ["Radio-Canada", "CBFT Montreal, Quebec (Radio-Canada)"],
      "country": "CA",
      "categories": ["general"],
      "is_nsfw": False,
      "closed": None,
      "replaced_by": None,
    },
    {
      "id": "RDS.ca",
      "name": "RDS",
      "alt_names": ["Réseau des sports"],
      "country": "CA",
      "categories": [],
      "is_nsfw": False,
      "closed": None,
      "replaced_by": None,
    },
    {
      "id": "CNN.us",
      "name": "CNN",
      "alt_names": [],
      "country": "US",
      "categories": ["news"],
      "is_nsfw": False,
      "closed": None,
      "replaced_by": None,
    },
    {
      "id": "Crave1.ca",
      "name": "Crave 1",
      "alt_names": ["Crave1"],
      "country": "CA",
      "categories": [],
      "is_nsfw": False,
      "closed": None,
      "replaced_by": None,
    },
    {
      "id": "MysteryBox.ca",
      "name": "Mystery Box",
      "alt_names": [],
      "country": "CA",
      "categories": ["general"],
      "is_nsfw": False,
      "closed": None,
      "replaced_by": None,
    },
  ]

  channels_v2 = [
    *channels_v1[:3],
    {
      **channels_v1[3],
      "categories": ["movies"],
    },
    {
      **channels_v1[4],
      "categories": ["movies"],
      "alt_names": ["Mystery Cinema"],
    },
  ]

  feeds_v1 = [
    {
      "channel": "CBFT.ca",
      "id": "Montreal",
      "is_main": True,
      "languages": ["fra"],
    },
    {"channel": "RDS.ca", "id": "Main", "is_main": True, "languages": ["fra"]},
    {"channel": "CNN.us", "id": "Main", "is_main": True, "languages": ["eng"]},
    {
      "channel": "Crave1.ca",
      "id": "Main",
      "is_main": True,
      "languages": ["eng"],
    },
    {
      "channel": "MysteryBox.ca",
      "id": "Main",
      "is_main": True,
      "languages": ["eng"],
    },
  ]

  # 1. Missing store raises IptvOrgError with build instructions
  missing_store = IptvOrgStore(tmp_path / "missing_db")
  assert missing_store.is_available() is False
  with pytest.raises(IptvOrgError, match=r"build\.py"):
    missing_store.revision()

  # 2. Plain JSON fixture without manifest.json loads with deterministic rev
  plain_dir = tmp_path / "plain_db"
  plain_dir.mkdir()
  for name, rows in {
    "countries": MINI_IPTV_ORG_COUNTRIES,
    "regions": MINI_IPTV_ORG_REGIONS,
    "subdivisions": MINI_IPTV_ORG_SUBDIVISIONS,
    "cities": MINI_IPTV_ORG_CITIES,
    "languages": MINI_IPTV_ORG_LANGUAGES,
    "channels": channels_v1,
    "feeds": feeds_v1,
  }.items():
    (plain_dir / f"{name}.json").write_text(json.dumps(rows), encoding="utf-8")
  plain_store = IptvOrgStore(plain_dir)
  assert plain_store.is_available() is True
  m_plain = ThreeBandMatcher.from_store(plain_store)
  assert len(m_plain.channels) == 5
  assert ThreeBandMatcher.from_store(plain_store) is m_plain
  with pytest.raises(IptvOrgError, match=r"manifest\.json"):
    ThreeBandMatcher.from_store(plain_store, verify_manifest=True)

  # 3. Gzipped bundle + manifest.json loads with verify_manifest=True
  bundle_dir = tmp_path / "pinned_db"
  _write_gz_bundle(
    bundle_dir,
    commit="1111111111111111111111111111111111111111",
    channels=channels_v1,
    feeds=feeds_v1,
  )
  iptv_store = IptvOrgStore(bundle_dir)
  m1 = ThreeBandMatcher.from_store(iptv_store, verify_manifest=True)
  assert len(m1.channels) == 5
  assert m1.revision.startswith("111111111111:")

  # 4. Wire into PipelineRunner: initial snapshot + Side A projection saved,
  #    unchanged revision hits cache, updated pinned revision regroups!
  seed_json = tmp_path / "seed.json"
  seed_json.write_text(
    json.dumps(
      [
        {"stream_id": 101, "name": "CA FR: ICI RADIO-CANADA TELE"},
        {"stream_id": 301, "name": "CA EN: MYSTERY BOX"},
      ]
    ),
    encoding="utf-8",
  )

  def mock_handler(req: web.Request) -> web.Response:
    path = req.path
    if path == "/sd/token":
      return web.json_response({"code": 0, "token": "sd-tok"})
    if path == "/sd/lineups":
      return web.json_response(
        {
          "code": 0,
          "lineups": [
            {
              "lineup": "CAN-0000001-X",
              "name": "Sample Fiber TV - Montreal",
              "location": "Montreal",
            }
          ],
        }
      )
    if path == "/sd/lineups/CAN-0000001-X":
      return web.json_response(
        {
          "metadata": {
            "lineup": "CAN-0000001-X",
            "location": "Montreal",
            "transport": "Cable",
          },
          "map": [
            {"stationID": "101", "channel": "1101"},
            {"stationID": "108", "channel": "1108"},
            {"stationID": "300", "channel": "1300"},
            {"stationID": "301", "channel": "1301"},
            {"stationID": "500", "channel": "1500"},
          ],
          "stations": [
            {
              "stationID": "101",
              "name": "CBFT Montreal, Quebec (Radio-Canada)",
              "callsign": "CBFT",
              "broadcastLanguage": ["fr"],
            },
            {
              "stationID": "108",
              "name": "RDS HD",
              "callsign": "RDSHD",
              "broadcastLanguage": ["fr"],
            },
            {
              "stationID": "300",
              "name": "Crave1 HD",
              "callsign": "CRAVE1",
              "broadcastLanguage": ["en"],
            },
            {
              "stationID": "301",
              "name": "Mystery Box HD",
              "callsign": "MYSBOX",
              "broadcastLanguage": ["en"],
            },
            {
              "stationID": "500",
              "name": "CNN HD",
              "callsign": "CNNHD",
              "broadcastLanguage": ["en"],
            },
          ],
        }
      )
    return web.Response(status=404)

  async with (
    MockHttpServer(mock_handler) as mock,
    mock.new_session() as session,
  ):
    sd_provider = SchedulesDirectLineupProvider(
      username="u",
      password="p",
      base_url=f"{mock.base_url}/sd",
      token_cache_path=tmp_path / "sd_tok.json",
      client=session,
    )
    cfg = AppConfig(
      project_root=tmp_path,
      accounts=(make_test_account(pipeline=True),),
      xtream=XtreamConfig(cache_dir=Path("cache"), seed_json=seed_json),
      lineup=LineupConfig(
        lineup_id="CAN-0000001-X",
        postal_code="H3B",
        refresh_days=30.0,
      ),
      state=StateConfig(state_dir=Path("state")),
    )

    runner = PipelineRunner(
      cfg, sd_provider=sd_provider, iptv_org_store=iptv_store
    )
    opts = PipelineRunOptions(skip_phases=["validate", "export"])
    r1 = await runner.run(opts)
    assert r1.lineup_result is not None
    assert r1.lineup_result.from_cache is False
    assert r1.lineup is not None
    assert r1.lineup.metadata.get("iptv_org_revision") == m1.revision
    assert r1.mapping_doc is not None
    assert r1.mapping_doc.last_summary.fast_path == "full"

    # Cached run with unchanged static revision hits snapshot & side caches
    r2 = await runner.run(opts)
    assert r2.lineup_result is not None
    assert r2.lineup_result.from_cache is True
    assert r2.mapping_doc is not None
    assert r2.mapping_doc.last_summary.side_a_cache_hit is True
    assert r2.mapping_doc.last_summary.fast_path == "unchanged"

    # Upgrade pinned bundle to v2 (`MysteryBox.ca` becomes `movies`)
    _write_gz_bundle(
      bundle_dir,
      commit="2222222222222222222222222222222222222222",
      channels=channels_v2,
      feeds=feeds_v1,
    )
    clear_iptv_org_cache()
    r3 = await runner.run(opts)
    assert r3.lineup is not None
    assert r3.lineup.metadata.get("iptv_org_revision", "").startswith(
      "222222222222:"
    )
    assert r3.mapping_doc is not None
    assert r3.mapping_doc.last_summary.side_a_cache_hit is False
    ch_1301 = next(c for c in r3.lineup.channels if c.chno == 1301)
    assert "Movies" in ch_1301.group

  # 5. Tampered .json.gz is rejected when verify_manifest=True
  tampered = gzip.compress(b"[]", mtime=0)
  (bundle_dir / "channels.json.gz").write_bytes(tampered)
  clear_iptv_org_cache()
  with pytest.raises(IptvOrgError, match="SHA-256 mismatch"):
    iptv_store.revision(verify_manifest=True)


def test_closed_and_replaced_by_lifecycle_resolution() -> None:
  matcher = _matcher_from_lists(
    channels_raw=[
      {
        "id": "Telemagino.ca",
        "name": "Télémagino",
        "alt_names": ["Telemagino"],
        "country": "CA",
        "categories": ["kids"],
        "closed": "2023-05-31",
        "replaced_by": None,
      },
      {
        "id": "Yoopa.ca",
        "name": "Yoopa",
        "alt_names": [],
        "country": "CA",
        "categories": ["kids"],
        "closed": "2024-01-11",
        "replaced_by": None,
      },
      {
        "id": "DiscoveryChannel.ca",
        "name": "Discovery Channel",
        "alt_names": ["Discovery Canada"],
        "country": "CA",
        "categories": ["science"],
        "closed": "2025-01-01",
        "replaced_by": "USANetwork.ca@East",
      },
      {
        "id": "USANetwork.ca",
        "name": "USA Network",
        "alt_names": ["USA Network Canada"],
        "country": "CA",
        "categories": ["series"],
        "closed": None,
        "replaced_by": None,
      },
      {
        "id": "DisneyChannel.ca",
        "name": "Disney Channel",
        "alt_names": ["Disney"],
        "country": "CA",
        "categories": ["kids"],
        "closed": None,
        "replaced_by": None,
      },
    ],
    feeds_raw=[
      {
        "channel": "USANetwork.ca",
        "id": "East",
        "is_main": True,
        "languages": ["eng"],
      },
      {
        "channel": "DisneyChannel.ca",
        "id": "Main",
        "is_main": True,
        "languages": ["eng"],
      },
    ],
  )

  # Replaced channel resolves to canonical active replacement; closed stays dead
  prep = build_default_preprocessor(matcher.taxonomy)
  assert matcher.resolve_canonical("DiscoveryChannel.ca") == "USANetwork.ca"
  assert matcher.match(prep.parse("", "Yoopa")).status == "unmatched"
  assert matcher.match(prep.parse("", "Disney Channel")).channel_id == (
    "DisneyChannel.ca"
  )

  channels = [
    LineupChannel(
      chno=1140,
      name="Disney Channel",
      group="Old",
      language="en",
      tvg_id="DisneyChannel.ca",
    ),
    LineupChannel(
      chno=1520,
      name="Discovery Channel",
      group="Old",
      language="en",
      tvg_id="DiscoveryChannel.ca",
    ),
  ]
  assign_semantic_groups(channels, matcher=matcher, country="CAN")
  assert channels[0].group == "Kids & Family"
  assert channels[1].tvg_id == "USANetwork.ca"


def test_pure_semantic_grouping_across_bilingual_intl_and_french_majority(
  tmp_path: Path,
) -> None:
  dataset = [
    ("RDS.ca", "RDS", "CA", "sports", "fra"),
    ("RDS2.ca", "RDS 2", "CA", "sports", "fra"),
    ("RDSInfo.ca", "RDS Info", "CA", "sports", "fra"),
    ("TVASports.ca", "TVA Sports", "CA", "sports", "fra"),
    ("Teletoon.ca", "Télétoon", "CA", "kids", "fra"),
    ("Tiji.fr", "Tiji", "FR", "kids", "fra"),
    ("Gulli.fr", "Gulli", "FR", "animation", "fra"),
    ("SuperEcran1.ca", "Super Écran 1", "CA", "movies", "fra"),
    ("SuperEcran2.ca", "Super Écran 2", "CA", "movies", "fra"),
    ("SuperEcran3.ca", "Super Écran 3", "CA", "movies", "fra"),
    ("Cinepop.ca", "Cinépop", "CA", "movies", "fra"),
    ("DW.de", "Deutsche Welle", "DE", "news", "deu"),
    ("AlJazeera.qa", "Al Jazeera Arabic", "QA", "news", "ara"),
    ("NHKWorld.jp", "NHK World Japan", "JP", "news", "jpn"),
    ("RTPA.es", "Canal 24 Horas", "ES", "news", "spa"),
    ("RaiNews24.it", "Rai News 24", "IT", "news", "ita"),
    ("Crave1.ca", "Crave 1", "CA", "movies", "eng"),
    ("HBO1.ca", "HBO 1", "CA", "movies", "eng"),
    ("Starz1.ca", "Starz 1", "CA", "movies", "eng"),
    ("TCM.us", "Turner Classic Movies", "US", "classic", "eng"),
    ("TSN1.ca", "TSN 1", "CA", "sports", "eng"),
    ("TSN2.ca", "TSN 2", "CA", "sports", "eng"),
    ("SN1.ca", "Sportsnet One", "CA", "sports", "eng"),
    ("ESPN.us", "ESPN", "US", "sports", "eng"),
    ("History.ca", "History", "CA", "documentary", "eng"),
    ("NatGeo.us", "National Geographic", "US", "science", "eng"),
    ("Smithsonian.ca", "Smithsonian Channel", "CA", "education", "eng"),
    ("BBCEarth.ca", "BBC Earth", "CA", "documentary", "eng"),
    ("YTV.ca", "YTV", "CA", "kids", "eng"),
    ("Treehouse.ca", "Treehouse", "CA", "kids", "eng"),
    ("CartoonNetwork.ca", "Cartoon Network", "CA", "animation", "eng"),
    ("DisneyChannel.ca", "Disney Channel", "CA", "kids", "eng"),
  ]
  matcher = _matcher_from_lists(
    channels_raw=[
      {"id": cid, "name": name, "country": country, "categories": [cat]}
      for cid, name, country, cat, _lang in dataset
    ],
    feeds_raw=[
      {"channel": cid, "id": "M", "is_main": True, "languages": [lang]}
      for cid, _name, _country, _cat, lang in dataset
    ],
  )

  raw_specs: list[tuple[int, str, str]] = [
    (701, "Deutsche Welle", "de"),
    (702, "Al Jazeera Arabic", "ar"),
    (703, "NHK World Japan", "ja"),
    (704, "Canal 24 Horas", "es"),
    (705, "Rai News 24", "it"),
    (901, "Stingray Rock", "en"),
    (902, "Stingray Jazz", "en"),
    (903, "Stingray Classical", "en"),
    (904, "Stingray Pop", "en"),
    (1108, "RDS HD", "fr"),
    (1109, "RDS 2 HD", "fr"),
    (1110, "RDS Info HD", "fr"),
    (1111, "TVA Sports HD", "fr"),
    (1150, "Télétoon", "fr"),
    (1151, "Tiji", "fr"),
    (1152, "Gulli", "fr"),
    (1161, "Super Écran 1", "fr"),
    (1162, "Super Écran 2", "fr"),
    (1163, "Super Écran 3", "fr"),
    (1164, "Cinépop", "fr"),
    (1300, "Crave 1", "en"),
    (1301, "HBO 1", "en"),
    (1302, "Starz 1", "en"),
    (1303, "Turner Classic Movies", "en"),
    (1400, "TSN 1", "en"),
    (1401, "TSN 2", "en"),
    (1402, "Mystery Arena Feed", "en"),
    (1403, "Sportsnet One", "en"),
    (1404, "ESPN", "en"),
    (1520, "History", "en"),
    (1521, "National Geographic", "en"),
    (1522, "Smithsonian Channel", "en"),
    (1523, "BBC Earth", "en"),
    (1550, "YTV", "en"),
    (1551, "Treehouse", "en"),
    (1552, "Cartoon Network", "en"),
    (1553, "Disney Channel", "en"),
    (1640, "Stingray Loud", "en"),
    (1641, "Stingray Retro", "en"),
    (1642, "Stingray Vibe", "en"),
    (1643, "Stingray Country", "en"),
  ]
  raw_lu = RawSdLineup.from_payload(
    "CAN-0000001-X",
    {
      "metadata": {
        "lineup": "CAN-0000001-X",
        "name": "Sample Fiber TV",
        "location": "Montreal, QC",
      },
      "stations": [
        {
          "stationID": str(chno),
          "name": name,
          "broadcastLanguage": [lang],
          "isRadioStation": (901 <= chno <= 904 or 1640 <= chno <= 1643),
        }
        for chno, name, lang in raw_specs
      ],
      "map": [
        {"stationID": str(chno), "channel": str(chno)}
        for chno, _, _ in raw_specs
      ],
    },
  )
  sa, _ = run_side_a_cached(
    [raw_lu], matcher=matcher, cache_path=tmp_path / "sa_mdl.json"
  )
  projected = project_raw_sd_lineup(raw_lu, side_a=sa, matcher=matcher)
  _assert_dial_sorted(projected.channels)
  by_chno = {c.chno: c for c in projected.channels}

  assert by_chno[701].group == "International & Multicultural"
  assert by_chno[1108].group == "French - Sports"
  assert by_chno[1150].group == "French - Other"
  assert by_chno[1161].group == "French - Movies"
  assert by_chno[1300].group == "Movies"
  assert by_chno[1400].group == "Sports"
  assert by_chno[1520].group == "Science & Docs"
  assert by_chno[1550].group == "Kids & Family"
  assert by_chno[901].group == "Music & Audio"
  assert by_chno[1640].group == "Music & Audio"

  # French-majority lineup -> French becomes default & English gets "English —"
  fr_specs = [
    (101, "RDS HD", "fr"),
    (102, "RDS 2 HD", "fr"),
    (103, "RDS Info HD", "fr"),
    (104, "TVA Sports HD", "fr"),
    (201, "Super Écran 1", "fr"),
    (202, "Super Écran 2", "fr"),
    (203, "Super Écran 3", "fr"),
    (204, "Cinépop", "fr"),
    (601, "TSN 1", "en"),
    (602, "TSN 2", "en"),
    (603, "Sportsnet One", "en"),
  ]
  fr_raw = RawSdLineup.from_payload(
    "CAN-0000002-X",
    {
      "metadata": {
        "lineup": "CAN-0000002-X",
        "name": "Sample Cable",
        "location": "Quebec City, QC",
      },
      "stations": [
        {"stationID": str(chno), "name": name, "broadcastLanguage": [lang]}
        for chno, name, lang in fr_specs
      ],
      "map": [
        {"stationID": str(chno), "channel": str(chno)}
        for chno, _, _ in fr_specs
      ],
    },
  )
  sa_fr, _ = run_side_a_cached(
    [fr_raw], matcher=matcher, cache_path=tmp_path / "sa_mdl_fr.json"
  )
  fr_proj = project_raw_sd_lineup(fr_raw, side_a=sa_fr, matcher=matcher)
  _assert_dial_sorted(fr_proj.channels)
  fr_by_no = {c.chno: c for c in fr_proj.channels}
  assert fr_by_no[101].group == "Sports"
  assert fr_by_no[201].group == "Movies"
  assert fr_by_no[601].group == "English"


def test_latin_accent_ligature_folding_and_iptv_org_stem_matching(
  tmp_path: Path,
) -> None:
  assert strip_accents("Télé-Québec Français") == "Tele-Quebec Francais"
  assert strip_accents("Cœur & Sœur Æon") == "Coeur & Soeur Aeon"
  assert strip_accents("Straße Øresund Łódź") == "Strasse Oresund Lodz"

  matcher = _matcher_from_lists(
    channels_raw=[
      {
        "id": "CBFT.ca",
        "name": "ICI Radio-Canada Télé",
        "alt_names": ["ICI Télé", "Radio-Canada"],
        "country": "CA",
        "categories": ["general"],
      },
      {
        "id": "NationalGeographic.ca",
        "name": "National Geographic",
        "alt_names": ["Nat Geo"],
        "country": "CA",
        "categories": ["science", "documentary"],
      },
      {
        "id": "Teletoon.ca",
        "name": "Télétoon",
        "alt_names": [],
        "country": "CA",
        "categories": ["animation", "kids"],
      },
      {
        "id": "RDS.ca",
        "name": "RDS",
        "alt_names": ["Réseau des sports"],
        "country": "CA",
        "categories": ["sports"],
      },
      {
        "id": "RDS2.ca",
        "name": "RDS 2",
        "alt_names": [],
        "country": "CA",
        "categories": ["sports"],
      },
      {
        "id": "RDSInfo.ca",
        "name": "RDS Info",
        "alt_names": [],
        "country": "CA",
        "categories": ["sports"],
      },
    ],
    feeds_raw=[
      {
        "channel": "CBFT.ca",
        "id": "Main",
        "is_main": True,
        "languages": ["fra"],
      },
      {
        "channel": "NationalGeographic.ca",
        "id": "Main",
        "is_main": True,
        "languages": ["eng"],
      },
      {
        "channel": "Teletoon.ca",
        "id": "Main",
        "is_main": True,
        "languages": ["fra"],
      },
      {
        "channel": "RDS.ca",
        "id": "Main",
        "is_main": True,
        "languages": ["fra"],
      },
      {
        "channel": "RDS2.ca",
        "id": "Main",
        "is_main": True,
        "languages": ["fra"],
      },
      {
        "channel": "RDSInfo.ca",
        "id": "Main",
        "is_main": True,
        "languages": ["fra"],
      },
    ],
  )
  raw_lu = RawSdLineup.from_payload(
    "CAN-0000001-X",
    {
      "metadata": {"lineup": "CAN-0000001-X", "name": "Test"},
      "stations": [
        {
          "stationID": "1101",
          "name": "ICI Radio-Canada Télé",
          "callsign": "CBFT",
          "broadcastLanguage": ["fr"],
        },
        {
          "stationID": "153",
          "name": "Télétoon HD",
          "broadcastLanguage": ["fr"],
        },
        {
          "stationID": "1524",
          "name": "National Geographic Channel HD",
          "broadcastLanguage": ["en"],
        },
        {
          "stationID": "1108",
          "name": "RDS HD",
          "callsign": "RDS",
          "broadcastLanguage": ["fr"],
        },
      ],
      "map": [
        {"stationID": "153", "channel": "153"},
        {"stationID": "1101", "channel": "1101"},
        {"stationID": "1108", "channel": "1108"},
        {"stationID": "1524", "channel": "1524"},
      ],
    },
  )
  sa, _ = run_side_a_cached(
    [raw_lu], matcher=matcher, cache_path=tmp_path / "sa_stem.json"
  )
  lu = project_raw_sd_lineup(raw_lu, side_a=sa, matcher=matcher)

  catalog_streams = [
    XtreamStream(stream_id=101, name="CA FR: ICI RADIO-CANADA TELE FHD"),
    XtreamStream(stream_id=153, name="CA FR: TELETOON HD"),
    XtreamStream(stream_id=524, name="US: NATIONAL GEOGRAPHIC FHD"),
    XtreamStream(stream_id=525, name="CA: NAT GEO HD"),
    XtreamStream(stream_id=801, name="CA FR: RDS 2 FHD"),
    XtreamStream(stream_id=802, name="CA FR: RDS INFO FHD"),
  ]
  sb, _ = run_side_b_cached(
    catalog_streams, matcher=matcher, cache_path=tmp_path / "sb_stem.json"
  )
  by_no = {c.chno: c for c in lu.channels}
  joined = join_two_sided_candidates(
    lu.channels,
    catalog_streams,
    side_a=sa,
    side_b=sb,
    matcher=matcher,
    invalid_by_cid={},
    globally_invalid_ids=set(),
    prior_validation={},
  )
  assert [c.stream.stream_id for c in joined[by_no[1101].channel_id]] == [101]
  assert [c.stream.stream_id for c in joined[by_no[153].channel_id]] == [153]
  assert {c.stream.stream_id for c in joined[by_no[1524].channel_id]} == {
    524,
    525,
  }
  assert joined[by_no[1108].channel_id] == []

  # Corporate parent `network` field must NOT collide with station names
  hbo_matcher = _matcher_from_lists(
    channels_raw=[
      {
        "id": "Cinemax.us",
        "name": "Cinemax",
        "network": "HBO",
        "country": "US",
        "categories": ["movies"],
      },
      {
        "id": "HBO.us",
        "name": "HBO",
        "alt_names": ["Home Box Office"],
        "country": "US",
        "categories": ["movies"],
      },
      {
        "id": "StoriesbyAMC.us",
        "name": "Stories by AMC",
        "network": "AMC",
        "country": "US",
        "categories": ["entertainment"],
      },
      {
        "id": "AMC.us",
        "name": "AMC",
        "country": "US",
        "categories": ["movies"],
      },
    ],
    feeds_raw=[
      {
        "channel": cid,
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "broadcast_area": ["c/US"],
        "languages": ["eng"],
      }
      for cid in ("Cinemax.us", "HBO.us", "StoriesbyAMC.us", "AMC.us")
    ],
  )
  hbo_prep = build_default_preprocessor(hbo_matcher.taxonomy)
  assert hbo_matcher.match(hbo_prep.parse("", "HBO")).channel_id == "HBO.us"
  assert hbo_matcher.match(hbo_prep.parse("", "AMC")).channel_id == "AMC.us"


def test_iptv_org_lang_preservation_and_foreign_short_name_guard(
  tmp_path: Path,
) -> None:
  """Protect CA langs and reject foreign non-neighbor short names."""
  matcher = _matcher_from_lists(
    channels_raw=[
      {
        "id": "AlJazeeraEnglish.qa",
        "name": "Al Jazeera English",
        "alt_names": ["Al Jazeera", "AJE"],
        "country": "QA",
        "categories": ["news"],
      },
      {
        "id": "TSN.ua",
        "name": "TSN",
        "country": "UA",
        "categories": ["news"],
      },
      {
        "id": "TeleMag.ru",
        "name": "TeleMag",
        "country": "RU",
        "categories": ["general"],
      },
    ],
    feeds_raw=[
      {
        "channel": "AlJazeeraEnglish.qa",
        "id": "NorthAmerica",
        "name": "North America",
        "is_main": True,
        "broadcast_area": ["r/NORAM"],
        "languages": ["eng"],
      },
      {
        "channel": "AlJazeeraEnglish.qa",
        "id": "ArabicAlt",
        "is_main": False,
        "languages": ["ara"],
      },
    ],
  )
  imp = SdLineupImporter("CAN-0000001-X", matcher.taxonomy)
  assert (
    matcher.match(
      imp.parse({"stationID": "1", "name": "TSN", "callsign": "TSN"})
    ).status
    == "unmatched"
  )
  assert (
    matcher.match(
      imp.parse({"stationID": "2", "name": "Tele-Mag", "callsign": "TELEMAG"})
    ).status
    == "unmatched"
  )

  raw_lu = RawSdLineup.from_payload(
    "CAN-0000001-X",
    {
      "metadata": {"lineup": "CAN-0000001-X", "name": "Test"},
      "stations": [
        {
          "stationID": "501",
          "name": "Al Jazeera English",
          "callsign": "AJE",
          "broadcastLanguage": ["en"],
        }
      ],
      "map": [{"stationID": "501", "channel": "501"}],
    },
  )
  sa, _ = run_side_a_cached(
    [raw_lu], matcher=matcher, cache_path=tmp_path / "sa_lang.json"
  )
  proj = project_raw_sd_lineup(raw_lu, side_a=sa, matcher=matcher)
  assert proj.channels[0].language == "en"
  assert proj.channels[0].tvg_id == "AlJazeeraEnglish.qa"


def test_iptv_org_locode_chains_canonical_us_and_overflow_subgenres() -> None:
  """Cover 2-hop/cycle rebrands and Sports overflow MDL subgenre."""
  matcher = _matcher_from_lists(
    channels_raw=[
      {
        "id": "ABC.us",
        "name": "ABC",
        "country": "US",
        "categories": ["general"],
      },
      {
        "id": "OldHop1.ca",
        "name": "Hop One",
        "country": "CA",
        "closed": "2022-01-01",
        "replaced_by": "OldHop2.ca",
      },
      {
        "id": "OldHop2.ca",
        "name": "Hop Two",
        "country": "CA",
        "closed": "2023-01-01",
        "replaced_by": "ABC.us",
      },
      {
        "id": "CycleA.ca",
        "name": "Cycle A",
        "country": "CA",
        "closed": "2023-01-01",
        "replaced_by": "CycleB.ca",
      },
      {
        "id": "CycleB.ca",
        "name": "Cycle B",
        "country": "CA",
        "closed": "2023-01-01",
        "replaced_by": "CycleA.ca",
      },
    ],
  )
  assert matcher.resolve_canonical("OldHop1.ca") == "ABC.us"
  # Cycle terminates without hanging and stays permanently closed
  assert matcher.resolve_canonical("CycleA.ca") in {"CycleA.ca", "CycleB.ca"}

  channels = [
    LineupChannel(chno=1, name="On Demand Television", group=""),
    LineupChannel(chno=2, name="International Programming", group=""),
    LineupChannel(chno=3, name="Radio", group=""),
    *[
      LineupChannel(chno=200 + i, name=f"TSN {i}", group="")
      for i in range(1, 13)
    ],
    *[
      LineupChannel(chno=400 + i, name=f"NHL Centre Ice {i}", group="")
      for i in range(1, 7)
    ],
  ]
  assign_semantic_groups(channels, matcher=matcher, country="CAN")
  by_no = {c.chno: c for c in channels}
  assert by_no[401].group == "Sports"


def test_iptv_org_multiplex_callsign_disambiguation_and_mynet() -> None:
  """Disambiguate shared OTA callsigns & block MyNet false binds."""
  matcher = _matcher_from_lists(
    channels_raw=[
      {
        "id": "NBC.us",
        "name": "NBC",
        "country": "US",
        "categories": ["general"],
      },
      {
        "id": "MeTV.us",
        "name": "MeTV",
        "country": "US",
        "categories": ["classic"],
      },
      {
        "id": "MNT.us",
        "name": "MyNetworkTV",
        "alt_names": ["MyNet"],
        "country": "US",
        "categories": ["general"],
      },
      {
        "id": "Oxygen.us",
        "name": "Oxygen True Crime",
        "country": "US",
        "categories": ["entertainment"],
      },
    ],
    feeds_raw=[
      {
        "channel": "NBC.us",
        "id": "WPTZDT1",
        "name": "WPTZ",
        "is_main": False,
        "broadcast_area": ["c/US"],
        "languages": ["eng"],
      },
      {
        "channel": "MeTV.us",
        "id": "WPTZDT3",
        "name": "WPTZ",
        "is_main": False,
        "broadcast_area": ["c/US"],
        "languages": ["eng"],
      },
      {
        "channel": "MNT.us",
        "id": "WYCIDT1",
        "name": "WYCI",
        "is_main": False,
        "broadcast_area": ["c/US"],
        "languages": ["eng"],
      },
      {
        "channel": "Oxygen.us",
        "id": "WYCIDT2",
        "name": "WYCI",
        "is_main": False,
        "broadcast_area": ["c/US"],
        "languages": ["eng"],
      },
    ],
  )
  imp = SdLineupImporter("USA-NY10001-X", matcher.taxonomy)
  nbc_res = matcher.match(
    imp.parse(
      {
        "stationID": "10",
        "name": "NBC (WPTZ)",
        "callsign": "WPTZ",
        "affiliate": "NBC",
      }
    )
  )
  assert nbc_res.status == "matched" and nbc_res.channel_id == "NBC.us"

  mynet_res = matcher.match(
    imp.parse(
      {
        "stationID": "11",
        "name": "MyNet (WYCI)",
        "callsign": "WYCI",
        "affiliate": "MyNetworkTV",
      }
    )
  )
  assert mynet_res.status == "matched" and mynet_res.channel_id == "MNT.us"

  # Without MNT.us, distinct brand "MyNet (WYCI)" must NOT bind to Oxygen.us.
  matcher_no_mnt = _matcher_from_lists(
    channels_raw=[
      {
        "id": "Oxygen.us",
        "name": "Oxygen True Crime",
        "country": "US",
        "categories": ["entertainment"],
      },
    ],
    feeds_raw=[
      {
        "channel": "Oxygen.us",
        "id": "WYCIDT2",
        "name": "WYCI",
        "is_main": False,
        "broadcast_area": ["c/US"],
        "languages": ["eng"],
      },
    ],
  )
  no_mnt_res = matcher_no_mnt.match(
    imp.parse(
      {
        "stationID": "11",
        "name": "MyNet (WYCI)",
        "callsign": "WYCI",
        "affiliate": "MyNetworkTV",
      }
    )
  )
  assert no_mnt_res.status != "matched"


def test_semantic_grouping_precedence_thresholds_canonical_dedup_and_audio_filter() -> (
  None
):
  """Verify genre precedence, lang splits, 4K isolation, & canonical dedup."""
  # 1. Fixed genre precedence breaks multi-category ties deterministically.
  assert select_macro_genre(["series", "movies"]) == "Movies"
  assert select_macro_genre(["entertainment", "sports"]) == "Sports"
  assert select_macro_genre(["general", "news"]) == "News & Info"
  assert select_macro_genre(["shop"]) == "Shopping"
  assert select_macro_genre(["religious"]) == "Religious"
  assert select_macro_genre(["comedy", "lifestyle"]) == (
    "Entertainment & Lifestyle"
  )

  # 2. Dedicated Shopping/Religious singletons, secondary >=4 without sub-split
  #    -> flat "<Lang>", and single-language minority pool -> "<Lang>".
  chs_single_minor = [
    LineupChannel(
      chno=10,
      name="CBC",
      group="",
      language="en",
      tvg_id="CBC.ca",
      macro_genre="Broadcast & Networks",
      lang_iso3="eng",
    ),
    LineupChannel(
      chno=11,
      name="CTV",
      group="",
      language="en",
      tvg_id="CTV.ca",
      macro_genre="Broadcast & Networks",
      lang_iso3="eng",
    ),
    LineupChannel(
      chno=12,
      name="Global",
      group="",
      language="en",
      tvg_id="Global.ca",
      macro_genre="Broadcast & Networks",
      lang_iso3="eng",
    ),
    LineupChannel(
      chno=13,
      name="Citytv",
      group="",
      language="en",
      tvg_id="City.ca",
      macro_genre="Broadcast & Networks",
      lang_iso3="eng",
    ),
    LineupChannel(
      chno=14,
      name="CP24",
      group="",
      language="en",
      tvg_id="CP24.ca",
      macro_genre="News & Info",
      lang_iso3="eng",
    ),
    LineupChannel(
      chno=15,
      name="EWTN",
      group="",
      language="en",
      tvg_id="EWTN.us",
      macro_genre="Religious",
      lang_iso3="eng",
    ),
    LineupChannel(
      chno=215,
      name="TSC",
      group="",
      language="en",
      tvg_id="TSC.ca",
      macro_genre="Shopping",
      lang_iso3="eng",
    ),
    # 4 French channels across distinct themes (each < 4) -> flat "French"
    LineupChannel(
      chno=101,
      name="SRC",
      group="",
      language="fr",
      tvg_id="CBFT.ca",
      macro_genre="Broadcast & Networks",
      lang_iso3="fra",
    ),
    LineupChannel(
      chno=108,
      name="RDS",
      group="",
      language="fr",
      tvg_id="RDS.ca",
      macro_genre="Sports",
      lang_iso3="fra",
    ),
    LineupChannel(
      chno=150,
      name="Télétoon",
      group="",
      language="fr",
      tvg_id="Teletoon.ca",
      macro_genre="Kids & Family",
      lang_iso3="fra",
    ),
    LineupChannel(
      chno=160,
      name="Super Écran",
      group="",
      language="fr",
      tvg_id="SuperEcran.ca",
      macro_genre="Movies",
      lang_iso3="fra",
    ),
    # 3 Spanish channels (only minority language < 4) -> named "Spanish"
    LineupChannel(
      chno=701,
      name="Univision",
      group="",
      language="es",
      tvg_id="Uni.us",
      macro_genre="Broadcast & Networks",
      lang_iso3="spa",
    ),
    LineupChannel(
      chno=702,
      name="Telemundo",
      group="",
      language="es",
      tvg_id="Tele.us",
      macro_genre="Entertainment & Lifestyle",
      lang_iso3="spa",
    ),
    LineupChannel(
      chno=703,
      name="TVE",
      group="",
      language="es",
      tvg_id="TVE.es",
      macro_genre="News & Info",
      lang_iso3="spa",
    ),
    # Audio channel tagged only via macro_genre (even outside Music Dial)
    LineupChannel(
      chno=950,
      name="Stingray Jazz",
      group="",
      language="en",
      tvg_id="Jazz.ca",
      macro_genre="Music & Audio",
      lang_iso3="eng",
    ),
  ]
  order = assign_semantic_groups(chs_single_minor, country="CAN")
  by_no = {c.chno: c for c in chs_single_minor}
  assert by_no[15].group == "Religious"
  assert by_no[215].group == "Shopping"
  assert by_no[101].group == "French"
  assert by_no[108].group == "French"
  assert by_no[701].group == "Spanish"
  assert by_no[703].group == "Spanish"
  # Editorial ordering places English genres first, then French, then Spanish.
  assert order == [
    "Broadcast & Networks",
    "News & Info",
    "Music & Audio",
    "Shopping",
    "Religious",
    "French",
    "Spanish",
  ]

  filtered = apply_lineup_filters(
    CableLineup(
      lineup_id="CAN-1",
      provider="Cable",
      market="MTL",
      postal_prefix="H3B",
      channels=chs_single_minor,
    ),
    exclude_audio=True,
  )
  assert 950 not in {c.chno for c in filtered.channels}

  # 3. Canonical winner selection & 4K event isolation:
  #    - TSC slots 215 (SD), 598 (SD alt), 614 (SD +1000 pair), 1614 (HD):
  #      1614 wins canonical slot!
  #    - RDS slots 108 (SD), 1108 (HD +1000 pair), 1186 (HD non-pair):
  #      1108 wins canonical slot (matches 108 + 1000)!
  #    - Sportsnet 4K stays distinct from Sportsnet HD (`is_4k=True`).
  def _ok_cand(sid: int, tier: str = "hd") -> MatchCandidate:
    return MatchCandidate(
      stream=XtreamStream(stream_id=sid, name=f"Stream {sid}"),
      score=100.0,
      quality_tier=tier,
    )

  dedup_channels = [
    LineupChannel(
      chno=108,
      name="RDS SD",
      group="French - Sports",
      language="fr",
      tvg_id="RDS.ca",
      iptv_feed_id="SD",
      macro_genre="Sports",
      lang_iso3="fra",
      is_hd=False,
      gracenote_station_id="gn-rds-sd",
    ),
    LineupChannel(
      chno=215,
      name="TSC",
      group="Shopping",
      language="en",
      tvg_id="TSC.ca",
      iptv_feed_id="Main",
      macro_genre="Shopping",
      lang_iso3="eng",
      is_hd=False,
      gracenote_station_id="gn-tsc-sd",
    ),
    LineupChannel(
      chno=598,
      name="TSC Mirror",
      group="Shopping",
      language="en",
      tvg_id="TSC.ca",
      iptv_feed_id="Main",
      macro_genre="Shopping",
      lang_iso3="eng",
      is_hd=False,
      gracenote_station_id="gn-tsc-sd",
    ),
    LineupChannel(
      chno=614,
      name="TSC",
      group="Shopping",
      language="en",
      tvg_id="TSC.ca",
      iptv_feed_id="Main",
      macro_genre="Shopping",
      lang_iso3="eng",
      is_hd=False,
      gracenote_station_id="gn-tsc-sd",
    ),
    LineupChannel(
      chno=1108,
      name="RDS HD",
      group="French - Sports",
      language="fr",
      tvg_id="RDS.ca",
      iptv_feed_id="HD",
      macro_genre="Sports",
      lang_iso3="fra",
      is_hd=True,
      gracenote_station_id="gn-rds-hd",
    ),
    LineupChannel(
      chno=1186,
      name="RDS HD Mirror",
      group="French - Sports",
      language="fr",
      tvg_id="RDS.ca",
      iptv_feed_id="HD",
      macro_genre="Sports",
      lang_iso3="fra",
      is_hd=True,
      gracenote_station_id="gn-rds-hd",
    ),
    LineupChannel(
      chno=1395,
      name="Sportsnet 4K",
      group="Sports",
      language="en",
      tvg_id="Sportsnet.ca",
      iptv_feed_id="Main",
      macro_genre="Sports",
      lang_iso3="eng",
      is_hd=True,
      is_4k=True,
      gracenote_station_id="gn-sn-4k",
    ),
    LineupChannel(
      chno=1405,
      name="Sportsnet HD",
      group="Sports",
      language="en",
      tvg_id="Sportsnet.ca",
      iptv_feed_id="Main",
      macro_genre="Sports",
      lang_iso3="eng",
      is_hd=True,
      is_4k=False,
      gracenote_station_id="gn-sn-hd",
    ),
    LineupChannel(
      chno=1614,
      name="TSC HD",
      group="Shopping",
      language="en",
      tvg_id="TSC.ca",
      iptv_feed_id="Main",
      macro_genre="Shopping",
      lang_iso3="eng",
      is_hd=True,
      gracenote_station_id="gn-tsc-hd",
    ),
  ]
  assert dedup_cluster_key(dedup_channels[6]) != dedup_cluster_key(
    dedup_channels[7]
  )
  assert dedup_cluster_key(dedup_channels[0]) == dedup_cluster_key(
    dedup_channels[4]
  )

  mappings = [
    MappedChannel(
      channel=c,
      candidates=[_ok_cand(c.chno)],
      selected=_ok_cand(c.chno, "4k" if c.is_4k else "hd"),
    )
    for c in dedup_channels
  ]
  plan = resolve_emitted_groups_and_dedup(mappings)
  assert plan.canonical_by_chno[108].channel.chno == 1108
  assert plan.canonical_by_chno[1186].channel.chno == 1108
  assert plan.is_duplicate_by_chno[1108] is False
  assert plan.is_duplicate_by_chno[108] is True
  assert plan.is_duplicate_by_chno[1186] is True

  assert plan.canonical_by_chno[215].channel.chno == 1614
  assert plan.canonical_by_chno[598].channel.chno == 1614
  assert plan.canonical_by_chno[614].channel.chno == 1614
  assert plan.is_duplicate_by_chno[1614] is False

  assert plan.is_duplicate_by_chno[1395] is False
  assert plan.is_duplicate_by_chno[1405] is False
  assert plan.semantic_categories == ["Sports", "Shopping", "French"]

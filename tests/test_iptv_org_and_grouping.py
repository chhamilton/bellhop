"""Tests for static pinned `iptv-org` store, closures, and 2D dial grouping."""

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
from bellhop.pipeline.dial_grouping import assign_dial_contiguous_groups
from bellhop.pipeline.iptv_org import (
  IptvOrgError,
  IptvOrgStore,
  clear_iptv_org_cache,
)
from bellhop.pipeline.lineup_loader import RawSdLineup
from bellhop.pipeline.matching import (
  SdLineupImporter,
  ThreeBandMatcher,
  join_two_sided_candidates,
  project_raw_sd_lineup,
  run_side_a_cached,
  run_side_b_cached,
)
from bellhop.pipeline.matching.preprocessor import build_default_preprocessor
from bellhop.pipeline.models import LineupChannel, XtreamStream
from bellhop.pipeline.providers import SchedulesDirectLineupProvider
from bellhop.pipeline.runner import PipelineRunner, PipelineRunOptions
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


def _assert_strictly_dial_contiguous(
  channels: list[LineupChannel],
) -> list[str]:
  """Assert channels are `chno`-sorted and groups form contiguous slices."""
  chnos = [c.chno for c in channels]
  assert chnos == sorted(chnos)
  seen_groups: list[str] = []
  closed_groups: set[str] = set()
  prev_group: str | None = None
  for ch in channels:
    if prev_group is None or ch.group != prev_group:
      assert ch.group not in closed_groups, (
        f"Group {ch.group!r} split non-contiguously at chno {ch.chno}"
      )
      if prev_group is not None:
        closed_groups.add(prev_group)
      seen_groups.append(ch.group)
      prev_group = ch.group
  return seen_groups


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
  assign_dial_contiguous_groups(
    channels, matcher=matcher, market="Montreal, QC", country="CAN"
  )
  assert "Kids" in channels[0].group
  assert channels[1].tvg_id == "USANetwork.ca"


def test_2d_language_genre_mdl_segmentation_across_bilingual_intl_and_french_majority(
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
  ordered_groups = _assert_strictly_dial_contiguous(projected.channels)
  by_chno = {c.chno: c for c in projected.channels}

  assert by_chno[701].group == "International — News & Info (701–705)"
  assert by_chno[1108].group == "French — Sports (1108–1111)"
  assert by_chno[1150].group == "French — Kids & Family (1150–1152)"
  assert by_chno[1161].group == "French — Movies (1161–1164)"
  assert by_chno[1300].group == "Movies (1300–1303)"
  assert by_chno[1402].group == "Sports (1400–1404)"
  assert by_chno[1520].group == "Science & Docs (1520–1523)"
  assert by_chno[1550].group == "Kids & Family (1550–1553)"
  assert by_chno[901].group == "Music & Audio (901–904)"
  assert by_chno[1640].group == "Music & Audio (1640–1643)"
  assert len(ordered_groups) == len(set(ordered_groups))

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
  _assert_strictly_dial_contiguous(fr_proj.channels)
  fr_by_no = {c.chno: c for c in fr_proj.channels}
  assert fr_by_no[101].group == "Sports (101–104)"
  assert fr_by_no[201].group == "Movies (201–204)"
  assert fr_by_no[601].group == "English — Sports (601–603)"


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
    effective_pins={},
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
  assign_dial_contiguous_groups(
    channels, matcher=matcher, market="Montréal, QC", country="CAN"
  )
  by_no = {c.chno: c for c in channels}
  assert "League & Overflows" in by_no[401].group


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

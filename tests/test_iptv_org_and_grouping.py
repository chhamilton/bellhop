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
  IptvOrgConfig,
  LineupConfig,
  StateConfig,
  XtreamConfig,
)
from bellhop.pipeline.dial_grouping import assign_dial_contiguous_groups
from bellhop.pipeline.iptv_org import (
  IptvOrgError,
  IptvOrgIndex,
  IptvOrgStore,
  clear_iptv_org_cache,
)
from bellhop.pipeline.lineup_retriever import retrieve_cable_lineup
from bellhop.pipeline.matcher import ChannelMatcher
from bellhop.pipeline.models import LineupChannel, XtreamStream
from bellhop.pipeline.providers import (
  RawProviderSlot,
  SchedulesDirectLineupProvider,
  normalize_provider_slots,
)
from tests.http_mock import MockHttpServer


def _assert_strictly_dial_contiguous(
  channels: list[LineupChannel],
) -> list[str]:
  """Assert channels are `chno`-sorted and groups form contiguous slices."""
  chnos = [c.chno for c in channels]
  assert chnos == sorted(chnos)
  seen_groups: list[str] = []
  seen_set: set[str] = set()
  prev_group: str | None = None
  for ch in channels:
    if ch.group != prev_group:
      assert ch.group not in seen_set, (
        f"Group {ch.group!r} reappeared non-contiguously at chno {ch.chno}"
      )
      seen_set.add(ch.group)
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
  ch_gz = gzip.compress(json.dumps(channels).encode("utf-8"), mtime=0)
  fd_gz = gzip.compress(json.dumps(feeds).encode("utf-8"), mtime=0)
  (bundle_dir / "channels.json.gz").write_bytes(ch_gz)
  (bundle_dir / "feeds.json.gz").write_bytes(fd_gz)
  ch_sha = hashlib.sha256(ch_gz).hexdigest()
  fd_sha = hashlib.sha256(fd_gz).hexdigest()
  digest = hashlib.sha256(f"{commit}:{ch_sha}:{fd_sha}".encode()).hexdigest()
  manifest = {
    "schema_version": 1,
    "upstream_repository": "https://github.com/iptv-org/database",
    "upstream_commit": commit,
    "license": "Unlicense",
    "patch": "",
    "patch_sha256": hashlib.sha256(b"").hexdigest(),
    "content_digest": digest,
    "datasets": ["channels", "feeds"],
    "counts": {"channels": len(channels), "feeds": len(feeds)},
    "files": {
      "channels.json.gz": ch_sha,
      "feeds.json.gz": fd_sha,
    },
  }
  (bundle_dir / "manifest.json").write_text(
    json.dumps(manifest), encoding="utf-8"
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
      "alt_names": ["Radio-Canada"],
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
      "categories": [],  # Initially uncategorized in v1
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
      "categories": [],  # V1 missing genre; v2 adds "movies"
      "is_nsfw": False,
      "closed": None,
      "replaced_by": None,
    },
    {
      "id": "MysteryBox.ca",
      "name": "Mystery Box",
      "alt_names": [],
      "country": "CA",
      "categories": ["general"],  # V2 reclassifies as "movies"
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
    missing_store.load_index()

  # 2. Plain JSON fixture without manifest.json loads with deterministic rev
  plain_dir = tmp_path / "plain_db"
  plain_dir.mkdir()
  (plain_dir / "channels.json").write_text(
    json.dumps(channels_v1), encoding="utf-8"
  )
  (plain_dir / "feeds.json").write_text(json.dumps(feeds_v1), encoding="utf-8")
  plain_store = IptvOrgStore(plain_dir)
  assert plain_store.is_available() is True
  plain_res = plain_store.load_index()
  assert plain_res.manifest is None
  assert plain_res.index.station_count == 5
  assert plain_store.load_index() is plain_res
  with pytest.raises(IptvOrgError, match=r"manifest\.json"):
    plain_store.load_index(verify_manifest=True)

  # 3. Gzipped bundle + manifest.json loads with verify_manifest=True
  #    and detects tampering
  bundle_dir = tmp_path / "pinned_db"
  _write_gz_bundle(
    bundle_dir,
    commit="1111111111111111111111111111111111111111",
    channels=channels_v1,
    feeds=feeds_v1,
  )
  iptv_store = IptvOrgStore(bundle_dir)
  res1 = iptv_store.load_index(verify_manifest=True)
  assert res1.manifest is not None
  assert res1.index.station_count == 5
  assert res1.revision.startswith("111111111111:")

  # 4. Wire into Phase (1) `retrieve_cable_lineup`: initial snapshot saved,
  #    unchanged revision hits cache, updated pinned revision regroups!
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
              "name": "Bell Fibe TV - Montreal (Digital)",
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
      xtream=XtreamConfig(cache_dir=Path("cache")),
      lineup=LineupConfig(
        backend="schedules_direct",
        lineup_id="CAN-0000001-X",
        postal_code="H3B",
        refresh_days=30.0,
        iptv_org=IptvOrgConfig(enabled=True),
      ),
      state=StateConfig(state_dir=Path("state")),
    )

    lu_res1 = await retrieve_cable_lineup(
      cfg, providers=[sd_provider], iptv_org_store=iptv_store
    )
    assert lu_res1.from_cache is False
    assert lu_res1.lineup.metadata.get("iptv_org_enriched") is True
    assert lu_res1.lineup.metadata.get("iptv_org_revision") == res1.revision

    # Cached call with unchanged static revision returns `from_cache=True`
    lu_cached = await retrieve_cable_lineup(
      cfg, providers=[sd_provider], iptv_org_store=iptv_store
    )
    assert lu_cached.from_cache is True

    # Upgrade pinned bundle to v2 (`MysteryBox.ca` gains `movies` +
    # `"Mystery Cinema"` alias)
    _write_gz_bundle(
      bundle_dir,
      commit="2222222222222222222222222222222222222222",
      channels=channels_v2,
      feeds=feeds_v1,
    )
    lu_res2 = await retrieve_cable_lineup(
      cfg, providers=[sd_provider], iptv_org_store=iptv_store
    )
    assert lu_res2.from_cache is False
    assert lu_res2.lineup.metadata.get("iptv_org_revision", "").startswith(
      "222222222222:"
    )
    assert 1301 in lu_res2.diff.modified_chnos
    ch_1301 = next(c for c in lu_res2.lineup.channels if c.chno == 1301)
    assert "Mystery Cinema" in ch_1301.aliases
    assert "Movies" in ch_1301.group

  # 5. Tampered .json.gz is rejected when verify_manifest=True
  tampered = gzip.compress(b"[]", mtime=0)
  (bundle_dir / "channels.json.gz").write_bytes(tampered)
  with pytest.raises(IptvOrgError, match="SHA-256 mismatch"):
    iptv_store.load_index(verify_manifest=True)


def test_closed_and_replaced_by_lifecycle_resolution() -> None:
  idx = IptvOrgIndex.from_json_payloads(
    channels_raw=[
      # Permanently shut down with no successor (`Telemagino`, `Yoopa`)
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
      # Multi-step / `@FeedId` rebrand chain: Discovery -> USANetwork.ca@East ->
      # active USANetwork.ca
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

  # 1. Defunct unreplaced aliases (`Telemagino`, `Yoopa`) are stripped while
  #    primary/active survive
  assert idx.is_permanently_closed_alias("Telemagino", country="CA") is True
  assert idx.is_permanently_closed_alias("Yoopa", country="CA") is True
  assert (
    idx.is_permanently_closed_alias("Disney Channel", country="CA") is False
  )
  assert idx.is_permanently_closed_id("Yoopa.ca") is True

  channels = [
    LineupChannel(
      chno=1140,
      name="Disney Channel",
      group="Old",
      language="en",
      tvg_id="Telemagino.ca",  # Stale defunct tvg_id gets replaced!
      aliases=["Disney Channel", "Telemagino", "Yoopa"],
    ),
    LineupChannel(
      chno=1520,
      name="Discovery Channel",
      group="Old",
      language="en",
      tvg_id="DiscoveryChannel.ca",
      aliases=["Discovery Channel"],
    ),
  ]
  assign_dial_contiguous_groups(
    channels, iptv_org_index=idx, market="Montreal, QC", country="CAN"
  )

  disney = channels[0]
  assert "Telemagino" not in disney.aliases
  assert "Yoopa" not in disney.aliases
  assert "Disney Channel" in disney.aliases
  assert disney.tvg_id == "DisneyChannel.ca"

  # 2. Stale "Discovery Channel" slot resolves `replaced_by: USANetwork.ca@East`
  #    -> `USANetwork.ca`
  rebranded = channels[1]
  assert rebranded.tvg_id == "USANetwork.ca"
  assert "USA Network" in rebranded.aliases
  assert "USA Network Canada" in rebranded.aliases


def test_2d_language_genre_mdl_segmentation_across_bilingual_intl_and_french_majority() -> (
  None
):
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
  idx = IptvOrgIndex.from_json_payloads(
    channels_raw=[
      {"id": cid, "name": name, "country": country, "categories": [cat]}
      for cid, name, country, cat, _lang in dataset
    ],
    feeds_raw=[
      {"channel": cid, "id": "M", "is_main": True, "languages": [lang]}
      for cid, _name, _country, _cat, lang in dataset
    ],
  )

  raw_slots = [
    # 700s: International News run across 5 languages -> "International — News &
    # Info"
    RawProviderSlot(chno=701, raw_name="Deutsche Welle", country="CAN"),
    RawProviderSlot(chno=702, raw_name="Al Jazeera Arabic", country="CAN"),
    RawProviderSlot(chno=703, raw_name="NHK World Japan", country="CAN"),
    RawProviderSlot(chno=704, raw_name="Canal 24 Horas", country="CAN"),
    RawProviderSlot(chno=705, raw_name="Rai News 24", country="CAN"),
    # 900s: Music & Audio block #1
    RawProviderSlot(chno=901, raw_name="Stingray Rock", country="CAN"),
    RawProviderSlot(chno=902, raw_name="Stingray Jazz", country="CAN"),
    RawProviderSlot(chno=903, raw_name="Stingray Classical", country="CAN"),
    RawProviderSlot(chno=904, raw_name="Stingray Pop", country="CAN"),
    # 1100s: French Sports, French Kids, French Movies
    RawProviderSlot(chno=1108, raw_name="RDS HD", country="CAN"),
    RawProviderSlot(chno=1109, raw_name="RDS 2 HD", country="CAN"),
    RawProviderSlot(chno=1110, raw_name="RDS Info HD", country="CAN"),
    RawProviderSlot(chno=1111, raw_name="TVA Sports HD", country="CAN"),
    RawProviderSlot(
      chno=1150, raw_name="Télétoon", language="fr", country="CAN"
    ),
    RawProviderSlot(chno=1151, raw_name="Tiji", language="fr", country="CAN"),
    RawProviderSlot(chno=1152, raw_name="Gulli", language="fr", country="CAN"),
    RawProviderSlot(chno=1161, raw_name="Super Écran 1", country="CAN"),
    RawProviderSlot(chno=1162, raw_name="Super Écran 2", country="CAN"),
    RawProviderSlot(chno=1163, raw_name="Super Écran 3", country="CAN"),
    RawProviderSlot(chno=1164, raw_name="Cinépop", country="CAN"),
    # 1300s–1550s: English majority blocks + unknown slot absorbed cleanly into
    # Sports
    RawProviderSlot(chno=1300, raw_name="Crave 1", country="CAN"),
    RawProviderSlot(chno=1301, raw_name="HBO 1", country="CAN"),
    RawProviderSlot(chno=1302, raw_name="Starz 1", country="CAN"),
    RawProviderSlot(chno=1303, raw_name="Turner Classic Movies", country="CAN"),
    RawProviderSlot(chno=1400, raw_name="TSN 1", country="CAN"),
    RawProviderSlot(chno=1401, raw_name="TSN 2", country="CAN"),
    RawProviderSlot(chno=1402, raw_name="Mystery Arena Feed", country="CAN"),
    RawProviderSlot(chno=1403, raw_name="Sportsnet One", country="CAN"),
    RawProviderSlot(chno=1404, raw_name="ESPN", country="CAN"),
    RawProviderSlot(chno=1520, raw_name="History", country="CAN"),
    RawProviderSlot(chno=1521, raw_name="National Geographic", country="CAN"),
    RawProviderSlot(chno=1522, raw_name="Smithsonian Channel", country="CAN"),
    RawProviderSlot(chno=1523, raw_name="BBC Earth", country="CAN"),
    RawProviderSlot(chno=1550, raw_name="YTV", country="CAN"),
    RawProviderSlot(chno=1551, raw_name="Treehouse", country="CAN"),
    RawProviderSlot(chno=1552, raw_name="Cartoon Network", country="CAN"),
    RawProviderSlot(chno=1553, raw_name="Disney Channel", country="CAN"),
    # 1640s: Second non-adjacent Music & Audio block -> disambiguated by dial
    # range!
    RawProviderSlot(chno=1640, raw_name="Stingray Loud", country="CAN"),
    RawProviderSlot(chno=1641, raw_name="Stingray Retro", country="CAN"),
    RawProviderSlot(chno=1642, raw_name="Stingray Vibe", country="CAN"),
    RawProviderSlot(chno=1643, raw_name="Stingray Country", country="CAN"),
  ]

  normalized = normalize_provider_slots(
    raw_slots,
    postal_code="H3B",
    market="Montreal, QC",
    provider_name="Bell Fibe TV",
    lineup_id="TVG-9100000001",
    iptv_org_index=idx,
  )
  ordered_groups = _assert_strictly_dial_contiguous(normalized)
  by_chno = {c.chno: c for c in normalized}

  assert by_chno[701].group == "International — News & Info (701–705)"
  assert by_chno[1108].group == "French — Sports (1108–1111)"
  assert by_chno[1150].group == "French — Kids & Family (1150–1152)"
  assert by_chno[1161].group == "French — Movies (1161–1164)"
  assert by_chno[1300].group == "Movies (1300–1303)"
  # Unknown channel 1402 ("Mystery Arena Feed") absorbed into surrounding Sports
  # run!
  assert by_chno[1402].group == "Sports (1400–1404)"
  assert by_chno[1520].group == "Science & Docs (1520–1523)"
  assert by_chno[1550].group == "Kids & Family (1550–1553)"
  # Two non-adjacent Music & Audio blocks get distinct dial-range titles
  assert by_chno[901].group == "Music & Audio (901–904)"
  assert by_chno[1640].group == "Music & Audio (1640–1643)"
  assert len(ordered_groups) == len(set(ordered_groups))

  # Flip market majority: French-majority lineup (no Quebec hardcoding!) ->
  # French becomes default ("Sports", "Movies") and minority English gets
  # "English — ..."!
  fr_majority_slots = [
    RawProviderSlot(chno=101, raw_name="RDS HD", country="CAN"),
    RawProviderSlot(chno=102, raw_name="RDS 2 HD", country="CAN"),
    RawProviderSlot(chno=103, raw_name="RDS Info HD", country="CAN"),
    RawProviderSlot(chno=104, raw_name="TVA Sports HD", country="CAN"),
    RawProviderSlot(chno=201, raw_name="Super Écran 1", country="CAN"),
    RawProviderSlot(chno=202, raw_name="Super Écran 2", country="CAN"),
    RawProviderSlot(chno=203, raw_name="Super Écran 3", country="CAN"),
    RawProviderSlot(chno=204, raw_name="Cinépop", country="CAN"),
    RawProviderSlot(chno=601, raw_name="TSN 1", country="CAN"),
    RawProviderSlot(chno=602, raw_name="TSN 2", country="CAN"),
    RawProviderSlot(chno=603, raw_name="Sportsnet One", country="CAN"),
  ]
  fr_norm = normalize_provider_slots(
    fr_majority_slots,
    postal_code="G1R",
    market="Quebec City, QC",
    provider_name="Videotron",
    lineup_id="TVG-9100000002",
    iptv_org_index=idx,
  )
  _assert_strictly_dial_contiguous(fr_norm)
  fr_by_no = {c.chno: c for c in fr_norm}
  assert fr_by_no[101].group == "Sports (101–104)"
  assert fr_by_no[201].group == "Movies (201–204)"
  assert fr_by_no[601].group == "English — Sports (601–603)"


def test_latin_accent_ligature_folding_and_iptv_org_stem_matching() -> None:
  assert strip_accents("Télé-Québec Français") == "Tele-Quebec Francais"
  assert strip_accents("Cœur & Sœur Æon") == "Coeur & Soeur Aeon"
  assert strip_accents("Straße Øresund Łódź") == "Strasse Oresund Lodz"

  idx = IptvOrgIndex.from_json_payloads(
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
        "id": "NationalGeographic.fr",
        "name": "National Geographic Channel",
        "alt_names": [],
        "country": "FR",
        "categories": ["documentary"],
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
      # Extra background stations sharing generic "Channel TV" suffixes
      *[
        {
          "id": f"Generic{i}.ca",
          "name": f"Sample {i} Channel TV",
          "alt_names": [],
          "country": "CA",
          "categories": ["entertainment"],
        }
        for i in range(12)
      ],
    ],
    feeds_raw=[
      {"channel": "CBFT.ca", "id": "M", "is_main": True, "languages": ["fra"]},
      {
        "channel": "NationalGeographic.ca",
        "id": "M",
        "is_main": True,
        "languages": ["eng"],
      },
      {
        "channel": "NationalGeographic.fr",
        "id": "M",
        "is_main": True,
        "languages": ["fra"],
      },
      {
        "channel": "Teletoon.ca",
        "id": "M",
        "is_main": True,
        "languages": ["fra"],
      },
      {"channel": "RDS.ca", "id": "M", "is_main": True, "languages": ["fra"]},
      {"channel": "RDS2.ca", "id": "M", "is_main": True, "languages": ["fra"]},
    ],
  )

  # 1. Domestic CA stem match ("National Geographic") beats foreign FR exact
  #    ("National Geographic Channel")!
  natgeo_hit = idx.lookup("National Geographic Channel", country="CA")
  assert natgeo_hit is not None
  assert natgeo_hit.channel.channel_id == "NationalGeographic.ca"
  assert natgeo_hit.channel.languages == ("eng",)

  # 2. Enrich slots via `normalize_provider_slots` and match against raw IPTV
  #    catalog
  slots = normalize_provider_slots(
    [
      RawProviderSlot(
        chno=1101,
        raw_name="CBFT Montreal, Quebec (Radio-Canada)",
        callsign="CBFT",
        country="CAN",
      ),
      RawProviderSlot(
        chno=153,
        raw_name="Télétoon Français",
        language="fr",
        country="CAN",
      ),
      RawProviderSlot(
        chno=1524,
        raw_name="National Geographic Channel HD",
        country="CAN",
      ),
      RawProviderSlot(
        chno=1108,
        raw_name="RDS HD",
        country="CAN",
      ),
    ],
    postal_code="H3B",
    market="Montréal, QC",
    provider_name="Bell Fibe TV",
    lineup_id="TVG-9100000001",
    iptv_org_index=idx,
  )
  by_no = {c.chno: c for c in slots}
  assert by_no[1524].language == "en"
  assert "Nat Geo" in by_no[1524].aliases
  assert any("ICI" in a for a in by_no[1101].aliases)

  catalog_streams = [
    XtreamStream(stream_id=101, name="CA: ICI MONTREAL FHD"),
    XtreamStream(stream_id=153, name="CA FR: TELETOON HD"),
    XtreamStream(stream_id=524, name="US: NATIONAL GEOGRAPHIC FHD"),
    XtreamStream(stream_id=525, name="CA: NAT GEO HD"),
    XtreamStream(stream_id=801, name="CA FR: RDS 2 FHD"),
    XtreamStream(stream_id=802, name="CA FR: RDS INFO FHD"),
    *[
      XtreamStream(stream_id=900 + i, name=f"US: SAMPLE {i} CHANNEL HD")
      for i in range(15)
    ],
  ]
  matcher = ChannelMatcher(catalog_streams)

  c1101 = matcher.find_candidates(by_no[1101])
  assert c1101 and c1101[0].stream.stream_id == 101

  c153 = matcher.find_candidates(by_no[153])
  assert c153 and c153[0].stream.stream_id == 153

  c1524 = matcher.find_candidates(by_no[1524])
  matched_1524_ids = {c.stream.stream_id for c in c1524}
  assert {524, 525} <= matched_1524_ids

  # Also verify direct fuzzy matching WITHOUT alias expansion ("National
  # Geographic Channel" -> "NATIONAL GEOGRAPHIC")
  bare_natgeo = LineupChannel(
    chno=1524,
    name="National Geographic Channel",
    group="Science & Docs",
    language="en",
    regions=["ca", "us"],
    aliases=["National Geographic Channel"],
  )
  bare_cands = matcher.find_candidates(bare_natgeo)
  assert any(c.stream.stream_id == 524 for c in bare_cands)

  # Digit & spin-off safety: "RDS" must NOT fuzzily match "RDS 2" or "RDS INFO"
  rds_cands = matcher.find_candidates(by_no[1108])
  assert rds_cands == []

  # Corporate parent `network` field must NOT collide with station names
  # (`Cinemax` has `network="HBO"`)
  hbo_idx = IptvOrgIndex.from_json_payloads(
    channels_raw=[
      {
        "id": "Cinemax.us",
        "name": "Cinemax",
        "alt_names": [],
        "network": "HBO",
        "country": "US",
        "categories": ["movies"],
      },
      {
        "id": "HBO.us",
        "name": "HBO",
        "alt_names": ["Home Box Office"],
        "network": None,
        "country": "US",
        "categories": ["movies"],
      },
      {
        "id": "StoriesbyAMC.us",
        "name": "Stories by AMC",
        "alt_names": [],
        "network": "AMC",
        "country": "US",
        "categories": ["entertainment"],
      },
      {
        "id": "AMC.us",
        "name": "AMC",
        "alt_names": [],
        "network": None,
        "country": "US",
        "categories": ["movies"],
      },
    ],
    feeds_raw=[],
  )
  hbo_match = hbo_idx.lookup("HBO", callsign="HBOCAN", country="CA")
  assert hbo_match is not None
  assert hbo_match.channel.channel_id == "HBO.us"
  amc_match = hbo_idx.lookup("AMC", callsign="AMC", country="CA")
  assert amc_match is not None
  assert amc_match.channel.channel_id == "AMC.us"


def test_iptv_org_lang_preservation_and_foreign_short_name_guard() -> None:
  """Protect CA langs and reject foreign short names & geo parens."""
  idx = IptvOrgIndex.from_json_payloads(
    channels_raw=[
      {
        "id": "AlJazeeraEnglish.qa",
        "name": "Al Jazeera English",
        "alt_names": ["Al Jazeera", "AJE"],
        "network": None,
        "country": "QA",
        "categories": ["news"],
      },
      {
        "id": "TSN.ua",
        "name": "TSN",
        "alt_names": [],
        "network": None,
        "country": "UA",
        "categories": ["news"],
      },
      {
        "id": "TeleMag.ru",
        "name": "TeleMag",
        "alt_names": [],
        "network": None,
        "country": "RU",
        "categories": ["general"],
      },
      {
        "id": "BBCNews.uk",
        "name": "BBC News",
        "alt_names": ["BBC World News"],
        "network": None,
        "country": "UK",
        "categories": ["news"],
      },
    ],
    feeds_raw=[
      {
        "channel": "AlJazeeraEnglish.qa",
        "id": "NorthAmerica",
        "is_main": True,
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

  # Foreign non-neighbor short names (<= 6 chars or acronym) are rejected.
  assert idx.lookup("TSN", callsign="TSN", country="CA") is None
  assert idx.lookup("Tele-Mag", callsign="TELEMAG", country="CA") is None

  # Normalized parenthetical descriptors never promote "North America" alone.
  bbc_slots = normalize_provider_slots(
    [
      RawProviderSlot(
        chno=500, raw_name="BBC News (North America)", country="CAN"
      )
    ],
    postal_code="H3B",
    market="Montréal, QC",
  )
  assert bbc_slots[0].aliases[0] == "BBC News"
  assert "North America" not in bbc_slots[0].aliases

  # Enriching "Al Jazeera English" keeps "en" instead of overwriting "ar".
  aje_slots = normalize_provider_slots(
    [
      RawProviderSlot(
        chno=501,
        raw_name="Al Jazeera English",
        callsign="AJE",
        language="en",
        country="CAN",
      )
    ],
    postal_code="H3B",
    market="Montréal, QC",
  )
  assign_dial_contiguous_groups(aje_slots, iptv_org_index=idx)
  assert aje_slots[0].language == "en"


def test_iptv_org_locode_chains_canonical_us_and_overflow_subgenres() -> None:
  """Cover UN/LOCODE city lookup, 2-hop/cycle rebrands, & subgenre MDL."""
  idx = IptvOrgIndex.from_json_payloads(
    channels_raw=[
      {
        "id": "CBFT.ca",
        "name": "ICI Radio-Canada Télé",
        "country": "CA",
        "categories": ["general"],
      },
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
    feeds_raw=[
      {
        "channel": "CBFT.ca",
        "id": "CBFT-DT",
        "is_main": False,
        "broadcast_area": ["ct/CAMTR"],
        "languages": ["fra"],
      }
    ],
  )
  assert idx.feed_city_for_callsign("CBFT-DT") == "Montreal"
  abc_hit = idx.lookup("ABC (Burlington)", country="US")
  assert abc_hit is not None and abc_hit.channel.channel_id == "ABC.us"
  hop_hit = idx.lookup("Hop One", tvg_id="OldHop1.ca", country="CA")
  assert hop_hit is not None and hop_hit.channel.channel_id == "ABC.us"
  assert idx.is_permanently_closed_id("CycleA.ca") is True

  slots = [
    RawProviderSlot(chno=1, raw_name="On Demand Television"),
    RawProviderSlot(chno=2, raw_name="International Programming"),
    RawProviderSlot(chno=3, raw_name="Radio"),
    RawProviderSlot(chno=101, raw_name="CBFT", callsign="CBFT", language="fr"),
    *[
      RawProviderSlot(chno=200 + i, raw_name=f"TSN {i}", country="CAN")
      for i in range(1, 13)
    ],
    *[
      RawProviderSlot(
        chno=400 + i, raw_name=f"NHL Centre Ice {i}", country="CAN"
      )
      for i in range(1, 7)
    ],
  ]
  normed = normalize_provider_slots(
    slots,
    postal_code="H3B",
    market="Montréal, QC",
    iptv_org_index=idx,
  )
  by_no = {c.chno: c for c in normed}
  assert by_no[101].name == "ICI Radio-Canada Télé (Montreal)"
  assert "League & Overflows" in by_no[401].group


def test_iptv_org_multiplex_callsign_disambiguation_and_mynet() -> None:
  """Disambiguate shared OTA multiplex callsigns & map MyNet stations."""
  idx = IptvOrgIndex.from_json_payloads(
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
        "id": "WPTZ-DT1",
        "name": "WPTZ",
        "is_main": False,
        "broadcast_area": ["c/US"],
        "languages": ["eng"],
      },
      {
        "channel": "MeTV.us",
        "id": "WPTZ-DT3",
        "name": "WPTZ",
        "is_main": False,
        "broadcast_area": ["c/US"],
        "languages": ["eng"],
      },
      {
        "channel": "Oxygen.us",
        "id": "WYCI-DT2",
        "name": "WYCI",
        "is_main": False,
        "broadcast_area": ["c/US"],
        "languages": ["eng"],
      },
    ],
  )
  wptz_primary = idx.lookup("NBC (WPTZ)", callsign="WPTZ", country="US")
  assert (
    wptz_primary is not None and wptz_primary.channel.channel_id == "NBC.us"
  )

  wptz_bare = idx.lookup("WPTZ", callsign="WPTZ", country="US")
  assert wptz_bare is not None and wptz_bare.channel.channel_id == "NBC.us"

  mynet_hit = idx.lookup(
    "MyNet (WYCI)", callsign="WYCI", aliases=["MyNet"], country="US"
  )
  assert mynet_hit is not None and mynet_hit.channel.channel_id == "MNT.us"

  # Without MNT.us, distinct brand "MyNet (WYCI)" must NOT bind to Oxygen.us.
  idx_no_mnt = IptvOrgIndex.from_json_payloads(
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
        "id": "WYCI-DT2",
        "name": "WYCI",
        "is_main": False,
        "broadcast_area": ["c/US"],
        "languages": ["eng"],
      },
    ],
  )
  assert (
    idx_no_mnt.lookup(
      "MyNet (WYCI)", callsign="WYCI", aliases=["MyNet"], country="US"
    )
    is None
  )

"""Focused unit tests for `ExportBundleReader` and `bellhop` domain layers."""

from __future__ import annotations

import ast
import json
from pathlib import Path

from bellhop.common.export_bundle import (
  ExportBundleReader,
  MultiExportBundleReader,
)
from bellhop.web.store import LineupGuideStore
from bellhop.xtream.server import XtreamExportStore

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_export_bundle_reader_empty_volume_and_store_parity(
  tmp_path: Path,
) -> None:
  """Verify stores share empty-volume handling via ExportBundleReader."""
  xtream_dir = tmp_path / "xtream"
  xtream_dir.mkdir()

  reader = ExportBundleReader(xtream_dir)
  empty = reader.read(fallback_xmltv_url="http://panel.example/xmltv.php")
  assert empty.initialized is False
  assert empty.lineup_id == "UNINITIALIZED"
  assert empty.provider == "Bellhop"
  assert empty.xmltv_url == "http://panel.example/xmltv.php"
  assert empty.categories == []
  assert empty.streams == []

  guide_snap = LineupGuideStore(xtream_dir).get_snapshot()
  xt_snap = XtreamExportStore(
    xtream_dir, fallback_xmltv_url="http://panel.example/xmltv.php"
  ).get_snapshot()
  assert guide_snap.lineup_id == xt_snap.lineup_id == "UNINITIALIZED"
  assert guide_snap.provider == xt_snap.provider == "Bellhop"
  assert guide_snap.channels == []
  assert xt_snap.streams == []
  assert xt_snap.xmltv_url == "http://panel.example/xmltv.php"

  # Dynamic fallback URL provider invalidates cached bundle when URL changes.
  url_box = ["http://panel-a.example/xmltv.php"]
  dyn_reader = ExportBundleReader(
    xtream_dir, fallback_xmltv_url_provider=lambda: url_box[0]
  )
  _sig1, b1 = dyn_reader.read_cached()
  assert b1.xmltv_url == "http://panel-a.example/xmltv.php"
  url_box[0] = "http://panel-b.example/xmltv.php"
  _sig2, b2 = dyn_reader.read_cached()
  assert b2.xmltv_url == "http://panel-b.example/xmltv.php"

  multi_reader = MultiExportBundleReader(
    fallback_xmltv_url="http://stale.example/xmltv.php",
    fallback_xmltv_url_provider=lambda: url_box[0],
    default_xtream_dir=xtream_dir,
  )
  multi_store = LineupGuideStore(xtream_dir, multi_reader=multi_reader)
  assert (
    multi_store.get_snapshot().xmltv_url == "http://panel-b.example/xmltv.php"
  )
  url_box[0] = "http://panel-c.example/xmltv.php"
  assert (
    multi_store.get_snapshot().xmltv_url == "http://panel-c.example/xmltv.php"
  )
  multi_store.fallback_xmltv_url = "http://override.example/xmltv.php"
  assert (
    multi_store.get_snapshot().xmltv_url == "http://override.example/xmltv.php"
  )


def test_export_bundle_reader_fallbacks_and_category_synthesis(
  tmp_path: Path,
) -> None:
  """Verify split JSON -> legacy bundle -> primary bundle & fallback IDs."""
  xtream_dir = tmp_path / "xtream"
  xtream_dir.mkdir()

  reader = ExportBundleReader(xtream_dir)
  sig_empty = reader.compute_signature()

  # Split JSON synthesizes missing category_id "9" and parses fallback IDs.
  (xtream_dir / "get_live_streams.json").write_text(
    json.dumps(
      [
        {
          "num": 1201,
          "name": "CTV Montreal",
          "stream_id": 403,
          "category_id": "9",
          "direct_source": "http://up.example/live/u/p/403.ts",
          "guide": {
            "group_title": "English Networks",
            "official_logo": "https://img/ctv.png",
            "epg_channel_id": "CFCF.ca",
            "official_tvg_id": "CTVMtl.ca",
            "upstream_epg_channel_id": "cfcf.up",
            "fallback_sources": [
              "http://up.example/live/u/***/404.ts",
              "http://up.example/live/u/p/405.ts",
            ],
            "fallback_stream_ids": [404, 405, 404, "bad", 403],
          },
        }
      ]
    ),
    encoding="utf-8",
  )
  assert reader.compute_signature() != sig_empty
  from_split = reader.read()
  assert from_split.streams[0].num == 1201
  assert from_split.streams[0].fallback_stream_ids == (404, 405, 403)
  assert from_split.streams[0].stream_icon == "https://img/ctv.png"
  assert from_split.streams[0].fallback_sources == (
    "http://up.example/live/u/p/405.ts",
  )
  assert from_split.streams[0].epg_aliases == (
    "CFCF.ca",
    "CTVMtl.ca",
    "cfcf.up",
  )
  assert from_split.categories[0].category_id == "9"
  assert from_split.categories[0].category_name == "English Networks"
  assert from_split.categories[0].channel_count == 1

  # Legacy bundle filename is ignored; primary overrides split JSON.
  primary_payload = {
    "lineup_info": {"lineup_id": "PRIMARY-ID", "provider": "Bellhop Primary"},
    "server_info": {"timezone": "America/Toronto"},
    "user_info": {"max_connections": "2", "allowed_output_formats": ["ts"]},
    "epg_guide": {"xmltv_url": "http://primary.example/xmltv.php"},
    "live_categories": [{"category_id": "1", "category_name": "News"}],
    "live_streams": [
      {
        "num": 1001,
        "name": "CBC News",
        "stream_id": 901,
        "category_id": "1",
        "direct_source": "http://up.example/live/u/p/901.ts",
      }
    ],
  }
  (xtream_dir / "bell_fibe_xtream_playlist.json").write_text(
    json.dumps({"lineup_info": {"lineup_id": "IGNORED-ID"}}), encoding="utf-8"
  )
  assert reader.read().lineup_id == "UNINITIALIZED"
  (xtream_dir / "bellhop_xtream_playlist.json").write_text(
    json.dumps(primary_payload), encoding="utf-8"
  )
  from_primary = reader.read()
  assert from_primary.lineup_id == "PRIMARY-ID"
  assert from_primary.provider == "Bellhop Primary"
  assert from_primary.allowed_output_formats == ("ts",)
  assert from_primary.xmltv_url == "http://primary.example/xmltv.php"


def test_bellhop_domain_layer_boundaries() -> None:
  """Enforce acyclic domain layering across `src/bellhop/` subpackages."""
  assert not (REPO_ROOT / "src" / "bellhop_web").exists(), (
    "Legacy top-level src/bellhop_web/ must not exist; domain subpackages live under src/bellhop/"
  )

  allowed_deps: dict[str, set[str]] = {
    "common": set(),
    "logos": {"common"},
    "config": {"common"},
    "epg": {"common", "config"},
    "scheduler": {"common", "config"},
    "web": {"common", "epg", "logos"},
    "xtream": {"common", "config", "epg", "logos"},
    "pipeline": {"common", "config", "epg", "logos", "xtream"},
    "serve": {"common", "config", "epg", "logos", "scheduler", "web", "xtream"},
  }

  pkg_root = REPO_ROOT / "src" / "bellhop"
  violations: list[str] = []

  def _domain_of_module(mod: str) -> str | None:
    if not mod.startswith("bellhop."):
      return None
    parts = mod.split(".")
    return parts[1] if len(parts) >= 2 else None

  for py_file in sorted(pkg_root.rglob("*.py")):
    rel = py_file.relative_to(pkg_root)
    src_domain = rel.parts[0] if len(rel.parts) >= 2 else rel.stem
    if src_domain not in allowed_deps:
      continue
    permitted = allowed_deps[src_domain] | {src_domain}
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    for node in ast.walk(tree):
      imported: list[tuple[int, str]] = []
      if isinstance(node, ast.Import):
        imported.extend((node.lineno, alias.name) for alias in node.names)
      elif isinstance(node, ast.ImportFrom) and node.module:
        imported.append((node.lineno, node.module))
      for lineno, mod in imported:
        if mod == "bellhop_web" or mod.startswith("bellhop_web."):
          violations.append(f"{rel}:{lineno} -> legacy {mod}")
          continue
        target_domain = _domain_of_module(mod)
        if target_domain is not None and target_domain not in permitted:
          violations.append(
            f"{rel}:{lineno} ({src_domain}) -> forbidden {mod} ({target_domain})"
          )
        # `bellhop.pipeline` may import `bellhop.xtream.client`, never
        # `bellhop.xtream.server`
        if src_domain == "pipeline" and mod.startswith("bellhop.xtream.server"):
          violations.append(f"{rel}:{lineno} (pipeline) -> forbidden {mod}")

  assert violations == [], (
    f"Domain layer boundary violated in src/bellhop/: {violations}"
  )


def test_resolve_channel_id_strips_legacy_sd_suffixes() -> None:
  """Canonical channel ID resolution strips `sd.` prefix & `.dial` suffix."""
  from bellhop.common.dial import resolve_channel_id

  assert (
    resolve_channel_id(
      channel_id="sd.58646.108",
      epg_channel_id="sd.58646.108",
      chno=108,
    )
    == "58646"
  )
  assert (
    resolve_channel_id(gracenote_station_id="gn:58646", chno=202) == "58646"
  )
  assert resolve_channel_id(tvg_id="sd.58646.202", chno=202) == "58646"
  assert resolve_channel_id(epg_channel_id="RDS.ca", chno=1108) == "id-rds.ca"
  assert resolve_channel_id(chno=1108) == "ch-1108"


def test_export_bundle_option1a_all_category_dedup_and_coalesced_epg(
  tmp_path: Path,
) -> None:
  """Verify Option 1A counts, `is_duplicate` parsing, & EPG coalescing."""
  bundle_dir = tmp_path / "opt1a"
  bundle_dir.mkdir()
  (bundle_dir / "bellhop_xtream_playlist.json").write_text(
    json.dumps(
      {
        "lineup_info": {
          "lineup_id": "CAN-1",
          "provider": "Cable",
          "all_category_id": "1",
        },
        "live_categories": [
          {"category_id": "1", "category_name": "All"},
          {"category_id": "2", "category_name": "Shopping"},
        ],
        "live_streams": [
          {
            "num": 215,
            "name": "TSC",
            "stream_id": 215,
            "epg_channel_id": "TSC.ca",
            "category_id": "1",
            "category_ids": [1],
            "guide": {
              "channel_id": "tsc-canon",
              "gracenote_station_id": "gn-hd",
              "upstream_stream_id": 9001,
              "is_duplicate": True,
              "canonical_chno": 1614,
            },
          },
          {
            "num": 1614,
            "name": "TSC HD",
            "stream_id": 1614,
            "epg_channel_id": "TSC.ca",
            "category_id": "2",
            "category_ids": [1, 2],
            "guide": {
              "channel_id": "tsc-canon",
              "gracenote_station_id": "gn-hd",
              "upstream_stream_id": 9001,
              "is_duplicate": False,
              "canonical_chno": 1614,
            },
          },
        ],
        "missing_channels": [
          {
            "chno": 100501,
            "channel_number": "5.1",
            "name": "Local Sub",
            "callsign": None,
            "status": "no_stream",
            "reason": "No matching stream in provider catalog (Sub.us)",
          },
          {
            "chno": 3,
            "name": "Barker",
            "callsign": "BRK",
            "status": "dropped",
          },
          {
            "chno": 3,
            "name": "Duplicate Barker",
            "status": "unmatched",
          },
        ],
      }
    ),
    encoding="utf-8",
  )

  bundle = ExportBundleReader(bundle_dir).read()
  assert bundle.all_category_id == "1"
  assert [(c.category_id, c.channel_count) for c in bundle.categories] == [
    ("1", 2),
    ("2", 1),
  ]
  by_no = {s.num: s for s in bundle.streams}
  assert by_no[215].is_duplicate is True
  assert by_no[215].canonical_chno == 1614
  assert by_no[215].upstream_stream_id == 9001
  assert by_no[1614].is_duplicate is False
  assert by_no[215].epg_channel_id == by_no[1614].epg_channel_id
  assert [
    (m.chno, m.channel_number, m.status) for m in bundle.missing_channels
  ] == [
    (3, "3", "dropped"),
    (100501, "5.1", "no_stream"),
  ]

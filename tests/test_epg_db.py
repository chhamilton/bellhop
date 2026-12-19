"""Unit and failure-mode tests for `EpgDatabase` (`bellhop.epg.db`)."""

from __future__ import annotations

import contextlib
import sqlite3
import stat
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree

import pytest

from bellhop.epg.db import (
  EPG_DB_SCHEMA_VERSION,
  SD_PROGRAM_RETENTION_SEC,
  EpgDatabase,
  SdLineupRecord,
  SdStationRow,
)
from bellhop.epg.models import (
  ProgramItem,
  extract_sports_matchup,
  format_display_title,
)
from bellhop.epg.xmltv import parse_xmltv_for_channels


@dataclass(frozen=True, slots=True)
class _StubChannel:
  chno: int
  name: str
  callsign: str | None
  epg_channel_id: str
  sd_chno: int | None = None
  logo: str = ""
  language: str = "fr"
  epg_aliases: tuple[str, ...] = ()
  gracenote_station_id: str = ""


@dataclass(frozen=True, slots=True)
class _StubSnapshot:
  channels: tuple[_StubChannel, ...]
  lineup_id: str = "CAN-BELLFIBE-MTL-X"
  provider: str = "Bell Fibe TV"
  market: str = "Montréal, QC"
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


def test_missing_database_queries_return_empty_without_creating_file(
  tmp_path: Path,
) -> None:
  db_path = tmp_path / "cache" / "missing.sqlite3"
  db = EpgDatabase(db_path)

  assert db.get_meta() == {}
  assert db.has_sd_cache() is False
  assert db.coverage_stats(now_ts=1_700_000_000).total_programs == 0
  assert db.cached_coverage_stats(now_ts=1_700_000_000).active_programs == 0
  assert db.prune_stale_airings(stale_cutoff_ts=1_700_000_000) == (0, 0)
  assert db.query_channel_schedule("10001", "RDS.ca") == []
  assert (
    db.query_channels_window(["10001"], min_stop_ts=0, max_start_ts=100) == {}
  )
  assert db.load_sd_lineups() == {}
  assert db.get_sd_schedule_md5s(["10001"], ["2026-11-25"]) == {}
  assert db.load_sd_airings(["10001"], ["2026-11-25"]) == {}
  assert db.get_sd_program_md5s(["EP1"]) == {}
  assert db.load_sd_programs(["EP1"]) == {}
  assert db.touch_and_prune_sd_programs(["EP1"], now_ts=1_700_000_000.0) == 0
  assert not db_path.exists()


@pytest.mark.parametrize(
  "corrupt_kind",
  ["zero_byte", "non_sqlite_header", "corrupted_btree_pages"],
)
def test_corrupt_or_empty_database_recovers_cleanly(
  tmp_path: Path, corrupt_kind: str
) -> None:
  db_path = tmp_path / "cache" / "epg.sqlite3"
  db_path.parent.mkdir(parents=True, exist_ok=True)

  if corrupt_kind == "zero_byte":
    db_path.write_bytes(b"")
  elif corrupt_kind == "non_sqlite_header":
    db_path.write_bytes(b"NOT_A_SQLITE_FILE_HEADER_1234567890")
  else:
    # Valid 16-byte SQLite header followed by garbage page bytes triggers
    # DatabaseError
    db_path.write_bytes(b"SQLite format 3\x00" + b"\xff" * 8192)

  db = EpgDatabase(db_path)
  db.ensure_initialized()

  assert db_path.is_file()
  assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
  with contextlib.closing(sqlite3.connect(db_path)) as conn:
    user_ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
    auto_vac = int(conn.execute("PRAGMA auto_vacuum").fetchone()[0])
    journal = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
  assert user_ver == EPG_DB_SCHEMA_VERSION
  assert auto_vac == 2
  assert journal == "wal"


def test_schema_version_mismatch_drops_dynamic_tables_and_recreates(
  tmp_path: Path,
) -> None:
  db_path = tmp_path / "cache" / "epg.sqlite3"
  db_path.parent.mkdir(parents=True, exist_ok=True)

  with contextlib.closing(sqlite3.connect(db_path)) as conn:
    conn.execute("CREATE TABLE legacy_orphan_table (id INTEGER PRIMARY KEY)")
    conn.execute("INSERT INTO legacy_orphan_table (id) VALUES (42)")
    conn.execute("PRAGMA user_version = 999")
    conn.commit()

  db = EpgDatabase(db_path)
  db.ensure_initialized()

  with contextlib.closing(sqlite3.connect(db_path)) as conn:
    tables = {
      str(r[0])
      for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
      ).fetchall()
    }
    user_ver = int(conn.execute("PRAGMA user_version").fetchone()[0])

  assert "legacy_orphan_table" not in tables
  assert "guide_airings" in tables
  assert "sd_programs" in tables
  assert user_ver == EPG_DB_SCHEMA_VERSION


def test_synthetic_chno_ids_and_orphans_never_leak_into_chunked_xmltv(
  tmp_path: Path,
) -> None:
  db = EpgDatabase(tmp_path / "cache" / "epg.sqlite3")
  snap = _StubSnapshot(
    channels=(
      _StubChannel(
        chno=1101,
        name="ICI RDI",
        callsign="RDI",
        epg_channel_id="ICIRDI.ca",
        logo="https://logos.example/rdi.png",
      ),
      # Duplicate SD/HD channel sharing `ICIRDI.ca` must not double-emit
      # programmes
      _StubChannel(
        chno=101,
        name="ICI RDI SD",
        callsign="RDI",
        epg_channel_id="ICIRDI.ca",
      ),
      # Channel with empty `epg_channel_id` uses internal `ch.1200` for
      # `/api/epg/1200`
      _StubChannel(
        chno=1200,
        name="Local Community Access",
        callsign="LOCAL",
        epg_channel_id="",
      ),
    )
  )

  now_ts = 1_763_510_400
  rdi_items = [
    ProgramItem(
      id=f"rdi-{idx}",
      channel_id="ICIRDI.ca",
      title=f"Bulletin {idx} & Direct",
      sub_title=f"Édition {idx}",
      description="Nouvelles en continu.",
      category="News",
      start_timestamp=now_ts + idx * 1800,
      stop_timestamp=now_ts + (idx + 1) * 1800,
    )
    for idx in range(5)
  ]
  local_items = [
    ProgramItem(
      id="loc-1",
      channel_id="",
      title="City Council Live",
      start_timestamp=now_ts,
      stop_timestamp=now_ts + 3600,
    )
  ]
  orphan_items = [
    ProgramItem(
      id="orph-1",
      channel_id="ch.9999",
      title="Unmapped Synthetic Leak",
      start_timestamp=now_ts,
      stop_timestamp=now_ts + 3600,
    ),
    ProgramItem(
      id="orph-2",
      channel_id="UndeclaredChannel.tv",
      title="Undeclared Channel Leak",
      start_timestamp=now_ts,
      stop_timestamp=now_ts + 3600,
    ),
  ]

  inserted = db.replace_guide_schedules(
    snap=snap,
    programs_by_id={
      "ICIRDI.ca": rdi_items,
      "ch.9999": orphan_items[:1],
      "UndeclaredChannel.tv": orphan_items[1:],
    },
    programs_by_channel_id={"ch-1200": local_items},
    fetched_at=float(now_ts),
    guide_fingerprint="fp-test-1",
    xmltv_url_redacted="http://panel.example/xmltv.php?username=alice&password=***",
  )
  assert inserted > 5
  assert db.get_meta()["guide_fingerprint"] == "fp-test-1"

  # Web Guide `/api/epg/ch-1200` still serves the `epg_channel_id=""` channel
  ch1200_sched = db.query_channel_schedule("ch-1200", "")
  assert len(ch1200_sched) == 1
  assert ch1200_sched[0].title == "City Council Live"

  # Stream XMLTV with tiny 64-byte chunk flushes and 2-row keyset pages
  chunks = list(db.iter_xmltv_chunks(snap, chunk_target_bytes=64, page_rows=2))
  assert len(chunks) >= 6
  xml_text = b"".join(chunks).decode("utf-8")

  assert "ch.1200" not in xml_text
  assert "ch.9999" not in xml_text
  assert "UndeclaredChannel.tv" not in xml_text
  assert "City Council Live" not in xml_text

  root = ElementTree.fromstring(xml_text)
  declared_channels = {
    el.attrib["id"] for el in root.findall("channel") if "id" in el.attrib
  }
  assert declared_channels == {"ICIRDI.ca"}
  programmes = root.findall("programme")
  # 5 programmes for primary chno 1101 only (duplicate chno 101 suppressed)
  assert len(programmes) == 5
  assert {el.attrib["channel"] for el in programmes} <= declared_channels


def test_sd_program_retention_pruning_and_stale_airings_eviction(
  tmp_path: Path,
) -> None:
  db = EpgDatabase(tmp_path / "cache" / "epg.sqlite3")
  now_ts = 1_763_510_400.0

  rec = SdLineupRecord(
    lineup_id="CAN-0000001-X",
    name="Bell Fibe Montreal",
    location="Montreal",
    modified="2026-11-01T00:00:00Z",
    fetched_at=now_ts - 3600.0,
    stations={
      "10001": SdStationRow(
        station_id="10001", name="RDS", callsign="RDS", language="fr"
      )
    },
    chno_to_station={1108: "10001"},
  )
  db.save_sd_lineup(rec)
  db.touch_sd_lineup_fetched_at("CAN-0000001-X", now_ts)
  loaded_lu = db.load_sd_lineups()
  assert loaded_lu["CAN-0000001-X"].fetched_at == now_ts
  assert loaded_lu["CAN-0000001-X"].chno_to_station == {1108: "10001"}

  old_ts = now_ts - SD_PROGRAM_RETENTION_SEC - 7200.0
  db.upsert_sd_programs(
    {
      "EP_ACTIVE": {"md5": "m1", "title": "Active Show", "category": "Sports"},
      "EP_STALE": {"md5": "m2", "title": "Expired 15d Ago", "category": "News"},
    },
    updated_at=old_ts,
  )
  assert db.has_sd_cache() is True
  pruned = db.touch_and_prune_sd_programs(["EP_ACTIVE"], now_ts=now_ts)
  assert pruned == 1
  assert set(db.load_sd_programs(["EP_ACTIVE", "EP_STALE"]).keys()) == {
    "EP_ACTIVE"
  }

  db.upsert_sd_schedule_days(
    [
      ("10001", "2026-11-20", "md5-old", [{"programID": "EP_STALE"}]),
      ("10001", "2026-11-25", "md5-cur", [{"programID": "EP_ACTIVE"}]),
    ],
    min_keep_date="2026-11-24",
  )
  assert db.get_sd_schedule_md5s(["10001"], ["2026-11-20", "2026-11-25"]) == {
    ("10001", "2026-11-25"): "md5-cur"
  }

  # Expiring all `guide_airings` clears `fetched_at` and resets cached active
  # count
  snap = _StubSnapshot(
    channels=(
      _StubChannel(
        chno=1108, name="RDS", callsign="RDS", epg_channel_id="RDS.ca"
      ),
    )
  )
  db.replace_guide_schedules(
    snap=snap,
    programs_by_id={
      "RDS.ca": [
        ProgramItem(
          id="p1",
          channel_id="RDS.ca",
          title="Short Show",
          start_timestamp=int(now_ts),
          stop_timestamp=int(now_ts) + 1800,
        )
      ]
    },
    fetched_at=now_ts,
  )
  assert "fetched_at" in db.get_meta()
  assert (
    db.cached_coverage_stats(now_ts=int(now_ts) + 7200).active_programs == 0
  )
  evicted, remaining = db.prune_stale_airings(
    stale_cutoff_ts=int(now_ts) + 3600
  )
  assert (evicted, remaining) == (1, 0)
  assert "fetched_at" not in db.get_meta()


@pytest.mark.asyncio
async def test_xmltv_download_size_cap_aborts_and_unlinks_temp_file(
  tmp_path: Path,
) -> None:
  """Verify `max_xmltv_bytes` aborts oversized feeds and removes temp."""
  from aiohttp import web

  from bellhop.epg.refresh import EpgRefreshConfig, EpgRefreshService
  from bellhop.web.store import LineupGuideStore
  from tests.conftest import write_minimal_xtream_export
  from tests.http_mock import MockHttpServer

  def _oversized_xmltv(_req: web.Request) -> web.Response:
    big_xml = (
      '<?xml version="1.0"?><tv>'
      + (
        '<programme start="20990101000000 +0000" stop="20990101010000 +0000" channel="ICIRDI.ca"><title>'
        + "X" * 2048
        + "</title></programme>"
      )
      + "</tv>"
    )
    return web.Response(
      status=200, content_type="application/xml", text=big_xml
    )

  async with MockHttpServer(_oversized_xmltv) as mock:
    xt_dir = write_minimal_xtream_export(
      tmp_path / "output" / "xtream",
      xmltv_url=f"{mock.base_url}/xmltv.php?username=u&password=super_secret_pw",
    )
    cache_file = tmp_path / "cache" / "epg.sqlite3"
    refresher = EpgRefreshService(
      LineupGuideStore(xt_dir),
      EpgRefreshConfig(
        enabled=True,
        cache_file=cache_file,
        max_xmltv_bytes=1024,
      ),
      session_factory=mock.session_factory,
    )
    st = await refresher.refresh_now(force=True, reason="cap_test")
    assert st["state"] == "error"
    assert "exceed" in (st["last_error"] or "").lower()
    assert "super_secret_pw" not in (st["last_error"] or "")
    assert list(cache_file.parent.glob("xmltv_fetch_*.xml")) == []


def test_epg_db_keyset_query_plan_pooling_and_xmltv_bomb_guards(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  """Verify SQLite row-value index seek, read connection reuse, & bomb caps."""
  import gzip

  from bellhop.epg.models import reconcile_non_overlapping_schedule
  from bellhop.epg.xmltv import parse_xmltv_for_channels

  db_path = tmp_path / "cache" / "epg.sqlite3"
  db = EpgDatabase(db_path)
  snap = _StubSnapshot(
    channels=(
      _StubChannel(
        chno=1101,
        name="ICI RDI",
        callsign="RDI",
        epg_channel_id="ICIRDI.ca",
      ),
    )
  )
  now_ts = 1_763_510_400
  db.replace_guide_schedules(
    snap=snap,
    programs_by_id={
      "ICIRDI.ca": [
        ProgramItem(
          id="p1",
          channel_id="ICIRDI.ca",
          title="News",
          start_timestamp=now_ts,
          stop_timestamp=now_ts + 3600,
        )
      ]
    },
    fetched_at=float(now_ts),
  )

  # 1. Verify row-value keyset SQL compiles to an index SEARCH (never SCAN).
  with contextlib.closing(sqlite3.connect(db_path)) as raw_conn:
    plan = raw_conn.execute(
      "EXPLAIN QUERY PLAN "
      "SELECT channel_id, start_ts "
      "FROM guide_airings "
      "WHERE (channel_id, start_ts) > (?, ?) "
      "ORDER BY channel_id ASC, start_ts ASC LIMIT ?",
      ("", -1, 100),
    ).fetchall()
  plan_text = " ".join(str(row[-1]) for row in plan).upper()
  assert "SEARCH GUIDE_AIRINGS" in plan_text
  assert "SCAN " not in plan_text

  # 2. Verify repeated read queries reuse pooled connections with 0 chmods.
  from typing import Any

  connect_count = 0
  chmod_calls: list[Path] = []
  orig_connect: Any = sqlite3.connect

  def _counting_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
    nonlocal connect_count
    connect_count += 1
    conn: sqlite3.Connection = orig_connect(*args, **kwargs)
    return conn

  monkeypatch.setattr(sqlite3, "connect", _counting_connect)
  monkeypatch.setattr(
    "bellhop.epg.db.chmod_private_file",
    lambda p: chmod_calls.append(p),
  )
  assert db.get_meta()["fetched_at"]
  assert len(db.query_channel_schedule("id-icirdi.ca", "ICIRDI.ca")) == 1
  win = db.query_channels_window(
    ["id-icirdi.ca"], min_stop_ts=0, max_start_ts=now_ts + 7200
  )
  assert len(win["id-icirdi.ca"]) == 1
  assert b"".join(db.iter_xmltv_chunks(snap)).count(b"<programme") == 1
  assert connect_count == 0
  assert chmod_calls == []
  db.close()

  # 3. Verify gzip decompression bomb and ENTITY bomb are rejected while
  #    benign DOCTYPE parses cleanly.
  bomb_xml = (
    '<?xml version="1.0"?><tv>'
    '<programme start="20990101000000 +0000" stop="20990101010000 +0000" '
    'channel="icirdi.ca"><title>' + ("A" * 40000) + "</title></programme></tv>"
  ).encode("utf-8")
  bomb_gz = tmp_path / "bomb.xml.gz"
  bomb_gz.write_bytes(gzip.compress(bomb_xml))
  with pytest.raises(ValueError, match="exceeded decompressed safety limit"):
    parse_xmltv_for_channels(
      bomb_gz,
      {"icirdi.ca": "ICIRDI.ca"},
      now_timestamp=now_ts,
      max_decompressed_bytes=32768,
    )

  entity_xml = tmp_path / "entity.xml"
  entity_xml.write_text(
    '<?xml version="1.0"?><!DOCTYPE tv [<!ENTITY xxe "boom">]>'
    "<tv><programme/></tv>",
    encoding="utf-8",
  )
  with pytest.raises(ValueError, match="ENTITY"):
    parse_xmltv_for_channels(
      entity_xml, {"icirdi.ca": "ICIRDI.ca"}, now_timestamp=now_ts
    )

  doctype_xml = tmp_path / "doctype.xml"
  doctype_xml.write_text(
    '<?xml version="1.0"?><!DOCTYPE tv SYSTEM "xmltv.dtd"><tv>'
    '<programme start="20990101000000 +0000" stop="20990101010000 +0000" '
    'channel="icirdi.ca"><title>Clean DTD Show</title></programme></tv>',
    encoding="utf-8",
  )
  parsed_doc = parse_xmltv_for_channels(
    doctype_xml, {"icirdi.ca": "ICIRDI.ca"}, now_timestamp=now_ts
  )
  assert [p.title for p in parsed_doc["ICIRDI.ca"]] == ["Clean DTD Show"]

  # 4. Verify heap-optimized schedule reconciliation on 1,500 items + overlaps.
  bulk = [
    ProgramItem(
      id=str(i),
      channel_id="ICIRDI.ca",
      title=f"Show {i}",
      start_timestamp=now_ts + i * 1800,
      stop_timestamp=now_ts + i * 1800 + 1860,
    )
    for i in range(1500)
  ]
  reconciled = reconcile_non_overlapping_schedule(bulk)
  assert len(reconciled) == 1500
  assert all(
    a.stop_timestamp <= b.start_timestamp
    for a, b in zip(reconciled, reconciled[1:], strict=False)
  )


def test_unique_slot_epg_ids_and_xmltv_rich_tag_roundtrip(
  tmp_path: Path,
) -> None:
  """Verify Gracenote duplicate disambiguation and rich XMLTV metadata tags."""
  from bellhop.common.export_bundle import assign_unique_slot_epg_ids

  assigned = assign_unique_slot_epg_ids(
    [
      (101, 101, "sd.58592"),
      (1108, 108, "sd.58592"),
      (1186, None, "sd.58592"),
    ]
  )
  assert assigned == {
    1108: "sd.58592",
    1186: "sd.58592.1186",
    101: "sd.58592.101",
  }

  now_ts = 1_763_510_400
  xml_in = tmp_path / "rich.xml"
  xml_in.write_text(
    '<?xml version="1.0" encoding="UTF-8"?><tv>'
    '<programme start="20990101000000 +0000" stop="20990101010000 +0000" '
    'channel="sd.58592">'
    "<title>Championship Finals</title>"
    "<sub-title>Game 7</sub-title>"
    "<desc>Decisive finale.</desc>"
    "<date>2026-05-01</date>"
    "<category>Sports</category>"
    "<category>Hockey</category>"
    '<episode-num system="xmltv_ns">3.6.</episode-num>'
    "<rating><value>PG</value></rating>"
    "<new/>"
    "<live/>"
    "</programme></tv>",
    encoding="utf-8",
  )
  parsed = parse_xmltv_for_channels(
    xml_in,
    {"sd.58592": "sd.58592"},
    now_timestamp=now_ts,
  )
  item = parsed["sd.58592"][0]
  assert item.episode_num == "S04E07"
  assert item.air_date == "2026-05-01"
  assert item.rating == "PG"
  assert item.category == "Sports, Hockey"
  assert item.is_new is True
  assert item.is_live_airing is True

  db = EpgDatabase(tmp_path / "cache" / "epg.sqlite3")
  snap = _StubSnapshot(
    channels=(
      _StubChannel(
        chno=1108,
        name="RDS",
        callsign="RDS",
        epg_channel_id="sd.58592",
      ),
    )
  )
  db.replace_guide_schedules(
    snap=snap,
    programs_by_id={"sd.58592": [item]},
    fetched_at=float(now_ts),
  )
  xml_out = b"".join(db.iter_xmltv_chunks(snap)).decode("utf-8")
  assert '<episode-num system="onscreen">S04E07</episode-num>' in xml_out
  assert '<episode-num system="xmltv_ns">3.6.</episode-num>' in xml_out
  assert "<date>2026-05-01</date>" in xml_out
  assert "<rating><value>PG</value></rating>" in xml_out
  assert "<category>Sports</category>" in xml_out
  assert "<category>Hockey</category>" in xml_out
  assert "<new/>" in xml_out
  assert "<live/>" in xml_out

  # Verify SQLite v4 removes `lineup_channels` and `idx_guide_cid_start`
  # handles single-channel and window scans without `SCAN` or `TEMP B-TREE`.
  assert EPG_DB_SCHEMA_VERSION == 4
  with contextlib.closing(sqlite3.connect(db.db_path)) as raw_conn:
    tables = {
      str(r[0])
      for r in raw_conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'"
      ).fetchall()
    }
    assert "lineup_channels" not in tables
    chan_plan = " ".join(
      str(r[3])
      for r in raw_conn.execute(
        """
        EXPLAIN QUERY PLAN
        SELECT program_uid, title, sub_title, description,
               category, start_ts, stop_ts, episode_num, air_date, rating,
               is_new, is_live
        FROM guide_airings
        WHERE channel_id = ? AND (stop_ts = 0 OR stop_ts > ?)
        ORDER BY start_ts ASC
        LIMIT ?
        """,
        ("58592", 0, 120),
      ).fetchall()
    )
    win_plan = " ".join(
      str(r[3])
      for r in raw_conn.execute(
        """
        EXPLAIN QUERY PLAN
        SELECT channel_id, program_uid, title, sub_title, description,
               category, start_ts, stop_ts, episode_num, air_date, rating,
               is_new, is_live
        FROM guide_airings
        WHERE channel_id IN (?, ?)
          AND (stop_ts = 0 OR stop_ts > ?)
          AND start_ts <= ?
        ORDER BY channel_id ASC, start_ts ASC
        """,
        ("58592", "58646", 0, now_ts + 7200),
      ).fetchall()
    )
  assert "idx_guide_cid_start" in chan_plan
  assert "SCAN " not in chan_plan
  assert "TEMP B-TREE" not in chan_plan
  assert (
    "idx_guide_cid_start" in win_plan
    or "sqlite_autoindex_guide_airings_1" in win_plan
  )
  assert "SCAN " not in win_plan
  assert "TEMP B-TREE" not in win_plan


def test_epg_db_migrates_v3_to_v4_preserving_sd_cache(tmp_path: Path) -> None:
  """Upgrade v3->v4 drops `lineup_channels` while preserving `sd_*` caches."""
  db_path = tmp_path / "cache" / "epg.sqlite3"
  db_path.parent.mkdir(parents=True, exist_ok=True)
  with contextlib.closing(sqlite3.connect(db_path)) as raw:
    raw.execute("CREATE TABLE sd_lineups (lineup_id TEXT PRIMARY KEY)")
    raw.execute(
      "CREATE TABLE sd_schedule_days ("
      "station_id TEXT, schedule_date TEXT, md5 TEXT, airings_json TEXT, "
      "PRIMARY KEY (station_id, schedule_date))"
    )
    raw.execute(
      "CREATE TABLE sd_programs ("
      "program_id TEXT PRIMARY KEY, md5 TEXT, title TEXT, sub_title TEXT, "
      "description TEXT, category TEXT, episode_num TEXT DEFAULT '', "
      "air_date TEXT DEFAULT '', rating TEXT DEFAULT '', updated_at REAL)"
    )
    raw.execute(
      "INSERT INTO sd_schedule_days VALUES ('58592', '2026-11-28', 'm1', '[]')"
    )
    raw.execute(
      "INSERT INTO sd_programs (program_id, md5, title, sub_title, "
      "description, category, updated_at) "
      "VALUES ('EP1', 'pm1', 'Keep Me', '', '', 'News', 100.0)"
    )
    raw.execute(
      "CREATE TABLE guide_airings (channel_key TEXT, start_ts INT, PRIMARY KEY (channel_key, start_ts))"
    )
    raw.execute(
      "CREATE TABLE lineup_channels (lineup_key TEXT, chno INT, PRIMARY KEY (lineup_key, chno))"
    )
    raw.execute("PRAGMA user_version = 3")
    raw.commit()

  db = EpgDatabase(db_path)
  db.ensure_initialized()
  assert db.get_sd_schedule_md5s(["58592"], ["2026-11-28"]) == {
    ("58592", "2026-11-28"): "m1"
  }
  assert db.load_sd_programs(["EP1"])["EP1"]["title"] == "Keep Me"
  with contextlib.closing(sqlite3.connect(db_path)) as raw:
    tables = {
      str(r[0])
      for r in raw.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'"
      ).fetchall()
    }
    cols = {str(r[1]) for r in raw.execute("PRAGMA table_info(guide_airings)")}
    ver = int(raw.execute("PRAGMA user_version").fetchone()[0])
  assert ver == 4
  assert "lineup_channels" not in tables
  assert "channel_id" in cols
  assert "channel_key" not in cols


def test_xmltv_export_scopes_sql_to_snapshot_and_strips_c0_controls(
  tmp_path: Path,
) -> None:
  """Verify `iter_xmltv_chunks` SQL scoping & C0 control stripping."""
  db = EpgDatabase(tmp_path / "cache" / "epg.sqlite3")
  now_ts = 1_764_000_000
  snap_full = _StubSnapshot(
    channels=(
      _StubChannel(
        chno=1101, name="RDI", callsign="RDI", epg_channel_id="RDI.ca"
      ),
      _StubChannel(
        chno=1108, name="RDS", callsign="RDS", epg_channel_id="RDS.ca"
      ),
    )
  )
  db.replace_guide_schedules(
    snap=snap_full,
    programs_by_id={
      "RDI.ca": [
        ProgramItem(
          id="p-rdi",
          channel_id="RDI.ca",
          title="Clean\x00 Title\x08",
          sub_title="Sub\x0b",
          description="Desc\x1f body",
          start_timestamp=now_ts - 60,
          stop_timestamp=now_ts + 1800,
        )
      ],
      "RDS.ca": [
        ProgramItem(
          id="p-rds",
          channel_id="RDS.ca",
          title="Other Lineup Sports",
          start_timestamp=now_ts - 60,
          stop_timestamp=now_ts + 1800,
        )
      ],
    },
    fetched_at=float(now_ts),
  )

  # Export scoped ONLY to RDI must omit RDS programs and remain valid XML 1.0.
  snap_only_rdi = _StubSnapshot(channels=(snap_full.channels[0],))
  xml_bytes = b"".join(db.iter_xmltv_chunks(snap_only_rdi))
  xml_str = xml_bytes.decode("utf-8")
  assert "Other Lineup Sports" not in xml_str
  assert (
    "\x00" not in xml_str and "\x08" not in xml_str and "\x1f" not in xml_str
  )
  root = ElementTree.fromstring(xml_str)
  progs = root.findall("programme")
  assert len(progs) == 1
  assert progs[0].findtext("title") == "Clean Title"
  assert progs[0].findtext("desc") == "Desc body"
  db.close()


def test_format_display_title_and_extract_sports_matchup() -> None:
  """Verify sports matchup promotion, clause cleanup, and non-sport guards."""
  # EN/FR/ES sports games promote matchup cleanly after colon
  assert (
    format_display_title(
      "Hockey LNH",
      "Oilers d'Edmonton c. Canadiens de Montréal",
      category="Hockey",
    )
    == "Hockey LNH: Oilers d'Edmonton c. Canadiens de Montréal"
  )
  assert (
    format_display_title(
      "NHL Hockey",
      "Toronto Maple Leafs at Minnesota Wild",
      category="Hockey",
    )
    == "NHL Hockey: Toronto Maple Leafs at Minnesota Wild"
  )
  assert (
    format_display_title(
      "Fútbol Americano NFL",
      "Pittsburgh Steelers vs. Jacksonville Jaguars",
      category="Football",
    )
    == "Fútbol Americano NFL: Pittsburgh Steelers vs. Jacksonville Jaguars"
  )
  assert (
    format_display_title(
      "Soccer",
      "Lyon contre Marseille",
      category="Soccer",
    )
    == "Soccer: Lyon contre Marseille"
  )
  assert (
    format_display_title(
      "Fútbol Copa",
      "América contra Chivas",
      category="Soccer",
    )
    == "Fútbol Copa: América contra Chivas"
  )

  # Strip verbose feed/event/round clauses while keeping hyphenated team names.
  assert (
    format_display_title(
      "NFL Football",
      "Monday Night Football with Peyton and Eli: Pittsburgh Steelers at Jacksonville Jaguars",
      category="Football",
    )
    == "NFL Football: Pittsburgh Steelers at Jacksonville Jaguars"
  )
  assert (
    format_display_title(
      "NHL Hockey",
      "Unobstructed Views: Tampa Bay Lightning at Pittsburgh Penguins",
      category="Hockey",
    )
    == "NHL Hockey: Tampa Bay Lightning at Pittsburgh Penguins"
  )
  assert (
    format_display_title(
      "2026 Dallas Open Tennis",
      "Final - Ben Shelton VS TaylorFritz",
      category="Tennis",
    )
    == "2026 Dallas Open Tennis: Ben Shelton VS TaylorFritz"
  )
  assert (
    format_display_title(
      "Cricket Highlights",
      "IL T20 2026: Knight Riders vs Capitals - 30th Match",
      category="Cricket",
    )
    == "Cricket Highlights: Knight Riders vs Capitals"
  )
  assert (
    format_display_title(
      "Cricket Highlights",
      "Afghanistan vs Bangladesh: Only Test, Day 5",
      category="Cricket",
    )
    == "Cricket Highlights: Afghanistan vs Bangladesh"
  )

  # Episodic / classic replays strip SxxExx + year/event clause prefix
  assert (
    format_display_title(
      "Raptors Game in an Hour",
      "S2026E79 · 2026: Toronto Raptors at Charlotte Hornets",
      category="Classic sport event, Basketball",
      episode_num="S2026E79",
    )
    == "Raptors Game in an Hour: Toronto Raptors at Charlotte Hornets"
  )
  assert (
    format_display_title(
      "90 in 30",
      "S2026E543 · Ligue 1 2026-27: Paris Saint-Germain vs. Paris FC",
      category="Classic sport event, Soccer",
      episode_num="S2026E543",
    )
    == "90 in 30: Paris Saint-Germain vs. Paris FC"
  )
  assert (
    format_display_title(
      "Dodgers Rewind",
      "S2026E11 · 2026: Dodgers @ Blue Jays",
      category="Baseball, Classic sport event",
      episode_num="S2026E11",
    )
    == "Dodgers Rewind: Dodgers @ Blue Jays"
  )
  assert (
    format_display_title(
      "College Football",
      "NCAA Division II Tournament: UNC-Pembroke at Ferris State",
      category="Playoff sports, Football",
    )
    == "College Football: UNC-Pembroke at Ferris State"
  )
  assert (
    format_display_title(
      "Iowa Football Classic",
      "S2026E05 · 2026; Nebraska at Iowa",
      category="Classic sport event, Football",
      episode_num="S2026E05",
    )
    == "Iowa Football Classic: Nebraska at Iowa"
  )

  # Placeholder guards: skip when BOTH sides are unknown, allow one-sided TBD
  assert (
    extract_sports_matchup(
      "IL T20 2026: TBC vs TBC - Qualifier 1",
      category="Cricket",
    )
    == ""
  )
  assert extract_sports_matchup("TBD at TBD", category="Football") == ""
  assert (
    format_display_title(
      "NFL Playoff",
      "Kansas City Chiefs vs. TBD",
      category="Football",
    )
    == "NFL Playoff: Kansas City Chiefs vs. TBD"
  )

  # Already-in-title idempotency and non-sports / excluded co-genre guards
  assert (
    format_display_title(
      "BKFC Fight Night - Pague vs. Richman",
      "Pague vs. Richman",
      category="Boxing",
    )
    == "BKFC Fight Night - Pague vs. Richman"
  )
  assert (
    format_display_title(
      "Midsomer Murders",
      "S11E01 · Shot at Dawn",
      category="Crime drama, Mystery",
      episode_num="S11E01",
    )
    == "Midsomer Murders"
  )
  assert (
    format_display_title(
      "Divorce Court",
      "S28E65 · Smith vs. Jones",
      category="Reality, Law",
      episode_num="S28E65",
    )
    == "Divorce Court"
  )
  assert (
    format_display_title(
      "This is Paris",
      "Ligue 1 2026-27: Toulouse vs. Paris Saint-Germain",
      category="Sports talk, Soccer, Documentary",
    )
    == "This is Paris"
  )
  assert (
    format_display_title(
      "PGA Tour Golf",
      "Grant Thornton Invitational, Final Round",
      category="Golf",
    )
    == "PGA Tour Golf"
  )


def test_epg_db_promotes_sports_matchup_titles_at_read_and_export(
  tmp_path: Path,
) -> None:
  """Verify SQLite keeps raw title while read/Xtream/XMLTV promote matchups."""
  db_path = tmp_path / "epg.sqlite3"
  db = EpgDatabase(db_path)
  now_ts = 1_800_000_000
  snap = _StubSnapshot(
    channels=(
      _StubChannel(
        chno=1108,
        name="RDS",
        callsign="RDS",
        epg_channel_id="RDS.ca",
        gracenote_station_id="92000108",
      ),
    )
  )
  cid = "92000108"
  db.replace_guide_schedules(
    snap=snap,
    programs_by_channel_id={
      cid: [
        ProgramItem(
          id="sp-1",
          channel_id="RDS.ca",
          title="Hockey LNH",
          sub_title="S2026E12 · LNH: Oilers d'Edmonton c. Canadiens de Montréal",
          description="Match en direct du Centre Bell.",
          category="Hockey",
          episode_num="S2026E12",
          start_timestamp=now_ts - 300,
          stop_timestamp=now_ts + 3300,
          is_live_airing=True,
        ),
        ProgramItem(
          id="talk-1",
          channel_id="RDS.ca",
          title="Chivas en Fox",
          sub_title="Guadalajara vs. Cruz Azul",
          description="Talk show preview.",
          category="Soccer, Talk",
          start_timestamp=now_ts + 3300,
          stop_timestamp=now_ts + 5400,
        ),
      ]
    },
    fetched_at=float(now_ts),
  )

  # Raw SQLite row retains unmutated title and sub_title
  with contextlib.closing(sqlite3.connect(db_path)) as raw_conn:
    raw_titles = [
      row[0]
      for row in raw_conn.execute(
        "SELECT title FROM guide_airings ORDER BY start_ts ASC"
      )
    ]
  assert raw_titles == ["Hockey LNH", "Chivas en Fox"]

  # Single-channel schedule query & window query both return display title
  sched = db.query_channel_schedule(cid, "RDS.ca", min_stop_ts=now_ts - 600)
  expected_hockey = "Hockey LNH: Oilers d'Edmonton c. Canadiens de Montréal"
  assert sched[0].title == expected_hockey
  assert sched[0].is_live_airing is True
  assert (
    sched[0].sub_title
    == "S2026E12 · LNH: Oilers d'Edmonton c. Canadiens de Montréal"
  )
  assert sched[1].title == "Chivas en Fox"

  win = db.query_channels_window(
    [cid], min_stop_ts=now_ts - 600, max_start_ts=now_ts + 7200
  )
  assert win[cid][0].title == expected_hockey
  assert win[cid][1].title == "Chivas en Fox"

  # Xtream short EPG encodes display title cleanly
  import base64

  xtream = db.query_xtream_epg_listings(
    channel_id=cid, epg_channel_id="RDS.ca", now_ts=now_ts
  )
  assert base64.b64decode(xtream[0]["title"]).decode("utf-8") == expected_hockey
  assert base64.b64decode(xtream[1]["title"]).decode("utf-8") == "Chivas en Fox"

  # XMLTV output emits display <title>, stripped <sub-title>, and <live/>
  xml_str = b"".join(db.iter_xmltv_chunks(snap)).decode("utf-8")
  root = ElementTree.fromstring(xml_str)
  progs = root.findall("programme")
  assert len(progs) == 2
  assert progs[0].findtext("title") == expected_hockey
  assert (
    progs[0].findtext("sub-title")
    == "LNH: Oilers d'Edmonton c. Canadiens de Montréal"
  )
  assert progs[0].find("live") is not None
  assert progs[1].findtext("title") == "Chivas en Fox"
  assert progs[1].findtext("sub-title") == "Guadalajara vs. Cruz Azul"
  db.close()

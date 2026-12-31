"""Tests for the Bellhop Web Guide & Live Player (`bellhop serve`)."""

from __future__ import annotations

import asyncio
import json
import logging
import stat
import time
import unittest.mock
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, suppress
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import aiohttp
import pytest
from aiohttp import web
from yarl import URL

from bellhop.common.account_activity import (
  ACCOUNT_ACTIVITY_FILENAME,
  AccountActivityStore,
)
from bellhop.common.accounts import (
  UserAccount,
  hash_web_password,
  is_pipeline_account,
  validate_logo_theme,
  validate_prefix_channel_numbers,
)
from bellhop.common.api_contracts import (
  AdminAccountCreateResponseDict,
  AdminAccountDeleteResponseDict,
  AdminAccountMutationResponseDict,
  AdminAccountResendInviteResponseDict,
  AdminAccountResetEmailResponseDict,
  AdminAccountRevealResponseDict,
  AdminAccountsListResponseDict,
  AdminValidateUpstreamResponseDict,
  ResetPasswordResponseDict,
  validate_typed_dict_payload,
)
from bellhop.common.http_utils import (
  DEFAULT_CLIENT_MAX_SIZE,
  open_upstream_url,
  start_site,
)
from bellhop.common.logging_utils import (
  AUDIT_LOGGER_NAME,
  MIN_LOG_TAIL_BYTES,
  LoggingConfig,
  setup_logging,
)
from bellhop.common.tuner_usage import TunerUsageTracker, tuner_key_for
from bellhop.config import load_config
from bellhop.epg.db import EpgDatabase
from bellhop.epg.refresh import (
  EpgRefreshConfig,
  EpgRefreshService,
  parse_xmltv_for_channels,
)
from bellhop.serve import UnifiedServeServer
from bellhop.web.auth import (
  SESSION_COOKIE_NAME,
  WebAuthConfig,
  WebAuthManager,
)
from bellhop.web.server import (
  WebGuideApp,
)
from bellhop.web.store import (
  LineupGuideStore,
  ProgramItem,
  reconcile_non_overlapping_schedule,
)
from bellhop.xtream.client import (
  make_upstream_tuner_fetcher,
  validate_upstream_credentials,
)
from tests.conftest import (
  TEST_PASSWORD_HASH,
  TEST_WEB_PASSWORD,
  await_until,
  make_mpegts_packet,
  make_test_account,
  write_minimal_xtream_export,
)
from tests.http_mock import MockHttpServer, new_test_session
from tests.test_password_reset import DummyEmailSender


def _make_auth(
  tmp_path: Path, filename: str = "session_secret.key"
) -> WebAuthManager:
  return WebAuthManager(
    WebAuthConfig(
      accounts=(
        make_test_account(
          account_id="admin",
          email="admin@example.com",
          web_password_hash=hash_web_password("secret"),
        ),
      ),
      secret_file=tmp_path / filename,
    )
  )


def _write_sample_xtream_dir(xt_dir: Path, _now_ts: int = 0) -> None:
  xt_dir.mkdir(parents=True, exist_ok=True)
  categories = [
    {
      "category_id": "1",
      "category_name": "Francophone - Généralistes",
      "parent_id": 0,
    },
    {"category_id": "2", "category_name": "Sports", "parent_id": 0},
  ]
  streams = [
    {
      "num": 1101,
      "name": "ICI Radio-Canada Télé (Montréal)",
      "stream_type": "live",
      "stream_id": 498715,
      "stream_icon": "https://raw.githubusercontent.com/tv-logo/tv-logos/main/countries/canada/ici-tele-ca.png",
      "epg_channel_id": "ICITeleMontreal.ca",
      "category_id": "1",
      "category_name": "Francophone - Généralistes",
      "callsign": "CBFT",
      "direct_source": "http://upstream.example/live/secret_u/secret_p/498715.ts",
      "guide": {
        "sd_chno": 101,
        "language": "fr",
        "quality_tier": "hd",
      },
    },
    {
      "num": 1401,
      "name": "TSN1",
      "stream_type": "live",
      "stream_id": 500101,
      "stream_icon": "https://raw.githubusercontent.com/tv-logo/tv-logos/main/countries/canada/tsn-1-ca.png",
      "epg_channel_id": "TSN1.ca",
      "category_id": "2",
      "category_name": "Sports",
      "callsign": "TSN1",
      "direct_source": "http://upstream.example/live/secret_u/secret_p/500101.ts",
      "guide": {
        "sd_chno": 401,
        "language": "en",
        "quality_tier": "fhd",
      },
    },
  ]
  missing_channels = [
    {
      "chno": 334,
      "channel_number": "334",
      "name": "Adult Swim",
      "callsign": "ADSM",
      "status": "failed_validation",
      "reason": "Stream validation failed: HTTP 503",
    },
    {
      "chno": 999,
      "channel_number": "999",
      "name": "Fireplace Channel",
      "callsign": "FIRE",
      "status": "unmatched",
      "reason": "No match in iptv-org database",
    },
  ]
  bundle = {
    "lineup_info": {
      "lineup_id": "CAN-BELLFIBE-MTL-X",
      "provider": "Bell Fibe TV",
      "market": "Montréal, QC",
      "postal_prefix": "H3B",
    },
    "server_info": {"timezone": "UTC"},
    "live_categories": categories,
    "live_streams": streams,
    "missing_channels": missing_channels,
  }

  (xt_dir / "bellhop_xtream_playlist.json").write_text(
    json.dumps(bundle), encoding="utf-8"
  )
  (xt_dir / "get_live_categories.json").write_text(
    json.dumps(categories), encoding="utf-8"
  )
  (xt_dir / "get_live_streams.json").write_text(
    json.dumps(streams), encoding="utf-8"
  )


@pytest.mark.asyncio
async def test_web_guide_api_filtering_search_and_stream_proxy(
  tmp_path: Path,
) -> None:
  now_ts = int(time.time())
  xt_dir = tmp_path / "output" / "xtream"
  _write_sample_xtream_dir(xt_dir, now_ts)

  ts_bytes = (bytes([0x47, 0x40, 0x00, 0x10]) + b"\xaa" * 184) * 20

  def mock_upstream(req: web.Request) -> web.Response:
    path = req.path
    if path.endswith("/498715.ts") or path.endswith("/500101.ts"):
      return web.Response(
        status=200, headers={"Content-Type": "video/mp2t"}, body=ts_bytes
      )
    if path.endswith("/498715.m3u8"):
      manifest = "#EXTM3U\n#EXT-X-VERSION:3\n#EXTINF:4.0,\nseg001.ts\n"
      return web.Response(
        status=200,
        headers={"Content-Type": "application/vnd.apple.mpegurl"},
        text=manifest,
      )
    if path.endswith("/seg001.ts"):
      return web.Response(
        status=200, headers={"Content-Type": "video/mp2t"}, body=ts_bytes
      )
    return web.Response(status=404)

  store = LineupGuideStore(xt_dir)
  ici_progs = [
    ProgramItem(
      id="1",
      channel_id="ICITeleMontreal.ca",
      title="Le Téléjournal",
      description="Bulletin de nouvelles national.",
      start_timestamp=now_ts - 900,
      stop_timestamp=now_ts + 900,
    ),
    ProgramItem(
      id="2",
      channel_id="ICITeleMontreal.ca",
      title="Tout le monde en parle",
      description="Talk-show avec Guy A. Lepage.",
      start_timestamp=now_ts + 900,
      stop_timestamp=now_ts + 4500,
    ),
  ]
  tsn_progs = [
    ProgramItem(
      id="3",
      channel_id="TSN1.ca",
      title="SportsCentre",
      description="Highlights from across the sports world.",
      start_timestamp=now_ts - 600,
      stop_timestamp=now_ts + 1200,
    ),
  ]
  refresher = EpgRefreshService(
    store,
    EpgRefreshConfig(enabled=False, cache_file=tmp_path / "epg.sqlite3"),
  )
  refresher.db.replace_guide_schedules(
    snap=store.get_snapshot(),
    programs_by_id={
      "ICITeleMontreal.ca": ici_progs,
      "TSN1.ca": tsn_progs,
    },
    fetched_at=float(now_ts),
    covered_channel_ids=frozenset({"icitelemontreal.ca", "tsn1.ca"}),
  )
  async with MockHttpServer(mock_upstream) as mock:
    app = WebGuideApp(
      store,
      auth=_make_auth(tmp_path),
      settle_sec=0.01,
      session_factory=mock.session_factory,
      epg_refresher=refresher,
    )
    await app.startup()
    runner, port = await start_site(app.build_app(), "127.0.0.1", 0)
    base_url = f"http://127.0.0.1:{port}"

    try:
      async with new_test_session(base_url, timeout=10.0) as client:
        async with client.post(
          "/api/auth/login",
          json={"email": "admin@example.com", "password": "secret"},
        ) as sign_in:
          assert sign_in.status == 200
          login_body = await sign_in.json()
          assert login_body["email"] == "admin@example.com"
          assert login_body["account_id"] == "admin"
        async with client.get("/api/auth/status") as st_resp:
          assert st_resp.status == 200
          st_body = await st_resp.json()
          assert st_body["authenticated"] is True
          assert st_body["email"] == "admin@example.com"
          assert st_body["account_id"] == "admin"
        # 1. Root index.html (including stateful query-param deep links) &
        #    assets
        async with client.get("/") as idx_resp:
          assert idx_resp.status == 200
          idx_text = await idx_resp.text()
          assert "player-overlay" in idx_text
          assert "fullscreen-btn" in idx_text
          assert "show-missing-btn" in idx_text
          assert "hide-empty-epg-btn" not in idx_text
          assert "data-lang=" not in idx_text
        async with client.get(
          "/?cat=all&missing=1&view=timeline&mode=hls&ch=1101"
        ) as deep_resp:
          assert deep_resp.status == 200
          assert "player-overlay" in await deep_resp.text()
        async with client.get("/static/app.js") as app_js_resp:
          assert app_js_resp.status == 200
          app_js_text = await app_js_resp.text()
          assert "readStateFromUrl" in app_js_text
          assert "syncUrlFromState" in app_js_text
          assert "showMissing" in app_js_text
        async with client.get("/static/vendor/mpegts.js") as r_mpegts:
          assert r_mpegts.status == 200
        async with client.get("/static/vendor/hls.min.js") as r_hls:
          assert r_hls.status == 200

        # 2. Health endpoint
        async with client.get("/api/health") as r_health:
          health = await r_health.json()
        assert health["channel_count"] == 2
        assert health["category_count"] == 2
        assert health["epg_program_count"] == 3

        # 3. Lineup endpoint: logos, live EPG progress, missing channels,
        #    credential redaction
        async with client.get("/api/lineup") as r_lu:
          lu = await r_lu.json()
        assert len(lu["channels"]) == 2
        assert lu["lineup"]["total_channels"] == 2
        assert [m["chno"] for m in lu["missing_channels"]] == [334, 999]
        raw_json = json.dumps(lu)
        assert (
          "secret_p" not in raw_json
        )  # upstream credentials stay server-side!
        ch_ici = lu["channels"][0]
        assert ch_ici["chno"] == 1101
        assert ch_ici["logo"].endswith("ici-tele-ca.png")
        assert ch_ici["now_playing"]["title"] == "Le Téléjournal"
        assert 40.0 <= ch_ici["now_playing"]["progress_pct"] <= 60.0
        assert ch_ici["up_next"]["title"] == "Tout le monde en parle"

        # Missing channels are non-streamable directly (`410` for
        # `failed_validation`, `404` for unmatched).
        async with client.get("/api/stream/334.ts") as missing_stream_resp:
          assert missing_stream_resp.status == 410
          assert missing_stream_resp.headers.get("X-Bellhop-Error") == (
            "stream_offline"
          )
        async with client.get("/api/stream/999.ts") as unmatched_stream_resp:
          assert unmatched_stream_resp.status == 404

        # 4. Category filter, search filter & empty-guide (`has_epg=1`) filter
        async with client.get("/api/lineup", params={"category": "2"}) as r_sp:
          sports_lu = await r_sp.json()
        assert [c["chno"] for c in sports_lu["channels"]] == [1401]

        async with client.get(
          "/api/lineup", params={"q": "radio-canada"}
        ) as r_q:
          search_lu = await r_q.json()
        assert [c["chno"] for c in search_lu["channels"]] == [1101]
        assert search_lu["missing_channels"] == []

        async with client.get("/api/lineup", params={"q": "adult"}) as r_miss_q:
          miss_q = await r_miss_q.json()
        assert miss_q["channels"] == []
        assert [m["chno"] for m in miss_q["missing_channels"]] == [334]

        # Remove TSN1.ca from SQLite EPG schedules and confirm `has_epg=1` hides
        # it
        refresher.db.replace_guide_schedules(
          snap=store.get_snapshot(),
          programs_by_id={"ICITeleMontreal.ca": ici_progs},
          fetched_at=float(now_ts),
          covered_channel_ids=frozenset({"icitelemontreal.ca"}),
        )
        refresher.hydrate_from_cache(now_ts=now_ts)
        async with client.get("/api/lineup") as r_all:
          all_lu = await r_all.json()
        assert [c["chno"] for c in all_lu["channels"]] == [1101, 1401]
        async with client.get("/api/lineup", params={"has_epg": "1"}) as r_epg:
          with_epg_lu = await r_epg.json()
        assert [c["chno"] for c in with_epg_lu["channels"]] == [1101]

        # 5. Per-channel EPG schedule endpoint
        async with client.get("/api/epg/1101") as r_epg_1101:
          epg_1101 = await r_epg_1101.json()
        assert len(epg_1101["programs"]) == 2

        # 6. MPEG-TS stream relay & tuner release
        async with client.get("/api/stream/1101.ts") as ts_resp:
          assert ts_resp.status == 200
          assert await ts_resp.read() == ts_bytes
        async with client.post("/api/tuner/release") as rel_resp:
          assert rel_resp.status == 200

        # 7. HLS manifest rewrite & segment relay (opaque asset tokens — zero
        #    upstream URLs/secrets)
        async with client.get("/api/hls/1101/index.m3u8") as hls_resp:
          assert hls_resp.status == 200
          hls_text = await hls_resp.text()
        assert "/api/hls/id-icitelemontreal.ca/asset?u=" in hls_text
        assert "secret_p" not in hls_text
        assert "upstream.example" not in hls_text
        seg_line = next(
          ln
          for ln in hls_text.splitlines()
          if ln.startswith("/api/hls/id-icitelemontreal.ca/asset")
        )
        async with client.get(seg_line) as seg_resp:
          assert seg_resp.status == 200
          assert await seg_resp.read() == ts_bytes

        # 8. Server hardening: no wildcard CORS on Web Guide routes, path
        #    traversal 403, 404, 413
        async with client.options("/api/lineup") as opt_resp:
          assert opt_resp.headers.get("Access-Control-Allow-Origin") is None

        async with client.get(
          URL(f"{base_url}/static/%2e%2e/pyproject.toml", encoded=True)
        ) as trav_resp:
          assert trav_resp.status == 403
          assert (await trav_resp.json())["error"] == "Forbidden"

        async with client.get("/does-not-exist") as nf_resp:
          assert nf_resp.status == 404
          assert "Not found" in (await nf_resp.json())["error"]

        oversized_body = b"x" * (DEFAULT_CLIENT_MAX_SIZE + 1024)
        async with client.post(
          "/api/auth/login",
          data=oversized_body,
          headers={"Content-Type": "application/json"},
        ) as big_resp:
          assert big_resp.status == 413
    finally:
      await runner.cleanup()
      await app.shutdown()


@pytest.mark.real_outputs
def test_store_reads_real_pipeline_outputs_if_present() -> None:
  real_xtream_dir = Path(__file__).resolve().parents[1] / "output" / "xtream"
  if not (real_xtream_dir / "get_live_streams.json").is_file():
    pytest.skip("Real pipeline outputs not generated in this environment")
  store = LineupGuideStore(real_xtream_dir)
  snap = store.get_snapshot()
  assert len(snap.channels) >= 250
  assert len(snap.categories) >= 15


@pytest.mark.asyncio
async def test_tuner_release_scoped_by_client_id_prevents_reload_race() -> None:
  from bellhop.web.server import TunerSessionManager

  mgr = TunerSessionManager(settle_sec=0.0)
  session = await mgr.preempt_and_acquire(
    chno=1108,
    channel_name="RDS",
    mode="mpegts",
    client_id="new-tab",
  )
  # A delayed pagehide beacon from the previous page must NOT kill the reloaded
  # page's session
  assert await mgr.release_all(client_id="old-tab") is False
  assert not session.cancel_event.is_set()
  assert mgr.active_info is not None and mgr.active_info["chno"] == 1108

  # Closing from the owning tab (or unscoped release) DOES cancel the active
  # session
  async def _finish() -> None:
    await session.cancel_event.wait()
    await mgr.mark_closed(session)

  watcher = asyncio.create_task(_finish())
  assert await mgr.release_all(client_id="new-tab") is True
  await watcher
  assert mgr.active_info is None


@pytest.mark.asyncio
async def test_web_app_dynamic_passthrough_epg_and_persistent_cache(
  tmp_path: Path,
) -> None:
  from datetime import datetime, timezone

  now_ts = int(time.time())
  xt_dir = tmp_path / "output" / "xtream"
  _write_sample_xtream_dir(xt_dir, now_ts - 43200)
  bundle_path = xt_dir / "bellhop_xtream_playlist.json"
  bundle_data = json.loads(bundle_path.read_text(encoding="utf-8"))
  bundle_data["server_info"]["xmltv_url"] = (
    "http://panel.example/xmltv.php?username=epg_u&password=super_secret_epg_pw"
  )
  bundle_path.write_text(json.dumps(bundle_data), encoding="utf-8")

  def _fmt_xmltv(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime(
      "%Y%m%d%H%M%S +0000"
    )

  fetch_count = 0

  def mock_epg_upstream(req: web.Request) -> web.Response:
    nonlocal fetch_count
    fetch_count += 1
    assert req.path.endswith("/xmltv.php")
    assert req.query.get("username") == "epg_u"
    assert req.query.get("password") == "super_secret_epg_pw"
    title_now = (
      "Direct Live News" if fetch_count == 1 else "Updated Live Special"
    )
    xml = (
      '<?xml version="1.0" encoding="UTF-8"?>\n'
      "<tv>\n"
      f'  <programme start="{_fmt_xmltv(now_ts - 600)}" stop="{_fmt_xmltv(now_ts + 3000)}" channel="ICITeleMontreal.ca">\n'
      f"    <title>{title_now}</title>\n"
      "    <desc>Short</desc>\n"
      "  </programme>\n"
      f'  <programme start="{_fmt_xmltv(now_ts - 600)}" stop="{_fmt_xmltv(now_ts + 3000)}" channel="ICITeleMontreal.ca">\n'
      f"    <title>{title_now}</title>\n"
      "    <desc>Much richer broadcast description from second feed.</desc>\n"
      "  </programme>\n"
      f'  <programme start="{_fmt_xmltv(now_ts + 3000)}" stop="{_fmt_xmltv(now_ts + 10800)}" channel="ICITeleMontreal.ca">\n'
      "    <title>Late Edition</title>\n"
      "  </programme>\n"
      "</tv>\n"
    )
    return web.Response(status=200, content_type="application/xml", text=xml)

  store = LineupGuideStore(xt_dir)
  cache_file = tmp_path / "cache" / "epg.sqlite3"
  assert (
    EpgDatabase(cache_file).coverage_stats(now_ts=now_ts).active_programs == 0
  )
  async with MockHttpServer(mock_epg_upstream) as mock:
    refresher = EpgRefreshService(
      store,
      EpgRefreshConfig(
        enabled=True,
        refresh_hours=6.0,
        cache_file=cache_file,
        check_interval_sec=60.0,
      ),
      session_factory=mock.session_factory,
    )

    app = WebGuideApp(
      store,
      auth=_make_auth(tmp_path),
      settle_sec=0.01,
      epg_refresher=refresher,
    )
    await app.startup()
    runner, port = await start_site(app.build_app(), "127.0.0.1", 0)
    base_url = f"http://127.0.0.1:{port}"

    try:
      async with new_test_session(base_url, timeout=10.0) as client:
        async with client.post(
          "/api/auth/login",
          json={"email": "admin@example.com", "password": "secret"},
        ) as sign_in:
          assert sign_in.status == 200
          login_body = await sign_in.json()
          assert login_body["email"] == "admin@example.com"
          assert login_body["account_id"] == "admin"
        async with client.get("/api/auth/status") as st_resp:
          assert st_resp.status == 200
          st_body = await st_resp.json()
          assert st_body["authenticated"] is True
          assert st_body["email"] == "admin@example.com"
          assert st_body["account_id"] == "admin"
        health: dict[str, object] = {}

        async def _initial_epg_ready() -> bool:
          nonlocal health
          async with client.get("/api/health") as r_h:
            health = await r_h.json()
          epg_st = health.get("epg_status")
          active_cnt = health.get("epg_active_program_count")
          return bool(
            isinstance(epg_st, dict)
            and epg_st.get("state") == "ok"
            and isinstance(active_cnt, int)
            and active_cnt > 0
          )

        await await_until(
          _initial_epg_ready, description="WebGuideApp initial EPG refresh"
        )

        assert fetch_count == 1
        assert cache_file.is_file()
        # bellhop-web keeps output/xtream/ read-only and stores its own SQLite
        # EPG database
        assert not (xt_dir / "get_epg.json").exists()
        assert b"super_secret_epg_pw" not in cache_file.read_bytes()
        assert "super_secret_epg_pw" not in json.dumps(health)

        # Temp raw XML file was cleaned up immediately after parsing
        assert list(cache_file.parent.glob("xmltv_fetch_*.xml")) == []

        # Lineup serves deduplicated live & upcoming programs automatically
        async with client.get("/api/lineup") as r_lu:
          lu = await r_lu.json()
        assert "super_secret_epg_pw" not in json.dumps(lu)
        ch_ici = next(c for c in lu["channels"] if c["chno"] == 1101)
        assert ch_ici["now_playing"]["title"] == "Direct Live News"
        assert (
          "richer broadcast description" in ch_ici["now_playing"]["description"]
        )
        assert ch_ici["up_next"]["title"] == "Late Edition"

        # Manual POST /api/epg/refresh forces a fresh upstream fetch
        async with client.post("/api/epg/refresh") as ref_resp:
          assert ref_resp.status == 200
          assert (await ref_resp.json())["refreshed"] is True
        assert fetch_count == 2

        async with client.get("/api/lineup") as r_lu2:
          lu2 = await r_lu2.json()
        ch_ici2 = next(c for c in lu2["channels"] if c["chno"] == 1101)
        assert ch_ici2["now_playing"]["title"] == "Updated Live Special"
    finally:
      await runner.cleanup()
      await app.shutdown()

    # Simulate restart: fresh store + refresher hydrate from bellhop-web's cache
    # with 0 network calls
    store_restarted = LineupGuideStore(xt_dir)
    refresher_restarted = EpgRefreshService(
      store_restarted,
      EpgRefreshConfig(
        enabled=True,
        refresh_hours=6.0,
        cache_file=cache_file,
        check_interval_sec=60.0,
      ),
      session_factory=mock.session_factory,
    )
    loaded_count = refresher_restarted.hydrate_from_cache()
    assert loaded_count == 2
    needs, reason = refresher_restarted.needs_refresh()
    assert needs is False
    assert reason == "fresh"
    assert fetch_count == 2  # no redundant fetch after restart!

    # Simulate restart after time advances: mix of stale + fresh entries evicts
    # stale from SQLite
    import contextlib
    import sqlite3

    with contextlib.closing(sqlite3.connect(cache_file)) as raw_conn:
      raw_conn.execute(
        """
        INSERT INTO guide_airings (
          channel_id, start_ts, stop_ts, program_uid, title, sub_title, description, category, source
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
          "id-icitelemontreal.ca",
          now_ts - 20000,
          now_ts - 15000,
          "old-1",
          "Yesterday's News",
          "",
          "",
          "",
          "xmltv",
        ),
      )
      raw_conn.commit()

    store_pruned = LineupGuideStore(xt_dir)
    refresher_pruned = EpgRefreshService(
      store_pruned,
      EpgRefreshConfig(enabled=True, refresh_hours=6.0, cache_file=cache_file),
      session_factory=mock.session_factory,
    )
    assert refresher_pruned.hydrate_from_cache(now_ts=now_ts) == 2
    assert refresher_pruned.db.coverage_stats(now_ts=now_ts).total_programs == 2
    assert all(
      p.title != "Yesterday's News"
      for p in refresher_pruned.db.query_channel_schedule(
        "id-icitelemontreal.ca", "ICITeleMontreal.ca"
      )
    )

    # Simulate restart when ALL cached entries are stale: evicts cache file &
    # schedules fresh fetch
    store_expired = LineupGuideStore(xt_dir)
    refresher_expired = EpgRefreshService(
      store_expired,
      EpgRefreshConfig(enabled=True, refresh_hours=6.0, cache_file=cache_file),
      session_factory=mock.session_factory,
    )
    assert refresher_expired.hydrate_from_cache(now_ts=now_ts + 50000) == 0
    assert not cache_file.exists()
    needs_after_evict, reason_after_evict = refresher_expired.needs_refresh(
      now_ts=now_ts + 50000
    )
    assert needs_after_evict is True
    assert reason_after_evict == "no_active_programs"


def test_store_xtream_json_and_gzip_xmltv_fallbacks(tmp_path: Path) -> None:
  import gzip
  from datetime import datetime, timezone

  # Single-stream bundle + gzipped XMLTV fallback in LineupGuideStore
  xtream_dir = tmp_path / "output" / "xtream"
  xtream_dir.mkdir(parents=True)
  (xtream_dir / "bellhop_xtream_playlist.json").write_text(
    json.dumps(
      {
        "lineup_info": {"lineup_id": "TEST", "provider": "Bell Fibe TV"},
        "server_info": {
          "timezone": "UTC",
          "xmltv_url": "http://panel.example/xmltv.php?username=u&password=p",
        },
        "live_categories": [
          {"category_id": "1", "category_name": "Sports", "parent_id": 0}
        ],
        "live_streams": [
          {
            "num": 1108,
            "name": "RDS",
            "stream_type": "live",
            "stream_id": 410108,
            "epg_channel_id": "RDS.ca",
            "category_id": "1",
            "category_name": "Sports",
            "direct_source": "http://panel.example/live/u/p/410108.ts",
          }
        ],
      }
    ),
    encoding="utf-8",
  )

  now_ts = int(time.time())
  start_str = datetime.fromtimestamp(now_ts - 600, tz=timezone.utc).strftime(
    "%Y%m%d%H%M%S +0000"
  )
  stop_str = datetime.fromtimestamp(now_ts + 1800, tz=timezone.utc).strftime(
    "%Y%m%d%H%M%S +0000"
  )
  gz_xml = tmp_path / "guide.xml.gz"
  gz_xml.write_bytes(
    gzip.compress(
      f'<?xml version="1.0"?><tv>'
      f'<programme start="{start_str}" stop="{stop_str}" channel="RDS.ca">'
      f"<title>Hockey Canadien</title></programme></tv>".encode()
    )
  )

  store = LineupGuideStore(xtream_dir)
  snap = store.get_snapshot()
  assert (
    snap.xmltv_url == "http://panel.example/xmltv.php?username=u&password=p"
  )
  assert len(snap.channels) == 1
  assert snap.channels[0].chno == 1108
  assert snap.channels[0].category_name == "Sports"
  parsed = parse_xmltv_for_channels(
    gz_xml, snap.build_epg_channel_lookup(), now_timestamp=now_ts
  )
  assert parsed["RDS.ca"][0].title == "Hockey Canadien"


@pytest.mark.asyncio
async def test_public_logo_and_favicon_served_before_auth(
  tmp_path: Path,
) -> None:
  xt_dir = tmp_path / "output" / "xtream"
  _write_sample_xtream_dir(xt_dir, int(time.time()))

  auth = _make_auth(tmp_path)
  app = WebGuideApp(LineupGuideStore(xt_dir), auth=auth, settle_sec=0.01)
  await app.startup()
  runner, port = await start_site(app.build_app(), "127.0.0.1", 0)
  base = f"http://127.0.0.1:{port}"

  try:
    async with new_test_session(base) as client:
      # Unauthenticated /login renders centered Bellhop splash logo, favicons &
      # theme toggle
      async with client.get("/login", allow_redirects=False) as login_resp:
        assert login_resp.status == 200
        csp = login_resp.headers.get("Content-Security-Policy", "")
        assert "script-src 'self' blob:" in csp
        assert "script-src 'unsafe-inline'" not in csp
        assert login_resp.headers.get("X-Content-Type-Options") == "nosniff"
        login_text = await login_resp.text()
        assert "/static/bellhop-logo.svg" in login_text
        assert 'href="/favicon.ico"' in login_text
        assert "/static/prefs.js" in login_text
        assert "/static/login.js" in login_text
        assert 'href="/static/styles.css"' in login_text
        assert 'class="login-page"' in login_text
        assert "<script>" not in login_text
        assert "<style>" not in login_text
        assert 'id="theme-toggle-btn"' in login_text
        assert 'class="icon-sun"' in login_text
        assert 'class="icon-moon"' in login_text

      # Brand, favicon, shared stylesheet, prefs & login controller are public
      # before auth
      async with client.get("/static/styles.css") as pre_styles:
        assert pre_styles.status == 200
        assert "text/css" in pre_styles.headers["Content-Type"]
        assert "body.login-page" in await pre_styles.text()

      async with client.get("/static/login.js") as login_js:
        assert login_js.status == 200
        assert "javascript" in login_js.headers["Content-Type"]
        assert "/api/auth/login" in await login_js.text()

      async with client.get("/static/bellhop-logo.svg") as svg_resp:
        assert svg_resp.status == 200
        assert "image/svg+xml" in svg_resp.headers["Content-Type"]
        assert "<svg" in await svg_resp.text()

      async with client.get("/favicon.svg") as fav_svg:
        assert fav_svg.status == 200
        assert "image/svg+xml" in fav_svg.headers["Content-Type"]

      async with client.get("/favicon.ico") as fav_ico:
        assert fav_ico.status == 200
        assert (await fav_ico.read())[:4] == b"\x00\x00\x01\x00"

      async with client.get("/static/prefs.js") as prefs_js:
        assert prefs_js.status == 200
        assert "javascript" in prefs_js.headers["Content-Type"]
        assert "bellhop.settings" in await prefs_js.text()

      # Private app JS modules remain protected behind auth
      for protected_js in ("/static/app.js", "/static/guide_logic.js"):
        async with client.get(protected_js, allow_redirects=False) as r_app:
          assert r_app.status == 401

      # Authenticated index.html renders upper-left logo, favicons, prefs.js &
      # theme toggle
      async with client.post(
        "/api/auth/login",
        json={"email": "admin@example.com", "password": "secret"},
      ) as sign_in:
        assert sign_in.status == 200
      async with client.get("/") as index_resp:
        assert index_resp.status == 200
        index_text = await index_resp.text()
        assert 'class="brand-logo"' in index_text
        assert "/static/bellhop-logo.svg" in index_text
        assert 'href="/favicon.ico"' in index_text
        assert "/static/prefs.js" in index_text
        assert 'type="module" src="/static/app.js"' in index_text
        assert 'id="theme-toggle-btn"' in index_text
        assert 'data-view="cards"' in index_text
        assert ">Cards</button>" in index_text
        assert ">Timeline</button>" in index_text

      async with client.get("/static/styles.css") as styles_resp:
        assert styles_resp.status == 200
        styles_text = await styles_resp.text()
        assert ':root[data-theme="light"]' in styles_text
        assert "--tl-col-width: 255px;" in styles_text
        assert ".cat-count.is-matched" in styles_text
        assert ".cat-count.is-empty" in styles_text
        assert ".timeline-body" in styles_text

      js_modules: list[str] = []
      for mod_name in (
        "app.js",
        "guide_logic.js",
        "render.js",
        "player.js",
        "admin.js",
        "settings.js",
      ):
        async with client.get(f"/static/{mod_name}") as mod_resp:
          assert mod_resp.status == 200
          js_modules.append(await mod_resp.text())
      combined_js = "\n".join(js_modules)
      assert "&#39;" in combined_js
      assert "onerror=" not in combined_js
      assert "data-logo-fallback" in combined_js
      assert "updateLiveProgressInPlace" in combined_js
  finally:
    await runner.cleanup()
    await app.shutdown()


def test_wcag_aa_contrast_landmarks_and_keyboard_a11y_contracts() -> None:
  import re

  static_dir = (
    Path(__file__).resolve().parents[1] / "src" / "bellhop" / "web" / "static"
  )
  index_html = (static_dir / "index.html").read_text(encoding="utf-8")
  styles_css = (static_dir / "styles.css").read_text(encoding="utf-8")
  compiled_js = "\n".join(
    (static_dir / name).read_text(encoding="utf-8")
    for name in (
      "app.js",
      "guide_logic.js",
      "render.js",
      "player.js",
      "admin.js",
      "settings.js",
    )
  )

  # 1. Landmarks, live regions, dialog labels, and tablist roles in index.html
  assert (
    'id="guide-main" class="guide-main" aria-label="TV Guide"' in index_html
  )
  assert (
    'id="cards-view" class="cards-sections" aria-label="Channel cards"'
    in index_html
  )
  assert (
    'id="timeline-view" class="timeline-wrapper" aria-label="Program timeline"'
    in index_html
  )
  assert (
    'id="player-overlay"' in index_html
    and 'aria-labelledby="player-name"' in index_html
    and 'id="player-program-body"' in index_html
  )
  assert (
    'id="program-overlay"' in index_html
    and 'aria-labelledby="program-modal-title"' in index_html
  )
  assert (
    'id="channel-counter" class="meta-text" aria-live="polite"' in index_html
  )
  assert (
    'id="settings-overlay"' in index_html
    and 'aria-labelledby="settings-title"' in index_html
  )
  assert (
    'id="settings-tabs"' in index_html
    and 'role="tablist"' in index_html
    and 'data-settings-tab="password"' in index_html
  )
  assert (
    'id="settings-status" class="settings-status" role="status"' in index_html
  )
  assert 'aria-label="Close player"' in index_html
  assert 'aria-label="Close program details"' in index_html
  assert 'aria-label="Close account drawer"' in index_html

  # 2. Focus trap, focus restore & Timeline keyboard navigation in compiled JS
  assert "trapFocusInContainer" in compiled_js
  assert "restoreFocus" in compiled_js
  assert "ArrowRight" in compiled_js and "ArrowLeft" in compiled_js
  assert "--tl-col-width" in compiled_js
  assert ".tl-ch-cell:focus-visible" in styles_css
  assert ".settings-tab:focus-visible" in styles_css
  assert ".log-stream-pill:focus-visible" in styles_css

  # 3. WCAG 2.1 AA contrast >= 4.5:1 for muted/empty category text in both
  #    themes
  def _hex_to_rgb(hex_str: str) -> tuple[int, int, int]:
    h = hex_str.strip().lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))

  def _rel_lum(rgb: tuple[int, int, int]) -> float:
    def _chan(c: int) -> float:
      v = c / 255.0
      return v / 12.92 if v <= 0.04045 else float(((v + 0.055) / 1.055) ** 2.4)

    return (
      0.2126 * _chan(rgb[0]) + 0.7152 * _chan(rgb[1]) + 0.0722 * _chan(rgb[2])
    )

  def _contrast(fg_hex: str, bg_hex: str) -> float:
    l1, l2 = sorted(
      (_rel_lum(_hex_to_rgb(fg_hex)), _rel_lum(_hex_to_rgb(bg_hex))),
      reverse=True,
    )
    return (l1 + 0.05) / (l2 + 0.05)

  dark_block, light_block = styles_css.split(':root[data-theme="light"]', 1)

  def _var(block: str, name: str) -> str:
    m = re.search(rf"{re.escape(name)}:\s*(#[0-9a-fA-F]{{6}})", block)
    assert m is not None, f"Missing hex token {name}"
    return m.group(1)

  dark_bg = _var(dark_block, "--bg-surface")
  for tok in (
    "--cat-count-empty-text",
    "--cat-item-empty-text",
    "--cat-active-empty-text",
    "--text-secondary",
  ):
    ratio = _contrast(_var(dark_block, tok), dark_bg)
    assert ratio >= 4.5, f"Dark {tok} contrast {ratio:.2f} < 4.5"

  light_bg = _var(light_block, "--bg-surface")
  for tok in (
    "--cat-count-empty-text",
    "--cat-item-empty-text",
    "--cat-active-empty-text",
    "--text-secondary",
  ):
    ratio = _contrast(_var(light_block, tok), light_bg)
    assert ratio >= 4.5, f"Light {tok} contrast {ratio:.2f} < 4.5"

  # 4. Mobile stacked player EPG layout prevents description overlap and wraps
  #    long unbroken words cleanly.
  desc_match = re.search(
    r"^\.program-desc-full\s*\{([^}]*)\}", styles_css, flags=re.MULTILINE
  )
  assert desc_match is not None
  assert "overflow-wrap: break-word;" in desc_match.group(1)

  media_900_block = styles_css.split("@media (max-width: 900px)", 1)[1].split(
    "@media (max-width: 768px)", 1
  )[0]
  epg_panel_match = re.search(
    r"\.player-epg-panel\s*\{([^}]*)\}", media_900_block
  )
  assert epg_panel_match is not None
  assert "display: flex;" in epg_panel_match.group(1)
  assert "flex-direction: column;" in epg_panel_match.group(1)

  cols_match = re.search(
    r"\.player-now-col,\s*\.player-upcoming-col\s*\{([^}]*)\}",
    media_900_block,
  )
  assert cols_match is not None
  assert "flex: 0 0 auto;" in cols_match.group(1)
  assert "min-height: auto;" in cols_match.group(1)


@pytest.mark.asyncio
async def test_hot_reload_bumps_lineup_updated_at_and_refetches_epg_on_lineup_change(
  tmp_path: Path,
  caplog: pytest.LogCaptureFixture,
) -> None:
  """Verify `/api/health` exposes `lineup_updated_at` and auto-fetches."""
  import logging
  from datetime import datetime, timezone

  caplog.set_level(logging.INFO, logger="bellhop.web.store")

  now_ts = int(time.time())
  xt_dir = tmp_path / "output" / "xtream"
  _write_sample_xtream_dir(xt_dir, now_ts - 43200)
  bundle_path = xt_dir / "bellhop_xtream_playlist.json"
  bundle_data = json.loads(bundle_path.read_text(encoding="utf-8"))
  bundle_data["server_info"]["xmltv_url"] = (
    "http://panel.example/xmltv.php?username=epg_u&password=pw"
  )
  bundle_path.write_text(json.dumps(bundle_data), encoding="utf-8")

  def _fmt_xmltv(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime(
      "%Y%m%d%H%M%S +0000"
    )

  xmltv_fetches = 0

  def mock_epg_upstream(_req: web.Request) -> web.Response:
    nonlocal xmltv_fetches
    xmltv_fetches += 1
    xml = (
      '<?xml version="1.0" encoding="UTF-8"?>\n'
      "<tv>\n"
      f'  <programme start="{_fmt_xmltv(now_ts - 600)}" stop="{_fmt_xmltv(now_ts + 14400)}" channel="ICITeleMontreal.ca">\n'
      "    <title>Téléjournal</title>\n"
      "  </programme>\n"
      f'  <programme start="{_fmt_xmltv(now_ts - 600)}" stop="{_fmt_xmltv(now_ts + 14400)}" channel="ASN.ca">\n'
      "    <title>Atlantic Live At 5</title>\n"
      "  </programme>\n"
      "</tv>\n"
    )
    return web.Response(status=200, content_type="application/xml", text=xml)

  store = LineupGuideStore(xt_dir)
  cache_file = tmp_path / "cache" / "epg.sqlite3"
  async with MockHttpServer(mock_epg_upstream) as mock:
    refresher = EpgRefreshService(
      store,
      EpgRefreshConfig(
        enabled=True,
        refresh_hours=6.0,
        cache_file=cache_file,
        check_interval_sec=0.04,
        min_retry_sec=0.01,
      ),
      session_factory=mock.session_factory,
    )
    app = WebGuideApp(
      store,
      auth=_make_auth(tmp_path),
      settle_sec=0.01,
      epg_refresher=refresher,
    )
    await app.startup()
    runner, port = await start_site(app.build_app(), "127.0.0.1", 0)
    base_url = f"http://127.0.0.1:{port}"
    try:
      async with new_test_session(base_url, timeout=10.0) as client:
        async with client.post(
          "/api/auth/login",
          json={"email": "admin@example.com", "password": "secret"},
        ) as sign_in:
          assert sign_in.status == 200
          login_body = await sign_in.json()
          assert login_body["email"] == "admin@example.com"
          assert login_body["account_id"] == "admin"
        async with client.get("/api/auth/status") as st_resp:
          assert st_resp.status == 200
          st_body = await st_resp.json()
          assert st_body["authenticated"] is True
          assert st_body["email"] == "admin@example.com"
          assert st_body["account_id"] == "admin"

        # 1. Wait for initial EPG fetch (only initial channels extracted; ASN.ca
        #    not yet in lineup)
        async def _first_xmltv_done() -> bool:
          async with client.get("/api/health") as r_h:
            h1 = await r_h.json()
          return bool(
            h1["epg_active_program_count"] > 0
            and not h1["epg_status"]["refreshing"]
          )

        await await_until(
          _first_xmltv_done, description="initial hot-reload XMLTV fetch"
        )
        assert xmltv_fetches == 1

        async with client.get("/api/lineup") as r_lu1:
          lu1 = await r_lu1.json()
        ts1 = lu1["lineup"]["lineup_updated_at"]
        assert isinstance(ts1, (int, float)) and ts1 > 0
        init_count = lu1["lineup"]["total_channels"]

        # 2. Repeated `/api/health` checks with no disk change keep
        #    `lineup_updated_at` identical
        async with client.get("/api/health") as r_h_idle:
          h_idle = await r_h_idle.json()
        assert h_idle["lineup_updated_at"] == ts1
        assert xmltv_fetches == 1

        # 3. Simulate `bellhop run` exporting a newly matched channel (`1258 A
        #    Atlantic`, `ASN.ca`)
        bundle_data["live_streams"].append(
          {
            "num": 1258,
            "name": "A Atlantic",
            "stream_id": 414114,
            "stream_icon": "",
            "epg_channel_id": "ASN.ca",
            "category_id": "1",
            "category_name": "Broadcast",
            "direct_source": "http://panel.example/live/u/p/414114.ts",
            "guide": {
              "callsign": "ASN-C",
              "language": "en",
              "quality_tier": "hd",
            },
          }
        )
        bundle_path.write_text(json.dumps(bundle_data), encoding="utf-8")

        # 4. `/api/health` immediately bumps `lineup_updated_at`, logs reload, &
        #    kicks off EPG refresh
        async with client.get("/api/health") as r_h2:
          h2 = await r_h2.json()
        assert h2["lineup_updated_at"] > ts1
        assert h2["channel_count"] == init_count + 1
        assert any(
          "Reloaded Web Guide lineup" in rec.message and "(+1)" in rec.message
          for rec in caplog.records
        )

        await await_until(
          lambda: (
            xmltv_fetches >= 2 and not refresher.status_dict()["refreshing"]
          ),
          description="post-reload XMLTV fetch",
        )
        assert xmltv_fetches == 2
        assert "lineup_changed" in refresher.status_dict()["last_reason"]

        # 5. Reloaded `/api/lineup` includes channel 1258 AND its newly fetched
        #    `ASN.ca` guide data!
        async with client.get("/api/lineup") as r_lu2:
          lu2 = await r_lu2.json()
        assert lu2["lineup"]["lineup_updated_at"] >= h2["lineup_updated_at"]
        ch_1258 = next(c for c in lu2["channels"] if c["chno"] == 1258)
        assert ch_1258["now_playing"] is not None
        assert ch_1258["now_playing"]["title"] == "Atlantic Live At 5"
    finally:
      await runner.cleanup()
      await app.shutdown()


def test_epg_priority_fallback_and_weighted_interval_deoverlapping(
  tmp_path: Path,
) -> None:
  """Verify EPG alias fallback, v1 cache invalidation, & DP de-overlap.

  Confirms cross-feed pooling is disabled during EPG resolution.
  """
  now_ts = 1_764_000_000
  xt_dir = tmp_path / "xtream"
  xt_dir.mkdir(parents=True, exist_ok=True)

  bundle = {
    "meta": {"lineup_id": "CAN-0000001-X", "provider": "Bell Fibe TV"},
    "categories": [{"category_id": "1", "category_name": "Movies (1306–1307)"}],
    "live_streams": [
      {
        "num": 1306,
        "name": "HBO",
        "stream_id": 1001,
        "epg_channel_id": "HBO.us",
        "category_id": "1",
        "category_name": "Movies (1306–1307)",
        "direct_source": "http://panel.example/live/u/p/1001.ts",
        "guide": {
          "callsign": "HBOCAN",
          "official_tvg_id": "Cinemax.us",
        },
      },
      {
        "num": 1307,
        "name": "Cinemax",
        "stream_id": 1002,
        "epg_channel_id": "Cinemax.us",
        "category_id": "1",
        "category_name": "Movies (1306–1307)",
        "direct_source": "http://panel.example/live/u/p/1002.ts",
        "guide": {
          "callsign": "MAX",
          "official_tvg_id": "Cinemax.us",
        },
      },
      {
        "num": 1510,
        "name": "BBC News",
        "stream_id": 1003,
        "epg_channel_id": "BBCWorld.ca",
        "category_id": "1",
        "category_name": "Movies (1306–1307)",
        "direct_source": "http://panel.example/live/u/p/1003.ts",
        "guide": {
          "callsign": "BBCW",
          "official_tvg_id": "BBCNews.uk",
        },
      },
    ],
  }
  (xt_dir / "bellhop_xtream_playlist.json").write_text(
    json.dumps(bundle), encoding="utf-8"
  )

  store = LineupGuideStore(xt_dir)
  snap = store.get_snapshot()
  lookup = snap.build_epg_channel_lookup()
  # Primary `Cinemax.us` on 1307 must NEVER be overwritten by 1306's secondary
  # alias
  assert lookup["hbo.us"] == "HBO.us"
  assert lookup["cinemax.us"] == "Cinemax.us"
  assert lookup["bbcnews.uk"] == "BBCWorld.ca"

  chains = snap.build_epg_candidate_chains()
  assert chains["HBO.us"] == ("hbo.us", "cinemax.us")
  assert chains["BBCWorld.ca"] == ("bbcworld.ca", "bbcnews.uk")

  def _fmt(ts: int) -> str:
    return time.strftime("%Y%m%d%H%M%S +0000", time.gmtime(ts))

  xml_path = tmp_path / "upstream.xml"
  xml_path.write_text(
    f"""<?xml version="1.0" encoding="UTF-8"?>
<tv>
  <programme start="{_fmt(now_ts)}" stop="{_fmt(now_ts + 3600)}" channel="HBO.us">
    <title>The Gilded Age</title>
  </programme>
  <programme start="{_fmt(now_ts + 3600)}" stop="{_fmt(now_ts + 7200)}" channel="HBO.us">
    <title>This Is Not a War Story</title>
  </programme>
  <programme start="{_fmt(now_ts + 900)}" stop="{_fmt(now_ts + 6300)}" channel="Cinemax.us">
    <title>Happy Death Day</title>
  </programme>
  <programme start="{_fmt(now_ts)}" stop="{_fmt(now_ts + 3600)}" channel="BBCNews.uk">
    <title>BBC News Now</title>
  </programme>
</tv>
""",
    encoding="utf-8",
  )

  parsed = parse_xmltv_for_channels(
    xml_path,
    lookup,
    candidate_chains=chains,
    now_timestamp=now_ts,
  )
  # 1306 (`HBO.us`) keeps ONLY `HBO.us` programmes — never interleaved with
  # `Cinemax.us`!
  assert [p.title for p in parsed["HBO.us"]] == [
    "The Gilded Age",
    "This Is Not a War Story",
  ]
  assert [p.title for p in parsed["Cinemax.us"]] == ["Happy Death Day"]
  # 1510 (`BBCWorld.ca`) has no primary XMLTV entries, so it cleanly falls back
  # to `BBCNews.uk`
  assert [p.title for p in parsed["BBCWorld.ca"]] == ["BBC News Now"]

  # Pre-fix `v1` EPG cache files on disk must be ignored so stale merged feeds
  # re-fetch cleanly
  v1_cache = tmp_path / "epg_cache.json"
  v1_cache.write_text(
    json.dumps(
      {
        "version": 1,
        "updated_at": float(now_ts),
        "xmltv_url": "http://panel.example/xmltv.php?username=u&password=p",
        "channels": {
          "HBO.us": [
            {
              "title": "Stale Merged Entry",
              "sub_title": "",
              "description": "",
              "category": "",
              "start": now_ts,
              "stop": now_ts + 3600,
            }
          ]
        },
      }
    ),
    encoding="utf-8",
  )
  refresher = EpgRefreshService(
    store,
    EpgRefreshConfig(enabled=True, cache_file=v1_cache),
  )
  assert refresher.hydrate_from_cache(now_ts=now_ts) == 0

  # Single-channel multi-grabber overlaps: shifted duplicates, <=5m bumper
  # overlap, & live sports preemption
  base = now_ts
  messy_items = [
    # Movie 1 ending 3m after Movie 2's grabber A start (`<=5m` boundary bumper)
    ProgramItem(
      id="1",
      channel_id="TSN3.ca",
      title="Early Morning Feature",
      start_timestamp=base,
      stop_timestamp=base + 5400,
    ),
    # Shifted duplicate pair from 2 grabbers (`+5220..+11340` vs
    # `+5400..+12600`)
    ProgramItem(
      id="2",
      channel_id="TSN3.ca",
      title="Morning Documentary",
      start_timestamp=base + 5220,
      stop_timestamp=base + 11340,
    ),
    ProgramItem(
      id="3",
      channel_id="TSN3.ca",
      title="Morning Documentary",
      description="Full synopsis from richer grabber.",
      start_timestamp=base + 5400,
      stop_timestamp=base + 12600,
    ),
    # Competing afternoon tracks: generic `SportsCentre` filler vs `SC` + `Live:
    # FIFA World Cup` preemption
    ProgramItem(
      id="4",
      channel_id="TSN3.ca",
      title="SportsCentre",
      start_timestamp=base + 12600,
      stop_timestamp=base + 16200,
    ),
    ProgramItem(
      id="5",
      channel_id="TSN3.ca",
      title="SportsCentre",
      start_timestamp=base + 16200,
      stop_timestamp=base + 19800,
    ),
    ProgramItem(
      id="6",
      channel_id="TSN3.ca",
      title="SC",
      start_timestamp=base + 12600,
      stop_timestamp=base + 13680,
    ),
    ProgramItem(
      id="7",
      channel_id="TSN3.ca",
      title="Live: 2026 FIFA U-17 World Cup",
      description="Quarterfinal live broadcast.",
      start_timestamp=base + 13680,
      stop_timestamp=base + 21600,
    ),
    ProgramItem(
      id="8",
      channel_id="TSN3.ca",
      title="SportsCentre",
      start_timestamp=base + 21600,
      stop_timestamp=base + 23400,
    ),
  ]
  clean = reconcile_non_overlapping_schedule(messy_items)
  assert [p.title for p in clean] == [
    "Early Morning Feature",
    "Morning Documentary",
    "SC",
    "Live: 2026 FIFA U-17 World Cup",
    "SportsCentre",
  ]
  assert clean[1].description == "Full synopsis from richer grabber."
  assert all(
    a.start_timestamp < a.stop_timestamp <= b.start_timestamp
    for a, b in zip(clean, clean[1:], strict=False)
  )

  # Identical timestamps & metadata prefer `is_live_airing=True` without prefix.
  live_winner = reconcile_non_overlapping_schedule(
    [
      ProgramItem(
        id="tape-1",
        channel_id="RDS.ca",
        title="NHL Hockey",
        start_timestamp=base,
        stop_timestamp=base + 3600,
        is_live_airing=False,
      ),
      ProgramItem(
        id="live-1",
        channel_id="RDS.ca",
        title="NHL Hockey",
        start_timestamp=base,
        stop_timestamp=base + 3600,
        is_live_airing=True,
      ),
    ]
  )
  assert len(live_winner) == 1
  assert live_winner[0].id == "live-1"


@pytest.mark.asyncio
async def test_hls_ssrf_defense_cross_tab_preemption_and_write_timeout(
  tmp_path: Path,
) -> None:
  """Verify HLS SSRF filtering, HLS/TS cross-tab isolation, & stall timeouts."""
  from aiohttp import web

  from bellhop.web.server import TunerSessionManager

  xt_dir = tmp_path / "output" / "xtream"
  _write_sample_xtream_dir(xt_dir, int(time.time()))
  ts_chunk = (bytes([0x47, 0x40, 0x00, 0x10]) + b"\xcc" * 184) * 16
  huge_chunk = (bytes([0x47, 0x40, 0x00, 0x10]) + b"\xaa" * 184) * 1400
  hls_mode = "ssrf_manifest"
  ts_connected = asyncio.Event()
  ts_closed = asyncio.Event()

  async def mock_upstream(req: web.Request) -> web.StreamResponse:
    path = req.path
    if path.endswith("/498715.m3u8"):
      if hls_mode == "redirect_loopback":
        return web.Response(
          status=302, headers={"Location": "http://127.0.0.1:9999/secret"}
        )
      manifest = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:3\n"
        '#EXT-X-KEY:METHOD=AES-128,URI="http://127.0.0.1:9999/key"\n'
        "http://127.0.0.1:9999/secret.ts\n"
        "http://169.254.169.254/latest/meta-data\n"
        "http://192.168.1.1/router.ts\n"
        "file:///etc/passwd\n"
        "seg001.ts\n"
      )
      return web.Response(
        status=200,
        headers={"Content-Type": "application/vnd.apple.mpegurl"},
        text=manifest,
      )
    if path.endswith("/seg001.ts"):
      return web.Response(
        status=200, headers={"Content-Type": "video/mp2t"}, body=ts_chunk
      )
    if path.endswith("/500101.ts"):
      ts_connected.set()
      resp = web.StreamResponse(
        status=200, headers={"Content-Type": "video/mp2t"}
      )
      await resp.prepare(req)
      try:
        for _ in range(300):
          await resp.write(huge_chunk)
          await asyncio.sleep(0.002)
      finally:
        ts_closed.set()
      return resp
    return web.Response(status=404)

  store = LineupGuideStore(xt_dir)
  async with MockHttpServer(mock_upstream) as mock:
    app = WebGuideApp(
      store,
      auth=_make_auth(tmp_path),
      settle_sec=0.01,
      write_timeout_sec=0.05,
      session_factory=mock.session_factory,
    )
    await app.startup()
    runner, port = await start_site(app.build_app(), "127.0.0.1", 0)
    base_url = f"http://127.0.0.1:{port}"
    try:
      async with new_test_session(base_url, timeout=10.0) as client:
        async with client.post(
          "/api/auth/login",
          json={"email": "admin@example.com", "password": "secret"},
        ) as sign_in:
          assert sign_in.status == 200
          login_body = await sign_in.json()
          assert login_body["email"] == "admin@example.com"
          assert login_body["account_id"] == "admin"
        async with client.get("/api/auth/status") as st_resp:
          assert st_resp.status == 200
          st_body = await st_resp.json()
          assert st_body["authenticated"] is True
          assert st_body["email"] == "admin@example.com"
          assert st_body["account_id"] == "admin"
          cookie_hdr = sign_in.headers["Set-Cookie"].split(";", 1)[0].strip()

        # 1. Manifest SSRF filtering strips all private/loopback/file lines.
        async with client.get(
          "/api/hls/1101/index.m3u8?t=1000&client=tab-a"
        ) as r_hls:
          assert r_hls.status == 200
          rewritten = await r_hls.text()
        assert "/api/hls/id-icitelemontreal.ca/asset?u=" in rewritten
        assert "?u=\n" not in rewritten and not rewritten.endswith("?u=")
        assert "127.0.0.1" not in rewritten
        assert "169.254.169.254" not in rewritten
        assert "192.168.1.1" not in rewritten
        assert "/etc/passwd" not in rewritten
        assert "EXT-X-KEY" not in rewritten
        asset_lines = [
          ln for ln in rewritten.splitlines() if ln.startswith("/api/hls/")
        ]
        assert len(asset_lines) == 1
        async with client.get(asset_lines[0]) as r_seg:
          assert r_seg.status == 200
          assert await r_seg.read() == ts_chunk

        # Active HLS session is tracked in `/api/health`.
        async with client.get("/api/health") as r_h1:
          h1 = await r_h1.json()
        assert h1["active_tuner"]["mode"] == "hls"
        assert h1["active_tuner"]["chno"] == 1101

        # 2. Tab B opens MPEG-TS on ch 1401, preempting Tab A's HLS session.
        async with client.get("/api/stream/1401.ts?client=tab-b") as r_ts:
          assert r_ts.status == 200
          first = await r_ts.content.readexactly(188)
          assert first[0] == 0x47

          # Stale Tab A poll receives 503 and MUST NOT kill Tab B's stream!
          async with client.get(
            "/api/hls/1101/index.m3u8?t=1000&client=tab-a"
          ) as r_stale:
            assert r_stale.status == 503
          second = await r_ts.content.readexactly(188)
          assert second[0] == 0x47
          async with client.get("/api/health") as r_h2:
            h2 = await r_h2.json()
          assert h2["active_tuner"]["mode"] == "mpegts"
          assert h2["active_tuner"]["chno"] == 1401

        await await_until(
          lambda: app.tuner_for("admin").active_info is None,
          description="TS tuner close",
        )

        # 3. `302` redirect to loopback returns 502 instead of fetching local.
        hls_mode = "redirect_loopback"
        async with client.get(
          "/api/hls/1101/index.m3u8?t=2000&client=tab-a"
        ) as r_ssrf:
          assert r_ssrf.status == 502

        # 4. Stalled client TCP reader hits `write_timeout_sec` and frees tuner.
        ts_connected.clear()
        ts_closed.clear()
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
          req_raw = (
            "GET /api/stream/1401.ts?client=stalled HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Cookie: {cookie_hdr}\r\n"
            "Connection: close\r\n\r\n"
          ).encode("ascii")
          writer.write(req_raw)
          await writer.drain()
          await asyncio.wait_for(ts_connected.wait(), timeout=2.0)
          # Read only headers, then pause reading so socket send buffer fills.
          while True:
            hdr_line = await asyncio.wait_for(reader.readline(), timeout=2.0)
            if hdr_line in (b"\r\n", b"\n", b""):
              break
          await await_until(
            lambda: app.tuner_for("admin").active_info is None,
            timeout_sec=5.0,
            description="write timeout releases tuner on stalled client",
          )
        finally:
          writer.close()
          await writer.wait_closed()
    finally:
      await runner.cleanup()
      await app.shutdown()

  # 5. Rapid-zap ticket superseding cancels queued intermediate requests early.
  mgr = TunerSessionManager(settle_sec=0.05)
  s0 = await mgr.preempt_and_acquire(
    chno=100, channel_name="C0", client_id="tab"
  )

  async def _delayed_close_s0() -> None:
    await s0.cancel_event.wait()
    await asyncio.sleep(0.02)
    await mgr.mark_closed(s0)

  closer = asyncio.create_task(_delayed_close_s0())
  t1 = asyncio.create_task(
    mgr.preempt_and_acquire(chno=101, channel_name="C1", client_id="tab")
  )
  await asyncio.sleep(0.005)
  t2 = asyncio.create_task(
    mgr.preempt_and_acquire(chno=102, channel_name="C2", client_id="tab")
  )
  t3 = asyncio.create_task(
    mgr.preempt_and_acquire(chno=103, channel_name="C3", client_id="tab")
  )
  s1, s2, s3 = await asyncio.gather(t1, t2, t3)
  await closer
  assert s1.cancel_event.is_set() and s1.session_id == 0
  assert s2.cancel_event.is_set() and s2.session_id == 0
  assert not s3.cancel_event.is_set() and s3.session_id > 0
  assert mgr.active_info is not None and mgr.active_info["chno"] == 103
  await mgr.mark_closed(s3)


@pytest.mark.asyncio
async def test_multi_account_concurrent_tuner_and_hls_asset_isolation(
  tmp_path: Path,
) -> None:
  """Verify two accounts get independent tuners, upstream creds, & HLS scope."""
  xt_dir = tmp_path / "output" / "xtream"
  xt_dir.mkdir(parents=True)
  (xt_dir / "bellhop_xtream_playlist.json").write_text(
    json.dumps(
      {
        "lineup_info": {"lineup_id": "TEST", "provider": "Bell Fibe TV"},
        "server_info": {"timezone": "UTC", "xmltv_url": ""},
        "live_categories": [
          {"category_id": "1", "category_name": "General", "parent_id": 0},
          {"category_id": "2", "category_name": "Sports", "parent_id": 0},
        ],
        "live_streams": [
          {
            "num": 1101,
            "name": "ICI",
            "stream_type": "live",
            "stream_id": 498715,
            "epg_channel_id": "CBFT.ca",
            "category_id": "1",
            "category_name": "General",
            "direct_source": "",
          },
          {
            "num": 1401,
            "name": "TSN1",
            "stream_type": "live",
            "stream_id": 500101,
            "epg_channel_id": "TSN1.ca",
            "category_id": "2",
            "category_name": "Sports",
            "direct_source": "",
          },
        ],
      }
    ),
    encoding="utf-8",
  )

  alice = make_test_account(
    account_id="alice",
    email="alice@example.com",
    web_password_hash=hash_web_password("alice_pw"),
    xtream_username="xtalice1",
    xtream_password="xtalicep",
    upstream_username="alice_up",
    upstream_password="pw1",
    pipeline=True,
  )
  bob = make_test_account(
    account_id="bob",
    email="bob@example.com",
    web_password_hash=hash_web_password("bob_pw"),
    xtream_username="xtbob001",
    xtream_password="xtbobpw1",
    upstream_username="bob_up",
    upstream_password="pw2",
    pipeline=False,
  )
  seen_paths: list[str] = []
  ts_chunk = bytes([0x47, 0x40, 0x00, 0x10]) + b"\xff" * 184
  alice_connected = asyncio.Event()
  release_alice = asyncio.Event()

  async def upstream_handler(request: web.Request) -> web.StreamResponse:
    seen_paths.append(request.path)
    if request.path.endswith("/498715.ts"):
      alice_connected.set()
      resp = web.StreamResponse(
        status=200, headers={"Content-Type": "video/mp2t"}
      )
      await resp.prepare(request)
      await resp.write(ts_chunk * 4)
      await asyncio.wait_for(release_alice.wait(), timeout=5.0)
      await resp.write_eof()
      return resp
    if request.path.endswith("/500101.ts"):
      return web.Response(
        status=200, headers={"Content-Type": "video/mp2t"}, body=ts_chunk * 4
      )
    if request.path.endswith("/498715.m3u8"):
      return web.Response(
        status=200,
        headers={"Content-Type": "application/vnd.apple.mpegurl"},
        text="#EXTM3U\n#EXTINF:2.0,\nseg0.ts\n",
      )
    if request.path.endswith("/seg0.ts"):
      return web.Response(
        status=200, headers={"Content-Type": "video/mp2t"}, body=ts_chunk
      )
    return web.Response(status=404)

  async with MockHttpServer(upstream_handler) as mock:
    auth = WebAuthManager(
      WebAuthConfig(
        accounts=(alice, bob),
        secret_file=tmp_path / "session_secret.key",
      )
    )
    app = WebGuideApp(
      LineupGuideStore(xt_dir),
      auth=auth,
      upstream_server_url=mock.base_url,
      settle_sec=0.0,
      session_factory=mock.session_factory,
    )
    await app.startup()
    runner, port = await start_site(app.build_app(), "127.0.0.1", 0)
    base_url = f"http://127.0.0.1:{port}"
    try:
      async with (
        new_test_session(base_url, timeout=10.0) as cli_alice,
        new_test_session(base_url, timeout=10.0) as cli_bob,
      ):
        async with cli_alice.post(
          "/api/auth/login",
          json={"email": "alice@example.com", "password": "alice_pw"},
        ) as r_la:
          assert r_la.status == 200
        async with cli_bob.post(
          "/api/auth/login",
          json={"email": "bob@example.com", "password": "bob_pw"},
        ) as r_lb:
          assert r_lb.status == 200

        # Alice opens MPEG-TS ch 1101; Bob opens ch 1401 concurrently.
        async with cli_alice.get("/api/stream/1101.ts?client=a1") as ts_alice:
          assert ts_alice.status == 200
          await asyncio.wait_for(alice_connected.wait(), timeout=2.0)
          alice_info_1 = app.tuner_for("alice").active_info
          assert alice_info_1 is not None
          assert alice_info_1["chno"] == 1101

          async with cli_bob.get("/api/stream/1401.ts?client=b1") as ts_bob:
            assert ts_bob.status == 200
            bob_bytes = await ts_bob.read()
            assert bob_bytes.startswith(b"\x47")
            # Alice's tuner remained undisturbed while Bob streamed
            alice_info_2 = app.tuner_for("alice").active_info
            assert alice_info_2 is not None
            assert alice_info_2["chno"] == 1101

          release_alice.set()
          alice_bytes = await ts_alice.read()
          assert alice_bytes.startswith(b"\x47")

        assert "/live/alice_up/pw1/498715.ts" in seen_paths
        assert "/live/bob_up/pw2/500101.ts" in seen_paths

        # Alice opens HLS and gets an opaque asset token scoped only to Alice
        async with cli_alice.get(
          "/api/hls/1101/index.m3u8?client=a-hls"
        ) as r_hls:
          assert r_hls.status == 200
          hls_text = await r_hls.text()
        asset_path = next(
          ln for ln in hls_text.splitlines() if ln.startswith("/api/hls/")
        )
        assert "/live/alice_up/pw1/498715.m3u8" in seen_paths

        async with cli_alice.get(asset_path) as alice_seg:
          assert alice_seg.status == 200
          assert await alice_seg.read() == ts_chunk

        # Bob replaying Alice's HLS asset token is rejected with 403
        async with cli_bob.get(asset_path) as bob_seg:
          assert bob_seg.status == 403
    finally:
      release_alice.set()
      await runner.cleanup()
      await app.shutdown()


@pytest.mark.asyncio
async def test_expired_hls_lease_and_active_lineup_chno_precedence(
  tmp_path: Path,
) -> None:
  """Verify expired HLS leases return 503 and active lineup `chno` wins."""
  from bellhop.common.export_bundle import (
    LineupBundleSpec,
    MultiExportBundleReader,
  )

  now_box = [1_764_000_000.0]
  xt_alpha = tmp_path / "xtream" / "alpha"
  xt_beta = tmp_path / "xtream" / "beta"
  xt_alpha.mkdir(parents=True)
  xt_beta.mkdir(parents=True)

  def _write_lu(path: Path, chno: int, cid: str, name: str, sid: int) -> None:
    (path / "bellhop_xtream_playlist.json").write_text(
      json.dumps(
        {
          "lineup_info": {"lineup_id": cid, "provider": name},
          "live_categories": [{"category_id": "1", "category_name": "Gen"}],
          "live_streams": [
            {
              "num": chno,
              "name": name,
              "stream_id": sid,
              "epg_channel_id": cid,
              "category_id": "1",
              "direct_source": f"http://127.0.0.1/live/u/p/{sid}.ts",
              "guide": {"channel_id": cid},
            }
          ],
        }
      ),
      encoding="utf-8",
    )

  _write_lu(xt_alpha, 105, "id-alpha-105", "Alpha 105", 5001)
  _write_lu(xt_beta, 105, "id-beta-105", "Beta 105", 5002)

  multi_reader = MultiExportBundleReader(
    specs_provider=lambda: (
      LineupBundleSpec(
        key="alpha",
        label="Alpha",
        lineup_id="LU-A",
        xtream_dir=xt_alpha,
        is_default=True,
      ),
      LineupBundleSpec(
        key="beta",
        label="Beta",
        lineup_id="LU-B",
        xtream_dir=xt_beta,
        is_default=False,
      ),
    ),
    default_xtream_dir=xt_alpha,
  )
  store = LineupGuideStore(xt_alpha, multi_reader=multi_reader)

  # Active lineup `chno` resolution beats any other lineup's channel, while
  # canonical `channel_id` still resolves across lineups.
  ch_a = await store.async_resolve_channel("105", lineup_key="alpha")
  ch_b = await store.async_resolve_channel("105", lineup_key="beta")
  ch_cross = await store.async_resolve_channel(
    "id-beta-105", lineup_key="alpha"
  )
  assert ch_a is not None and ch_a.name == "Alpha 105"
  assert ch_b is not None and ch_b.name == "Beta 105"
  assert ch_cross is not None and ch_cross.name == "Beta 105"

  # Expired HLS lease fails `touch_hls_lease` and returns 503 on `/asset`.
  async def _hls_handler(_req: web.Request) -> web.Response:
    return web.Response(
      text="#EXTM3U\n#EXTINF:4.0,\nseg0.ts\n",
      content_type="application/vnd.apple.mpegurl",
    )

  async with MockHttpServer(_hls_handler) as mock:
    _write_lu(xt_alpha, 105, "id-alpha-105", "Alpha 105", 5001)
    # Rewrite direct_source to mock server for index.m3u8 acquisition
    data = json.loads((xt_alpha / "bellhop_xtream_playlist.json").read_text())
    data["live_streams"][0]["direct_source"] = f"{mock.base_url}/5001.ts"
    (xt_alpha / "bellhop_xtream_playlist.json").write_text(
      json.dumps(data), encoding="utf-8"
    )
    store.get_snapshot(lineup_key="alpha", force_reload=True)
    app = WebGuideApp(
      store,
      auth=_make_auth(tmp_path),
      settle_sec=0.0,
      session_factory=mock.session_factory,
      clock=lambda: now_box[0],
    )
    await app.startup()
    runner, port = await start_site(app.build_app(), "127.0.0.1", 0)
    try:
      async with new_test_session(f"http://127.0.0.1:{port}") as client:
        async with client.post(
          "/api/auth/login",
          json={"email": "admin@example.com", "password": "secret"},
        ) as r_login:
          assert r_login.status == 200
        async with client.get("/api/hls/105/index.m3u8") as r_m3u:
          assert r_m3u.status == 200
          m3u_txt = await r_m3u.text()
        asset_path = next(
          ln for ln in m3u_txt.splitlines() if ln.startswith("/api/hls/")
        )
        # Advance mock clock beyond HLS_SESSION_LEASE_SEC (20s) while keeping
        # asset token (<300s) valid -> `touch_hls_lease` fails with 503!
        now_box[0] += 30.0
        assert app.tuner_for("admin").touch_hls_lease("id-alpha-105") is False
        async with client.get(asset_path) as r_expired:
          assert r_expired.status == 503
    finally:
      await runner.cleanup()
      await app.shutdown()


@pytest.mark.asyncio
async def test_web_app_logos_route_and_account_logo_theme(
  tmp_path: Path,
) -> None:
  """Verify `/logos/` assets, `logo_light`, & `POST /api/account/logo-theme`."""
  import hashlib

  logos_dir = tmp_path / "cache" / "logos"
  assets_dir = logos_dir / "assets"
  assets_dir.mkdir(parents=True)
  dark_png = b"\x89PNG\r\n\x1a\ndark_logo_bytes"
  light_png = b"\x89PNG\r\n\x1a\nlight_logo_bytes"
  dark_hash = hashlib.sha256(dark_png).hexdigest()[:16]
  light_hash = hashlib.sha256(light_png).hexdigest()[:16]
  (assets_dir / f"{dark_hash}.png").write_bytes(dark_png)
  (assets_dir / f"{light_hash}.png").write_bytes(light_png)

  xt_dir = tmp_path / "xtream"
  xt_dir.mkdir(parents=True)
  (xt_dir / "bellhop_xtream_playlist.json").write_text(
    json.dumps(
      {
        "lineup_info": {"lineup_id": "CAN-1", "provider": "Cable"},
        "live_categories": [{"category_id": "1", "category_name": "News"}],
        "live_streams": [
          {
            "num": 1101,
            "name": "CBC HD",
            "stream_id": 410101,
            "stream_icon": f"/logos/{dark_hash}.png",
            "stream_icon_light": f"/logos/{light_hash}.png",
            "epg_channel_id": "CBMT.ca",
            "category_id": "1",
          }
        ],
      }
    ),
    encoding="utf-8",
  )
  store = LineupGuideStore(xt_dir)

  acct_box = [
    make_test_account(
      account_id="admin",
      email="admin@example.com",
      web_password_hash=hash_web_password("secret"),
    )
  ]

  def _set_logo_theme(account_id: str, value: str | None) -> UserAccount:
    norm = validate_logo_theme(value)
    assert account_id == "admin"
    cur = acct_box[0]
    from dataclasses import replace

    updated = replace(cur, logo_theme=norm)
    acct_box[0] = updated
    return updated

  auth = WebAuthManager(
    WebAuthConfig(
      accounts=acct_box,
      accounts_provider=lambda: acct_box,
      secret_file=tmp_path / "session.key",
    )
  )
  app = WebGuideApp(
    store,
    auth=auth,
    logos_dir=logos_dir,
    account_logo_theme_setter=_set_logo_theme,
  )
  await app.startup()
  runner, port = await start_site(app.build_app(), "127.0.0.1", 0)
  try:
    async with new_test_session(f"http://127.0.0.1:{port}") as client:
      # Unauthenticated `/logos/<hash>.png` & 304 support
      async with client.get(f"/logos/{dark_hash}.png") as r_img:
        assert r_img.status == 200
        assert r_img.headers["Content-Type"].startswith("image/png")
        assert await r_img.read() == dark_png
      async with client.get(
        f"/logos/{dark_hash}.png",
        headers={"If-None-Match": f'"{dark_hash}"'},
      ) as r_304:
        assert r_304.status == 304

      async with client.post(
        "/api/auth/login",
        json={"email": "admin@example.com", "password": "secret"},
      ) as r_login:
        assert r_login.status == 200

      async with client.get("/api/lineup") as r_lu:
        assert r_lu.status == 200
        ch0 = (await r_lu.json())["channels"][0]
        assert ch0["logo"] == f"/logos/{dark_hash}.png"
        assert ch0["logo_light"] == f"/logos/{light_hash}.png"

      async with client.get("/api/account") as r_acct:
        acct_data = await r_acct.json()
        assert acct_data["xtream_logo_theme"] is None
        assert acct_data["effective_xtream_logo_theme"] == "dark"
        assert acct_data["xtream_prefix_channel_numbers"] is None
        assert acct_data["effective_xtream_prefix_channel_numbers"] is True

      async with client.post(
        "/api/account/logo-theme", json={"logo_theme": "light"}
      ) as r_light:
        assert r_light.status == 200
        payload = await r_light.json()
        assert payload["xtream_logo_theme"] == "light"
        assert payload["effective_xtream_logo_theme"] == "light"

      async with client.post(
        "/api/account/logo-theme", json={"logo_theme": None}
      ) as r_reset:
        assert r_reset.status == 200
        assert (await r_reset.json())["effective_xtream_logo_theme"] == "dark"

      async with client.post(
        "/api/account/logo-theme", json={"logo_theme": "invalid"}
      ) as r_bad:
        assert r_bad.status == 400
  finally:
    await runner.cleanup()
    await app.shutdown()


@pytest.mark.asyncio
async def test_web_app_account_channel_prefix_and_distinct_filter(
  tmp_path: Path,
) -> None:
  """Verify `POST /api/account/channel-prefix` and `category=distinct`."""
  from dataclasses import replace

  xt_dir = tmp_path / "xtream"
  xt_dir.mkdir(parents=True)
  (xt_dir / "bellhop_xtream_playlist.json").write_text(
    json.dumps(
      {
        "lineup_info": {
          "lineup_id": "CAN-1",
          "provider": "Cable",
          "all_category_id": "1",
        },
        "live_categories": [
          {"category_id": "1", "category_name": "All"},
          {"category_id": "2", "category_name": "Sports"},
        ],
        "live_streams": [
          {
            "num": 108,
            "name": "RDS SD",
            "stream_id": 108,
            "epg_channel_id": "RDS.ca",
            "category_id": "1",
            "category_ids": [1],
            "guide": {
              "channel_id": "rds",
              "is_duplicate": True,
              "canonical_chno": 1108,
            },
          },
          {
            "num": 1108,
            "name": "RDS HD",
            "stream_id": 1108,
            "epg_channel_id": "RDS.ca",
            "category_id": "2",
            "category_ids": [1, 2],
            "guide": {
              "channel_id": "rds",
              "is_duplicate": False,
              "canonical_chno": 1108,
            },
          },
        ],
      }
    ),
    encoding="utf-8",
  )
  store = LineupGuideStore(xt_dir)
  acct_box = [
    make_test_account(
      account_id="admin",
      email="admin@example.com",
      web_password_hash=hash_web_password("secret"),
    )
  ]

  def _set_prefix(account_id: str, value: bool | None) -> UserAccount:
    norm = validate_prefix_channel_numbers(value)
    assert account_id == "admin"
    updated = replace(acct_box[0], prefix_channel_numbers=norm)
    acct_box[0] = updated
    return updated

  auth = WebAuthManager(
    WebAuthConfig(
      accounts=acct_box,
      accounts_provider=lambda: acct_box,
      secret_file=tmp_path / "session.key",
    )
  )
  app = WebGuideApp(
    store,
    auth=auth,
    account_prefix_setter=_set_prefix,
  )
  await app.startup()
  runner, port = await start_site(app.build_app(), "127.0.0.1", 0)
  try:
    async with new_test_session(f"http://127.0.0.1:{port}") as client:
      async with client.post(
        "/api/auth/login",
        json={"email": "admin@example.com", "password": "secret"},
      ) as r_login:
        assert r_login.status == 200

      async with client.get("/api/lineup") as r_all:
        data_all = await r_all.json()
        assert [c["category_name"] for c in data_all["categories"]] == [
          "Sports"
        ]
        assert [c["chno"] for c in data_all["channels"]] == [108, 1108]
        assert data_all["channels"][1]["name"] == "RDS HD"
        assert data_all["lineup"]["total_channels"] == 2

      async with client.get("/api/lineup?category=distinct") as r_dist:
        data_dist = await r_dist.json()
        assert [c["chno"] for c in data_dist["channels"]] == [1108]

      async with client.post(
        "/api/account/channel-prefix", json={"prefix_channel_numbers": False}
      ) as r_off:
        assert r_off.status == 200
        body = await r_off.json()
        assert body["xtream_prefix_channel_numbers"] is False
        assert body["effective_xtream_prefix_channel_numbers"] is False

      async with client.post(
        "/api/account/channel-prefix", json={"prefix_channel_numbers": None}
      ) as r_rst:
        assert r_rst.status == 200
        body2 = await r_rst.json()
        assert body2["xtream_prefix_channel_numbers"] is None
        assert body2["effective_xtream_prefix_channel_numbers"] is True

      async with client.post(
        "/api/account/channel-prefix", json={"prefix_channel_numbers": "bad"}
      ) as r_bad:
        assert r_bad.status == 400
  finally:
    await runner.cleanup()
    await app.shutdown()


@pytest.mark.asyncio
async def test_admin_error_log_endpoint_permissions_and_tail_reading(
  tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
  """Verify admin gating, audit logging, and bounded log tail responses."""
  xt_dir = tmp_path / "xtream"
  _write_sample_xtream_dir(xt_dir)
  log_file = tmp_path / "logs" / "error.log"

  pw_hash = hash_web_password("secret")
  acct_viewer = make_test_account(
    account_id="viewer",
    email="viewer@example.com",
    web_password_hash=pw_hash,
    xtream_username="viewer_xt",
    xtream_password="viewer_xt_pw",
    upstream_username="up_viewer",
    upstream_password="up_viewer_pw",
    pipeline=False,
  )
  acct_admin = make_test_account(
    account_id="ops_admin",
    email="ops@example.com",
    web_password_hash=pw_hash,
    xtream_username="ops_xt",
    xtream_password="ops_xt_pw",
    upstream_username="up_ops",
    upstream_password="up_ops_pw",
    pipeline=True,
  )
  accts = (acct_viewer, acct_admin)
  assert is_pipeline_account(acct_admin, accts) is True
  assert is_pipeline_account(acct_viewer, accts) is False
  assert is_pipeline_account(acct_viewer, (acct_viewer,)) is True

  auth = WebAuthManager(
    WebAuthConfig(
      accounts=accts,
      secret_file=tmp_path / "session_secret.key",
    )
  )
  store = LineupGuideStore(xt_dir)
  app = WebGuideApp(
    store,
    auth=auth,
    log_sources_provider=lambda: {
      "error": log_file,
      "audit": "none",
      "access": "none",
    },
  )
  await app.startup()
  runner, port = await start_site(app.build_app(), host="127.0.0.1", port=0)
  base_url = f"http://127.0.0.1:{port}"
  try:
    # 1. Unauthenticated request is rejected with 401.
    async with (
      new_test_session() as anon_client,
      anon_client.get(f"{base_url}/api/admin/logs/error") as r_anon,
    ):
      assert r_anon.status == 401

    # 2. Non-pipeline viewer sees is_admin=False and gets 403 + audit event.
    async with new_test_session() as viewer_client:
      async with viewer_client.post(
        f"{base_url}/api/auth/login",
        json={"email": "viewer@example.com", "password": "secret"},
      ) as r_login:
        assert r_login.status == 200

      async with viewer_client.get(
        f"{base_url}/api/account?include_subscription=0"
      ) as r_acct:
        assert r_acct.status == 200
        assert (await r_acct.json())["is_admin"] is False

      with caplog.at_level("WARNING", logger=AUDIT_LOGGER_NAME):
        async with viewer_client.get(
          f"{base_url}/api/admin/logs/error"
        ) as r_forb:
          assert r_forb.status == 403
          assert "Administrator" in (await r_forb.json())["error"]
      assert any(
        "event=admin_forbidden" in rec.message
        and "account=viewer" in rec.message
        for rec in caplog.records
      )

    # 3. Pipeline owner sees is_admin=True and reads bounded log tails.
    async with new_test_session() as admin_client:
      async with admin_client.post(
        f"{base_url}/api/auth/login",
        json={"email": "ops@example.com", "password": "secret"},
      ) as r_login2:
        assert r_login2.status == 200

      async with admin_client.get(
        f"{base_url}/api/account?include_subscription=0"
      ) as r_acct2:
        assert r_acct2.status == 200
        assert (await r_acct2.json())["is_admin"] is True

      # Missing log file yet -> available empty response with helpful message.
      async with admin_client.get(f"{base_url}/api/admin/logs/error") as r_miss:
        assert r_miss.status == 200
        assert r_miss.headers.get("Cache-Control") == "no-store"
        d_miss = await r_miss.json()
        assert d_miss["stream"] == "error"
        assert [s["stream"] for s in d_miss["streams"]] == [
          "error",
          "audit",
          "access",
        ]
        assert d_miss["available"] is True
        assert d_miss["source"] == "file"
        assert d_miss["label"] == "error.log"
        assert d_miss["content"] == ""
        assert "not been created" in d_miss["message"]

      # Invalid max_bytes returns 400.
      for bad in ("abc", "0", "-100"):
        async with admin_client.get(
          f"{base_url}/api/admin/logs/error?max_bytes={bad}"
        ) as r_bad:
          assert r_bad.status == 400

      # Populate log > MIN_LOG_TAIL_BYTES and verify tail truncation.
      log_file.parent.mkdir(parents=True, exist_ok=True)
      sample_lines = [
        f"2026-12-17T01:02:{i % 60:02d}Z ERROR bellhop.test: line-{i:04d} "
        + ("z" * 64)
        for i in range(140)
      ]
      log_file.write_text("\n".join(sample_lines) + "\n", encoding="utf-8")
      async with admin_client.get(
        f"{base_url}/api/admin/logs/error?max_bytes={MIN_LOG_TAIL_BYTES}"
      ) as r_tail:
        assert r_tail.status == 200
        d_tail = await r_tail.json()
        assert d_tail["available"] is True
        assert d_tail["source"] == "file"
        assert d_tail["truncated"] is True
        assert 0 < d_tail["returned_bytes"] <= MIN_LOG_TAIL_BYTES
        assert d_tail["line_count"] >= 1
        assert "line-0139" in d_tail["content"]
        assert "line-0000" not in d_tail["content"]

      # Symlink error log fails safely with 500 without leaking host paths.
      real_target = tmp_path / "secret_target.log"
      real_target.write_text("hidden", encoding="utf-8")
      log_file.unlink()
      log_file.symlink_to(real_target)
      async with admin_client.get(f"{base_url}/api/admin/logs/error") as r_sym:
        assert r_sym.status == 500
        sym_err = await r_sym.json()
        assert str(real_target) not in sym_err["error"]

    # 4. stderr source uses active MemoryLogRingHandler when configured.
    app_mem = WebGuideApp(
      store,
      auth=auth,
      log_sources_provider=lambda: {
        "error": "stderr",
        "audit": "none",
        "access": "none",
      },
    )
    await app_mem.startup()
    runner_mem, port_mem = await start_site(
      app_mem.build_app(), host="127.0.0.1", port=0
    )
    base_mem = f"http://127.0.0.1:{port_mem}"
    try:
      with setup_logging(
        LoggingConfig(
          level="info", error="stderr", access="none", audit="none"
        ),
        log_dir=tmp_path / "mem_logs",
        project_root=tmp_path,
      ):
        logging.getLogger("bellhop.web_test").error("live stderr ring sample")
        async with new_test_session() as mem_client:
          await mem_client.post(
            f"{base_mem}/api/auth/login",
            json={"email": "ops@example.com", "password": "secret"},
          )
          async with mem_client.get(
            f"{base_mem}/api/admin/logs/error"
          ) as r_mem:
            assert r_mem.status == 200
            d_mem = await r_mem.json()
            assert d_mem["available"] is True
            assert d_mem["source"] == "memory"
            assert d_mem["label"] == "stderr (in-memory)"
            assert "live stderr ring sample" in d_mem["content"]
    finally:
      await runner_mem.cleanup()
      await app_mem.shutdown()
  finally:
    await runner.cleanup()
    await app.shutdown()


@pytest.mark.asyncio
async def test_admin_logs_multi_stream_status_and_sync_endpoints(
  tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
  """Cover multi-stream admin logs, status cooldown, sync triggers, and CSRF."""
  from bellhop.common.api_contracts import AdminStatusResponseDict
  from bellhop.common.ipc import empty_admin_global_coverage
  from bellhop.common.logging_utils import LogStreamName, StreamDestination
  from bellhop.web.server import MANUAL_REFRESH_COOLDOWN_SEC

  xt_dir = tmp_path / "xtream"
  _write_sample_xtream_dir(xt_dir)
  err_file = tmp_path / "logs" / "error.log"
  aud_file = tmp_path / "logs" / "audit.log"
  err_file.parent.mkdir(parents=True, exist_ok=True)
  err_file.write_text("2026-12-17T00:00:00Z ERROR bellhop: err1\n")
  aud_file.write_text(
    "2026-12-17T00:00:01Z BELLHOP_AUDIT outcome=ok event=login\n"
  )

  pw_hash = hash_web_password("secret")
  acct_viewer = make_test_account(
    account_id="viewer",
    email="viewer@example.com",
    web_password_hash=pw_hash,
    xtream_username="viewer_xt",
    xtream_password="viewer_xt_pw",
    upstream_username="up_viewer",
    upstream_password="up_viewer_pw",
    pipeline=False,
  )
  acct_admin = make_test_account(
    account_id="ops_admin",
    email="ops@example.com",
    web_password_hash=pw_hash,
    xtream_username="ops_xt",
    xtream_password="ops_xt_pw",
    upstream_username="up_ops",
    upstream_password="up_ops_pw",
    pipeline=True,
  )
  auth = WebAuthManager(
    WebAuthConfig(
      accounts=(acct_viewer, acct_admin),
      secret_file=tmp_path / "cache" / "session.key",
    )
  )
  store = LineupGuideStore(xt_dir)

  now_val = [1_700_000_000.0]
  refresh_calls: list[bool] = []
  sync_next: tuple[bool, str] = (True, "Pipeline sync started.")

  def _log_sources() -> dict[LogStreamName, StreamDestination]:
    return {"error": err_file, "audit": aud_file, "access": "none"}

  async def _admin_status(force_refresh: bool) -> AdminStatusResponseDict:
    refresh_calls.append(force_refresh)
    return {
      "server_timestamp": int(now_val[0]),
      "version": "0.3.1",
      "pipeline_lock": {
        "locked": False,
        "pid": None,
        "started_at": None,
        "phases": [],
      },
      "schedule": {
        "enabled": True,
        "time": "04:00",
        "timezone": "UTC",
        "next_run_at": now_val[0] + 3600.0,
        "due_reasons": ["catalog"],
        "sync_in_progress": False,
      },
      "last_run": {
        "has_run": True,
        "status": "ok",
        "trigger": "scheduled",
        "started_at": "2026-12-17T04:00:00Z",
        "finished_at": "2026-12-17T04:02:00Z",
        "duration_sec": 120.0,
        "executed_phases": ["lineup", "export"],
        "skipped_phases": ["validate"],
        "new_channels": 3,
        "changed_channels": 1,
        "unchanged_channels": 40,
        "removed_channels": 0,
        "probed_streams": 4,
        "probed_ok": 4,
        "probed_failed": 0,
        "validation_due": 0,
        "validation_skipped_reason": None,
        "error": None,
      },
      "coverage": empty_admin_global_coverage(),
      "lineups": [],
      "probing": {
        "validation_enabled": True,
        "total_candidate_streams": 50,
        "validated_ok": 48,
        "validated_failed": 1,
        "unprobed": 1,
        "due_now": 1,
      },
      "tuners": [],
      "upstream_health": {
        "enabled": True,
        "alerts_enabled": True,
        "email_configured": False,
        "interval_minutes": 60.0,
        "checking": False,
        "last_checked_at": None,
        "services": [],
        "active_alerts": [],
      },
      "logs": [
        {
          "stream": "error",
          "available": True,
          "source": "file",
          "label": "error.log",
          "message": "",
        },
        {
          "stream": "audit",
          "available": True,
          "source": "file",
          "label": "audit.log",
          "message": "",
        },
        {
          "stream": "access",
          "available": False,
          "source": "none",
          "label": "disabled",
          "message": "Access logging disabled.",
        },
      ],
      "sync_supported": True,
    }

  async def _admin_sync() -> tuple[bool, str]:
    return sync_next

  app = WebGuideApp(
    store,
    auth=auth,
    log_sources_provider=_log_sources,
    admin_status_provider=_admin_status,
    admin_sync_trigger=_admin_sync,
    clock=lambda: now_val[0],
  )
  await app.startup()
  runner, port = await start_site(app.build_app(), host="127.0.0.1", port=0)
  base_url = f"http://127.0.0.1:{port}"
  try:
    async with new_test_session() as anon_client:
      async with anon_client.get(f"{base_url}/api/admin/status") as r_a1:
        assert r_a1.status == 401
      async with anon_client.post(
        f"{base_url}/api/admin/sync", json={}
      ) as r_a2:
        assert r_a2.status == 401

    async with new_test_session() as viewer_client:
      await viewer_client.post(
        f"{base_url}/api/auth/login",
        json={"email": "viewer@example.com", "password": "secret"},
      )
      with caplog.at_level("WARNING", logger=AUDIT_LOGGER_NAME):
        async with viewer_client.get(f"{base_url}/api/admin/status") as r_v1:
          assert r_v1.status == 403
        async with viewer_client.post(
          f"{base_url}/api/admin/sync", json={}
        ) as r_v2:
          assert r_v2.status == 403
      assert any(
        "event=admin_forbidden" in rec.message for rec in caplog.records
      )

    async with new_test_session() as admin_client:
      await admin_client.post(
        f"{base_url}/api/auth/login",
        json={"email": "ops@example.com", "password": "secret"},
      )

      # Multi-stream log routes: audit (file), access (none), invalid (400).
      async with admin_client.get(f"{base_url}/api/admin/logs/audit") as r_aud:
        assert r_aud.status == 200
        d_aud = await r_aud.json()
        assert d_aud["stream"] == "audit"
        assert d_aud["available"] is True
        assert "event=login" in d_aud["content"]
        by_stream = {s["stream"]: s for s in d_aud["streams"]}
        assert by_stream["error"]["available"] is True
        assert by_stream["audit"]["available"] is True
        assert by_stream["access"]["available"] is False

      async with admin_client.get(f"{base_url}/api/admin/logs/access") as r_acc:
        assert r_acc.status == 200
        d_acc = await r_acc.json()
        assert d_acc["stream"] == "access"
        assert d_acc["available"] is False
        assert d_acc["source"] == "none"

      async with admin_client.get(f"{base_url}/api/admin/logs/bogus") as r_bog:
        assert r_bog.status == 400

      # Admin status + ?refresh=1 cooldown enforcement.
      async with admin_client.get(f"{base_url}/api/admin/status") as r_st1:
        assert r_st1.status == 200
        d_st1 = await r_st1.json()
        assert d_st1["sync_supported"] is True
        assert d_st1["coverage"]["total_slots"] == 0
      async with admin_client.get(
        f"{base_url}/api/admin/status?refresh=1"
      ) as r_st2:
        assert r_st2.status == 200
      async with admin_client.get(
        f"{base_url}/api/admin/status?refresh=1"
      ) as r_st3:
        assert r_st3.status == 200
      now_val[0] += MANUAL_REFRESH_COOLDOWN_SEC + 0.5
      async with admin_client.get(
        f"{base_url}/api/admin/status?refresh=1"
      ) as r_st4:
        assert r_st4.status == 200
      assert refresh_calls == [False, True, False, True]

      # Sync endpoint: CSRF guard (415 on simple or missing Content-Type),
      # accepted (202 + audit), busy (409).
      async with admin_client.post(
        f"{base_url}/api/admin/sync",
        data="plain",
        headers={"Content-Type": "text/plain"},
      ) as r_csrf:
        assert r_csrf.status == 415
      async with admin_client.post(f"{base_url}/api/admin/sync") as r_no_ctype:
        assert r_no_ctype.status == 415

      caplog.clear()
      with caplog.at_level("WARNING", logger=AUDIT_LOGGER_NAME):
        async with admin_client.post(
          f"{base_url}/api/admin/sync", json={}
        ) as r_ok:
          assert r_ok.status == 202
          d_ok = await r_ok.json()
          assert d_ok == {
            "ok": True,
            "started": True,
            "message": "Pipeline sync started.",
          }
      assert any(
        "outcome=ok event=admin_sync_triggered" in rec.message
        for rec in caplog.records
      )

      sync_next = (False, "Sync already in progress.")
      async with admin_client.post(
        f"{base_url}/api/admin/sync", json={}
      ) as r_busy:
        assert r_busy.status == 409
        d_busy = await r_busy.json()
        assert d_busy["started"] is False
  finally:
    await runner.cleanup()
    await app.shutdown()

  # Fallback providers return 200, format OTA subchannels, and 501 on sync.
  assert WebGuideApp.format_active_web_channel(
    {
      "session_id": 1,
      "channel_id": "5-1-wptz",
      "chno": 1_000_501,
      "channel_name": "WPTZ DT",
      "mode": "mpegts",
      "uptime_sec": 12.0,
    }
  ) == ("5.1 - WPTZ DT", "mpegts")

  app_fb = WebGuideApp(store, auth=auth)
  await app_fb.startup()
  runner_fb, port_fb = await start_site(
    app_fb.build_app(), host="127.0.0.1", port=0
  )
  base_fb = f"http://127.0.0.1:{port_fb}"
  try:
    await app_fb.tuner_for("ops_admin").preempt_and_acquire(
      1_000_501, "WPTZ DT", mode="mpegts", channel_id="5-1-wptz"
    )
    async with new_test_session() as admin_client:
      await admin_client.post(
        f"{base_fb}/api/auth/login",
        json={"email": "ops@example.com", "password": "secret"},
      )
      async with admin_client.get(f"{base_fb}/api/admin/status") as r_st:
        assert r_st.status == 200
        d_st = await r_st.json()
        assert d_st["sync_supported"] is False
        assert len(d_st["tuners"]) == 2
        ops_t = next(
          t for t in d_st["tuners"] if t["account_id"] == "ops_admin"
        )
        assert ops_t["web_channel"] == "5.1 - WPTZ DT"
        assert ops_t["web_mode"] == "mpegts"
        assert "ops_xt_pw" not in json.dumps(d_st)
      async with admin_client.post(
        f"{base_fb}/api/admin/sync", json={}
      ) as r_unw:
        assert r_unw.status == 501
      # Cover 415/501/400 error paths on account mutation handlers cleanly.
      async with admin_client.post(
        f"{base_fb}/api/account/stream-credentials/regenerate",
        data="x",
        headers={"Content-Type": "text/plain"},
      ) as r_rc_csrf:
        assert r_rc_csrf.status == 415
      async with admin_client.post(
        f"{base_fb}/api/account/stream-credentials/regenerate", json={}
      ) as r_rc_501:
        assert r_rc_501.status == 501
      async with admin_client.post(
        f"{base_fb}/api/account/lineup", json={"lineup": 123}
      ) as r_lu_501:
        assert r_lu_501.status == 501
      async with admin_client.post(
        f"{base_fb}/api/account/logo-theme", json={"logo_theme": "dark"}
      ) as r_lt_501:
        assert r_lt_501.status == 501
      async with admin_client.post(
        f"{base_fb}/api/account/channel-prefix",
        json={"prefix_channel_numbers": True},
      ) as r_px_501:
        assert r_px_501.status == 501
  finally:
    await runner_fb.cleanup()
    await app_fb.shutdown()


@pytest.mark.asyncio
async def test_unified_serve_admin_status_wiring_and_no_secret_leaks(
  tmp_path: Path,
) -> None:
  """Verify UnifiedServeServer wires admin status without leaking secrets."""
  from bellhop.config import load_config
  from bellhop.serve import UnifiedServeServer
  from tests.conftest import (
    TEST_PASSWORD_HASH,
    TEST_WEB_PASSWORD,
    write_minimal_xtream_export,
  )
  from tests.fake_xtream_server import FakeXtreamServer

  up_pw_ops = "super_secret_ops_pw"
  up_pw_view = "super_secret_view_pw"
  xt_pw_ops = "xt_ops_pw_secret"
  xt_pw_view = "xt_view_pw_secret"

  fake_xt = FakeXtreamServer(
    username="up_ops",
    password=up_pw_ops,
    categories=[],
    streams=[],
  )
  await fake_xt.start()
  try:
    xt_dir = tmp_path / "output" / "xtream"
    write_minimal_xtream_export(xt_dir)
    log_dir = tmp_path / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    err_log = log_dir / "error.log"
    aud_log = log_dir / "audit.log"
    err_log.write_text("2026-12-17T01:00:00Z ERROR bellhop: err\n")
    aud_log.write_text(
      "2026-12-17T01:00:01Z BELLHOP_AUDIT outcome=ok event=boot\n"
    )

    creds_path = tmp_path / "credentials.yaml"
    creds_path.write_text(
      f"""\
accounts:
  ops:
    email: "ops@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    xtream_username: "xt_ops"
    xtream_password: "{xt_pw_ops}"
    upstream_username: "up_ops"
    upstream_password: "{up_pw_ops}"
    pipeline: true
  viewer:
    email: "viewer@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    xtream_username: "xt_viewer"
    xtream_password: "{xt_pw_view}"
    upstream_username: "up_viewer"
    upstream_password: "{up_pw_view}"
    pipeline: false
""",
      encoding="utf-8",
    )
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
      f"""\
credentials_file: "{creds_path}"
paths:
  cache_dir: "{tmp_path / "cache"}"
  state_dir: "{tmp_path / "state"}"
  log_dir: "{log_dir}"
  mapping_path: "{tmp_path / "state" / "channel_mapping.json"}"
  report_path: "{tmp_path / "output" / "lineup_report.json"}"
  xtream_output_dir: "{xt_dir}"
upstream_xtream:
  server_url: "{fake_xt.base_url}"
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
    refresh_days: 7.0
logging:
  error: "file"
  audit: "file"
  access: "none"
web_server:
  enabled: true
  host: "127.0.0.1"
  port: 0
xtream_server:
  enabled: true
""",
      encoding="utf-8",
    )
    cfg = load_config(cfg_path)
    server = UnifiedServeServer.from_config(cfg)
    try:
      await server.start()
      base_url = f"http://127.0.0.1:{server.bound_port}"
      async with new_test_session() as client:
        r_login = await client.post(
          f"{base_url}/api/auth/login",
          json={"email": "ops@example.com", "password": TEST_WEB_PASSWORD},
        )
        assert r_login.status == 200

        async with client.get(f"{base_url}/api/admin/status") as r_st:
          assert r_st.status == 200
          raw_text = await r_st.text()
          data = json.loads(raw_text)
          assert data["sync_supported"] is True
          by_acct = {t["account_id"]: t for t in data["tuners"]}
          assert set(by_acct) == {"ops", "viewer"}
          assert by_acct["ops"]["is_pipeline"] is True
          assert by_acct["ops"]["status"] == "Active"
          assert by_acct["ops"]["max_connections"] >= 1
          assert by_acct["viewer"]["is_pipeline"] is False
          by_log = {lg["stream"]: lg for lg in data["logs"]}
          assert by_log["error"]["available"] is True
          assert by_log["audit"]["available"] is True
          assert by_log["access"]["available"] is False
          for forbidden in (
            up_pw_ops,
            up_pw_view,
            xt_pw_ops,
            xt_pw_view,
            str(err_log),
            str(aud_log),
          ):
            assert forbidden not in raw_text

        async with client.get(f"{base_url}/api/admin/logs/audit") as r_aud:
          assert r_aud.status == 200
          d_aud = await r_aud.json()
          assert d_aud["stream"] == "audit"
          assert "event=boot" in d_aud["content"]

        # Active OTA subchannel relay formats as `5.1 - WPTZ DT` in status.
        assert server.web_app is not None
        await server.web_app.tuner_for("ops").preempt_and_acquire(
          1_000_501, "WPTZ DT", mode="mpegts", channel_id="5-1-wptz"
        )
        async with client.get(f"{base_url}/api/admin/status") as r_sub:
          assert r_sub.status == 200
          d_sub = await r_sub.json()
          ops_row = next(t for t in d_sub["tuners"] if t["account_id"] == "ops")
          assert ops_row["web_channel"] == "5.1 - WPTZ DT"
          assert ops_row["web_mode"] == "mpegts"

        # Invalid/unknown lineup value returns 400 on `/api/account/lineup`.
        server.web_app._account_lineup_setter = lambda aid, val: cfg.accounts[0]
        async with client.post(
          f"{base_url}/api/account/lineup", json={"lineup": 42}
        ) as r_bad_type:
          assert r_bad_type.status == 400
        async with client.post(
          f"{base_url}/api/account/lineup", json={"lineup": "nonexistent"}
        ) as r_bad_lu:
          assert r_bad_lu.status == 400

        # Cover `_renew_web_claim` re-record fallback & OSError resilience.
        assert server._tuner_usage is not None
        server.web_app._renew_web_claim(
          cfg.accounts[0], session_token="tok-renew-1"
        )
        assert cfg.accounts[0].account_id in server.web_app._last_claim_renew_at
    finally:
      await server.stop()
  finally:
    await fake_xt.stop()


@pytest.mark.asyncio
async def test_web_app_hls_segment_errors_and_ssrf_block(
  tmp_path: Path,
) -> None:
  """Cover HLS segment errors, timeouts, SSRF blocks, & OSError claims."""
  import bellhop.web.relay as web_relay_mod

  xt_dir = tmp_path / "xtream"
  xt_dir.mkdir(parents=True)
  (xt_dir / "bellhop_xtream_playlist.json").write_text(
    json.dumps(
      {
        "lineup_info": {"lineup_id": "CAN-1", "provider": "Cable"},
        "live_categories": [{"category_id": "1", "category_name": "General"}],
        "live_streams": [
          {
            "num": 105,
            "name": "CBFT",
            "stream_type": "live",
            "stream_id": 5001,
            "epg_channel_id": "CBFT.ca",
            "category_id": "1",
          }
        ],
      }
    ),
    encoding="utf-8",
  )

  seg_mode = "ssrf"

  async def upstream_handler(request: web.Request) -> web.StreamResponse:
    if request.path.endswith("/5001.m3u8"):
      return web.Response(
        status=200,
        headers={"Content-Type": "application/vnd.apple.mpegurl"},
        text="#EXTM3U\n#EXTINF:2.0,\nseg_mode.ts\n",
      )
    if request.path.endswith("/seg_mode.ts") and seg_mode == "ssrf":
      return web.Response(
        status=302,
        headers={"Location": "http://169.254.169.254/latest/meta-data"},
      )
    return web.Response(status=404)

  def _open_upstream_wrapper(
    client_sess: aiohttp.ClientSession,
    raw_url: str,
    **kwargs: Any,
  ) -> AbstractAsyncContextManager[aiohttp.ClientResponse]:
    if raw_url.endswith("/seg_mode.ts"):
      if seg_mode == "client_err":
        raise aiohttp.ClientConnectionError("reset upstream http://h/u/pw/1.ts")
      if seg_mode == "timeout":
        raise asyncio.TimeoutError("segment timed out")
    return open_upstream_url(client_sess, raw_url, **kwargs)

  async with MockHttpServer(upstream_handler) as mock:
    acct = make_test_account(
      account_id="admin",
      email="admin@example.com",
      web_password_hash=hash_web_password("secret"),
      upstream_username="up",
      upstream_password="pw",
    )
    auth = WebAuthManager(
      WebAuthConfig(accounts=(acct,), secret_file=tmp_path / "session.key")
    )

    tracker = TunerUsageTracker(tmp_path / "tuner.json")
    app = WebGuideApp(
      LineupGuideStore(xt_dir),
      auth=auth,
      upstream_server_url=mock.base_url,
      settle_sec=0.0,
      session_factory=mock.session_factory,
      tuner_usage=tracker,
    )
    with (
      unittest.mock.patch.object(
        tracker, "renew_web_relay", side_effect=OSError("disk full")
      ),
      unittest.mock.patch.object(
        tracker, "release_web_relay", side_effect=OSError("disk full")
      ),
    ):
      app._renew_web_claim(acct, session_token="tok")
      app._release_web_claim(acct, session_token="tok")
    # Run the HTTP server with tuner_usage=None to test segment error routes.
    app._tuner_usage = None
    await app.startup()
    runner, port = await start_site(app.build_app(), "127.0.0.1", 0)
    try:
      with unittest.mock.patch.object(
        web_relay_mod, "open_upstream_url", side_effect=_open_upstream_wrapper
      ):
        async with new_test_session(f"http://127.0.0.1:{port}") as client:
          await client.post(
            "/api/auth/login",
            json={"email": "admin@example.com", "password": "secret"},
          )
          async with client.get("/api/hls/105/index.m3u8") as r_m3u:
            assert r_m3u.status == 200
            m3u_txt = await r_m3u.text()
          asset_path = next(
            ln for ln in m3u_txt.splitlines() if ln.startswith("/api/hls/")
          )

          seg_mode = "client_err"
          async with client.get(asset_path) as r_ce:
            assert r_ce.status == 502
            assert (await r_ce.json())["error"] == "HLS segment fetch failed"

          seg_mode = "timeout"
          async with client.get(asset_path) as r_to:
            assert r_to.status == 503

          seg_mode = "ssrf"
          async with client.get(asset_path) as r_ssrf:
            assert r_ssrf.status == 502
            assert "SSRF" in (await r_ssrf.json())["error"]
    finally:
      await runner.cleanup()
      await app.shutdown()


@pytest.mark.asyncio
async def test_black_ts_inline_failover_rotation_expiry_guard_and_admin_rescan(
  tmp_path: Path,
) -> None:
  """Cover /black.ts failover, 410/502, rotation, and admin rescan."""
  from bellhop.common.api_contracts import AdminChannelRescanResponseDict
  from bellhop.common.tuner_usage import UpstreamTunerInfo

  ts_bytes = (bytes([0x47, 0x40, 0x00, 0x10]) + b"\xaa" * 184) * 10
  xt_dir = tmp_path / "output" / "xtream"
  xt_dir.mkdir(parents=True, exist_ok=True)
  hit_paths: list[str] = []

  def mock_upstream(req: web.Request) -> web.Response:
    hit_paths.append(req.path)
    if req.path.endswith("/video/black.ts"):
      return web.Response(
        status=200,
        headers={
          "Content-Type": "video/mp2t",
          "Last-Modified": "Wed, 18 Dec 2026 00:00:00 GMT",
          "ETag": '"blk"',
          "Content-Length": str(len(ts_bytes)),
        },
        body=ts_bytes,
      )
    if req.path.endswith("/live_ok.m3u8"):
      return web.Response(
        status=200,
        headers={"Content-Type": "application/vnd.apple.mpegurl"},
        text="#EXTM3U\n#EXT-X-VERSION:3\n#EXTINF:4.0,\nseg1.ts\n",
      )
    if "/700" in req.path and req.path.endswith(".ts"):
      raise web.HTTPFound("/video/black.ts")
    if "/800" in req.path and req.path.endswith(".m3u8"):
      return web.Response(
        status=200,
        headers={"Content-Type": "application/vnd.apple.mpegurl"},
        text="#EXTM3U\n#EXT-X-VERSION:3\n#EXTINF:4.0,\n/video/black.ts\n",
      )
    if req.path.endswith("/901.ts"):
      raise web.HTTPFound("/video/black.ts")
    if req.path.endswith("/902.ts"):
      return web.Response(
        status=200, headers={"Content-Type": "video/mp2t"}, body=ts_bytes
      )
    if req.path.endswith("/903.ts"):
      raise web.HTTPFound("/video/black.ts")
    if req.path.endswith("/904.ts"):
      return web.Response(
        status=200, headers={"Content-Type": "video/mp2t"}, body=ts_bytes
      )
    return web.Response(status=404)

  async with MockHttpServer(mock_upstream) as mock:
    streams = [
      {
        "num": 10,
        "name": "Seven Dead",
        "stream_type": "live",
        "stream_id": 700,
        "epg_channel_id": "seven.ca",
        "category_id": "1",
        "category_name": "General",
        "direct_source": "",
        "guide": {
          "channel_id": "700001",
          "fallback_stream_ids": [701, 702, 703, 704, 705, 706],
        },
      },
      {
        "num": 20,
        "name": "Single HLS Black",
        "stream_type": "live",
        "stream_id": 800,
        "epg_channel_id": "hlsblack.ca",
        "category_id": "1",
        "category_name": "General",
        "direct_source": "",
        "guide": {"channel_id": "800001", "fallback_stream_ids": []},
      },
      {
        "num": 30,
        "name": "Failover Winner",
        "stream_type": "live",
        "stream_id": 901,
        "epg_channel_id": "win.ca",
        "category_id": "1",
        "category_name": "General",
        "direct_source": "",
        "guide": {"channel_id": "900001", "fallback_stream_ids": [902]},
      },
      {
        "num": 40,
        "name": "Single TS Black",
        "stream_type": "live",
        "stream_id": 903,
        "epg_channel_id": "tsblack.ca",
        "category_id": "1",
        "category_name": "General",
        "direct_source": "",
        "guide": {"channel_id": "900003", "fallback_stream_ids": []},
      },
      {
        "num": 50,
        "name": "Steady Live",
        "stream_type": "live",
        "stream_id": 904,
        "epg_channel_id": "steady.ca",
        "category_id": "1",
        "category_name": "General",
        "direct_source": "",
        "guide": {"channel_id": "900004", "fallback_stream_ids": []},
      },
    ]
    missing_channels = [
      {
        "channel_id": "600001",
        "chno": 60,
        "channel_number": "60",
        "name": "Already Offline",
        "callsign": "OFF",
        "status": "failed_validation",
        "reason": "Offline placeholder stream",
      }
    ]
    (xt_dir / "bellhop_xtream_playlist.json").write_text(
      json.dumps(
        {
          "lineup_info": {"lineup_id": "CAN-TEST-X", "provider": "Test"},
          "server_info": {"timezone": "UTC"},
          "live_categories": [{"category_id": "1", "category_name": "General"}],
          "live_streams": streams,
          "missing_channels": missing_channels,
        }
      ),
      encoding="utf-8",
    )

    admin_acct = make_test_account(
      account_id="admin",
      email="admin@example.com",
      web_password_hash=hash_web_password("admin_pw"),
      upstream_username="up_admin",
      upstream_password="pw",
      pipeline=True,
    )
    viewer_acct = make_test_account(
      account_id="viewer",
      email="viewer@example.com",
      web_password_hash=hash_web_password("viewer_pw"),
      upstream_username="up_viewer",
      upstream_password="pw",
      pipeline=False,
    )
    auth = WebAuthManager(
      WebAuthConfig(
        accounts=(admin_acct, viewer_acct),
        secret_file=tmp_path / "session.key",
      )
    )
    failover_calls: list[tuple[str, tuple[int, ...], int | None]] = []

    async def _failover(
      cid: str, failed: tuple[int, ...], active: int | None
    ) -> tuple[bool, bool]:
      failover_calls.append((cid, failed, active))
      offline = cid in {"800001", "900003"}
      return True, offline

    next_rescan_status = "active"
    rescan_seen: list[str] = []
    tuner_was_released_before_rescan: list[bool] = []
    before_start_invoked: list[bool] = []
    app_ref: list[WebGuideApp] = []

    async def _rescan(
      cid: str,
      before_start: Callable[[], Awaitable[None]] | None = None,
    ) -> AdminChannelRescanResponseDict:
      rescan_seen.append(cid)
      ran_before = False
      if before_start is not None and next_rescan_status not in {
        "busy",
        "not_found",
      }:
        await before_start()
        ran_before = True
      before_start_invoked.append(ran_before)
      tuner_was_released_before_rescan.append(
        app_ref[0].active_tuner_for("admin") is None
      )
      return {
        "ok": next_rescan_status in {"active", "failed_validation"},
        "channel_id": cid,
        "started": next_rescan_status in {"active", "failed_validation"},
        "status": next_rescan_status,
        "probed_streams": 1 if next_rescan_status == "active" else 0,
        "probed_ok": 1 if next_rescan_status == "active" else 0,
        "probed_failed": 0,
        "previous_stream_id": None,
        "selected_stream_id": 904 if next_rescan_status == "active" else None,
        "changed": next_rescan_status == "active",
        "message": f"status={next_rescan_status}",
      }

    async def _expired_fetcher(
      _srv: str, _acct: UserAccount
    ) -> UpstreamTunerInfo:
      return UpstreamTunerInfo(
        status="Expired",
        exp_date="0",
        is_trial=False,
        active_connections=0,
        max_connections=1,
        fetched_at=time.time(),
      )

    tracker = TunerUsageTracker(
      tmp_path / "tuner.json", upstream_fetcher=_expired_fetcher
    )
    app = WebGuideApp(
      LineupGuideStore(xt_dir),
      auth=auth,
      upstream_server_url=mock.base_url,
      settle_sec=0.01,
      session_factory=mock.session_factory,
      tuner_usage=tracker,
      playback_failover_handler=_failover,
      admin_rescan_handler=_rescan,
    )
    app_ref.append(app)
    await app.startup()
    runner, port = await start_site(app.build_app(), "127.0.0.1", 0)
    base = f"http://127.0.0.1:{port}"
    try:
      # Non-admin viewer triggers failover persistence & gets 410/502.
      async with new_test_session(base) as viewer_c:
        await viewer_c.post(
          "/api/auth/login",
          json={"email": "viewer@example.com", "password": "viewer_pw"},
        )
        # Already-offline missing channel returns 410 for both TS and HLS.
        async with viewer_c.get("/api/stream/600001.ts") as r_off_ts:
          assert r_off_ts.status == 410
        async with viewer_c.get("/api/hls/600001/index.m3u8") as r_off_hls:
          assert r_off_hls.status == 410

        # Non-admin live failover: 901 black.ts -> 902 live winner.
        async with viewer_c.get("/api/stream/900001.ts") as r_win:
          assert r_win.status == 200
          body = await r_win.read()
          assert len(body) > 0
        await asyncio.sleep(0.05)
        assert failover_calls[-1] == ("900001", (901,), 902)

        # Single/last candidate returning black.ts returns 410 Gone.
        async with viewer_c.get("/api/stream/900003.ts") as r_tb:
          assert r_tb.status == 410
          assert r_tb.headers.get("X-Bellhop-Error") == "stream_offline"
          assert (await r_tb.json())["channel_offline"] is True
        async with viewer_c.get("/api/hls/800001/index.m3u8") as r_hb:
          assert r_hb.status == 410
          assert (await r_hb.json())["channel_offline"] is True

        # 7-candidate batch cap (5), rotation, accumulated persist & reset.
        hit_paths.clear()
        calls_before_b1 = len(failover_calls)
        async with viewer_c.get("/api/stream/700001.ts") as r_b1:
          assert r_b1.status == 502
          assert (await r_b1.json())["code"] == "failover_batch_exhausted"
        first_sids = [
          int(p.rsplit("/", 1)[1].split(".")[0])
          for p in hit_paths
          if "/70" in p
        ]
        assert first_sids == [700, 701, 702, 703, 704]
        assert app._failover_cursor[("default", "viewer", "700001")] == 5
        assert len(failover_calls) == calls_before_b1

        hit_paths.clear()
        async with viewer_c.get("/api/stream/700001.ts") as r_b2:
          assert r_b2.status == 502
        second_sids = [
          int(p.rsplit("/", 1)[1].split(".")[0])
          for p in hit_paths
          if "/70" in p
        ]
        assert second_sids == [705, 706]
        assert ("default", "viewer", "700001") not in app._failover_cursor
        assert failover_calls[calls_before_b1:] == [("700001", (700,), None)]

        # Repopulate cursor via batch 1, then verify snapshot reload clears it.
        hit_paths.clear()
        async with viewer_c.get("/api/stream/700001.ts") as r_b3:
          assert r_b3.status == 502
        assert app._failover_cursor[("default", "viewer", "700001")] == 5
        app._sync_failover_cursor_snapshot(
          "default", app._failover_cursor_loaded_at["default"] + 1.0
        )
        assert ("default", "viewer", "700001") not in app._failover_cursor

        # Cached Expired upstream account skips failover persistence cleanly.
        before_calls = len(failover_calls)
        await tracker.get_usage(
          mock.base_url, viewer_acct, purpose="status", force_refresh=True
        )
        assert app._is_cached_account_inactive(mock.base_url, viewer_acct)
        async with viewer_c.get("/api/stream/900003.ts") as r_exp:
          assert r_exp.status == 502
          assert r_exp.headers.get("X-Bellhop-Error") == "stream_offline"
        assert len(failover_calls) == before_calls

        # Non-admin denied on POST /api/admin/rescan/{channel_id}.
        async with viewer_c.post("/api/admin/rescan/900003", json={}) as r_forb:
          assert r_forb.status == 403

      # Admin rescan: CSRF 415, invalid ID 400, release, status mapping.
      async with new_test_session(base) as admin_c:
        await admin_c.post(
          "/api/auth/login",
          json={"email": "admin@example.com", "password": "admin_pw"},
        )
        async with admin_c.post("/api/admin/rescan/900003", data="x") as r_csrf:
          assert r_csrf.status == 415
        async with admin_c.post("/api/admin/rescan/-invalid", json={}) as r_bad:
          assert r_bad.status == 400

        # Active stream on admin account is released before rescan handler runs.
        async with admin_c.get("/api/stream/900004.ts") as r_live:
          assert r_live.status == 200
          _ = await r_live.content.read(188)
          async with admin_c.post("/api/admin/rescan/900003", json={}) as r_ok:
            assert r_ok.status == 200
            assert (await r_ok.json())["status"] == "active"
        assert tuner_was_released_before_rescan[-1] is True

        for st, expected_http in (
          ("failed_validation", 200),
          ("busy", 409),
          ("not_found", 404),
          ("error", 503),
        ):
          next_rescan_status = st
          async with admin_c.post("/api/admin/rescan/900003", json={}) as r_st:
            assert r_st.status == expected_http
        assert before_start_invoked[-3] is False
        assert before_start_invoked[-2] is False
    finally:
      await runner.cleanup()
      await app.shutdown()


@pytest.mark.asyncio
async def test_failover_account_errors_hls_edge_isolation_budget_501_and_shutdown(
  tmp_path: Path,
) -> None:
  """Cover account error guards, HLS black.ts, multi-lineup isolation & 501."""
  from bellhop.common.export_bundle import (
    LineupBundleSpec,
    MultiExportBundleReader,
  )
  from bellhop.web import relay as web_relay_mod

  ts_bytes = (bytes([0x47, 0x40, 0x00, 0x10]) + b"\xaa" * 184) * 6
  root = tmp_path / "output" / "xtream"
  la_dir = root / "lineup_a"
  lb_dir = root / "lineup_b"
  la_dir.mkdir(parents=True)
  lb_dir.mkdir(parents=True)
  edge_calls = 0

  def mock_upstream(req: web.Request) -> web.Response:
    nonlocal edge_calls
    if req.path.endswith("/video/black.ts"):
      return web.Response(
        status=200,
        headers={"Content-Type": "video/mp2t"},
        body=ts_bytes,
      )
    if req.path.endswith("/video/limit.ts"):
      return web.Response(
        status=200, headers={"Content-Type": "video/mp2t"}, body=ts_bytes
      )
    if req.path.endswith("/video/expired.ts"):
      return web.Response(
        status=200, headers={"Content-Type": "video/mp2t"}, body=ts_bytes
      )
    if req.path.endswith("/video/banned.ts"):
      return web.Response(
        status=200, headers={"Content-Type": "video/mp2t"}, body=ts_bytes
      )
    if req.path.endswith("/101.ts"):
      raise web.HTTPFound("/video/limit.ts")
    if req.path.endswith("/102.ts"):
      raise web.HTTPFound("/video/expired.ts")
    if req.path.endswith("/103.ts"):
      raise web.HTTPFound("/video/banned.ts")
    if req.path.endswith("/201.m3u8"):
      raise web.HTTPFound("/video/black.ts")
    if req.path.endswith("/301.m3u8"):
      raise web.HTTPFound("/edge/301_live.m3u8")
    if req.path.endswith("/edge/301_live.m3u8"):
      edge_calls += 1
      if edge_calls == 1:
        return web.Response(
          status=200,
          headers={"Content-Type": "application/vnd.apple.mpegurl"},
          text="#EXTM3U\n#EXTINF:4.0,\nseg1.ts\n",
        )
      return web.Response(
        status=200,
        headers={"Content-Type": "application/vnd.apple.mpegurl"},
        text="#EXTM3U\n#EXTINF:4.0,\n/video/black.ts\n",
      )
    if req.path.endswith("/401.m3u8"):
      return web.Response(
        status=200,
        headers={"Content-Type": "application/vnd.apple.mpegurl"},
        text="#EXTM3U\n#EXTINF:4.0,\n/video/black.ts\n",
      )
    if req.path.endswith("/402.m3u8"):
      return web.Response(
        status=200,
        headers={"Content-Type": "application/vnd.apple.mpegurl"},
        text="#EXTM3U\n#EXTINF:4.0,\nseg_ok.ts\n",
      )
    if req.path.endswith("/501.ts") or req.path.endswith("/502.ts"):
      raise web.HTTPFound("/video/black.ts")
    if any(req.path.endswith(f"/{n}.ts") for n in range(700, 707)):
      raise web.HTTPFound("/video/black.ts")
    return web.Response(status=404)

  def _write_bundle(
    directory: Path, lid: str, streams: list[dict[str, object]]
  ) -> None:
    (directory / "bellhop_xtream_playlist.json").write_text(
      json.dumps(
        {
          "lineup_info": {"lineup_id": lid, "provider": "Test"},
          "server_info": {"timezone": "UTC"},
          "live_categories": [{"category_id": "1", "category_name": "General"}],
          "live_streams": streams,
          "missing_channels": [],
        }
      ),
      encoding="utf-8",
    )

  streams_a: list[dict[str, object]] = [
    {
      "num": 1,
      "name": "Limit",
      "stream_type": "live",
      "stream_id": 101,
      "epg_channel_id": "lim.ca",
      "category_id": "1",
      "category_name": "General",
      "direct_source": "",
      "guide": {"channel_id": "101001", "fallback_stream_ids": []},
    },
    {
      "num": 2,
      "name": "Expired",
      "stream_type": "live",
      "stream_id": 102,
      "epg_channel_id": "exp.ca",
      "category_id": "1",
      "category_name": "General",
      "direct_source": "",
      "guide": {"channel_id": "102001", "fallback_stream_ids": []},
    },
    {
      "num": 3,
      "name": "Banned",
      "stream_type": "live",
      "stream_id": 103,
      "epg_channel_id": "ban.ca",
      "category_id": "1",
      "category_name": "General",
      "direct_source": "",
      "guide": {"channel_id": "103001", "fallback_stream_ids": []},
    },
    {
      "num": 4,
      "name": "HLS 302 Black",
      "stream_type": "live",
      "stream_id": 201,
      "epg_channel_id": "h302.ca",
      "category_id": "1",
      "category_name": "General",
      "direct_source": "",
      "guide": {"channel_id": "201001", "fallback_stream_ids": []},
    },
    {
      "num": 5,
      "name": "HLS Edge Turns Black",
      "stream_type": "live",
      "stream_id": 301,
      "epg_channel_id": "edge.ca",
      "category_id": "1",
      "category_name": "General",
      "direct_source": "",
      "guide": {"channel_id": "301001", "fallback_stream_ids": []},
    },
    {
      "num": 6,
      "name": "HLS Failover Win",
      "stream_type": "live",
      "stream_id": 401,
      "epg_channel_id": "hwin.ca",
      "category_id": "1",
      "category_name": "General",
      "direct_source": "",
      "guide": {"channel_id": "401001", "fallback_stream_ids": [402]},
    },
    {
      "num": 7,
      "name": "Budget Cap",
      "stream_type": "live",
      "stream_id": 501,
      "epg_channel_id": "bcap.ca",
      "category_id": "1",
      "category_name": "General",
      "direct_source": "",
      "guide": {"channel_id": "501001", "fallback_stream_ids": [502]},
    },
    {
      "num": 8,
      "name": "All 7 Black",
      "stream_type": "live",
      "stream_id": 700,
      "epg_channel_id": "allblk.ca",
      "category_id": "1",
      "category_name": "General",
      "direct_source": "",
      "guide": {
        "channel_id": "700001",
        "fallback_stream_ids": [701, 702, 703, 704, 705, 706],
      },
    },
  ]
  _write_bundle(la_dir, "CAN-A-X", streams_a)
  _write_bundle(lb_dir, "CAN-B-X", streams_a)

  reader = MultiExportBundleReader(
    [
      LineupBundleSpec(
        key="lineup_a",
        label="Lineup A",
        lineup_id="CAN-A-X",
        xtream_dir=la_dir,
        is_default=True,
      ),
      LineupBundleSpec(
        key="lineup_b",
        label="Lineup B",
        lineup_id="CAN-B-X",
        xtream_dir=lb_dir,
        is_default=False,
      ),
    ]
  )
  admin_acct = make_test_account(
    account_id="admin",
    email="admin@example.com",
    web_password_hash=hash_web_password("admin_pw"),
    upstream_username="up_admin",
    upstream_password="pw",
    pipeline=True,
  )
  viewer_acct = make_test_account(
    account_id="viewer",
    email="viewer@example.com",
    web_password_hash=hash_web_password("viewer_pw"),
    upstream_username="up_viewer",
    upstream_password="pw",
    pipeline=False,
  )
  auth = WebAuthManager(
    WebAuthConfig(
      accounts=(admin_acct, viewer_acct),
      secret_file=tmp_path / "session2.key",
    )
  )
  failover_calls: list[tuple[str, tuple[int, ...], int | None]] = []
  gate_event = asyncio.Event()
  cancelled_flag: list[bool] = []

  async def _failover(
    cid: str, failed: tuple[int, ...], active: int | None
  ) -> tuple[bool, bool]:
    failover_calls.append((cid, failed, active))
    if cid == "999999":
      try:
        await gate_event.wait()
      except asyncio.CancelledError:
        cancelled_flag.append(True)
        raise
    return True, cid in {"201001", "301001", "700001"}

  clock_now = [100.0]
  async with MockHttpServer(mock_upstream) as mock:
    app = WebGuideApp(
      LineupGuideStore(multi_reader=reader),
      auth=auth,
      upstream_server_url=mock.base_url,
      settle_sec=0.0,
      session_factory=mock.session_factory,
      playback_failover_handler=_failover,
      admin_rescan_handler=None,
      clock=lambda: clock_now[0],
    )
    await app.startup()
    runner, port = await start_site(app.build_app(), "127.0.0.1", 0)
    base = f"http://127.0.0.1:{port}"
    try:
      async with new_test_session(base) as c:
        await c.post(
          "/api/auth/login",
          json={"email": "admin@example.com", "password": "admin_pw"},
        )
        # 1. Account error placeholders (/limit.ts, /expired.ts, /banned.ts)
        #    never persist global failure or return 410.
        for cid in ("101001", "102001", "103001"):
          async with c.get(f"/api/stream/{cid}.ts") as r:
            assert r.status == 502
        await asyncio.sleep(0.03)
        assert failover_calls == []

        # 2. HLS 302 redirect to /black.ts caught before #EXTM3U check -> 410.
        failover_calls.clear()
        async with c.get("/api/hls/201001/index.m3u8") as r_h302:
          assert r_h302.status == 410
        assert failover_calls == [("201001", (201,), None)]

        # 3. Cached HLS edge_url returning /black.ts -> 410 and releases tuner.
        failover_calls.clear()
        async with c.get("/api/hls/301001/index.m3u8") as r_e1:
          assert r_e1.status == 200
        assert app.active_tuner_for("admin") is not None
        async with c.get("/api/hls/301001/index.m3u8") as r_e2:
          assert r_e2.status == 410
        assert app.active_tuner_for("admin") is None

        # 4. HLS live failover winner persistence.
        failover_calls.clear()
        async with c.get("/api/hls/401001/index.m3u8") as r_hwin:
          assert r_hwin.status == 200
        await asyncio.sleep(0.05)
        assert failover_calls == [("401001", (401,), 402)]

        # 5. All-7-black batch-2 exhaustion returns 410 Gone, persists all
        #    7 SIDs once, and clears cursor.
        failover_calls.clear()
        async with c.get("/api/stream/700001.ts?lineup=lineup_a") as r_7b1:
          assert r_7b1.status == 502
        assert app._failover_cursor[("lineup_a", "admin", "700001")] == 5
        assert failover_calls == []
        async with c.get("/api/stream/700001.ts?lineup=lineup_a") as r_7b2:
          assert r_7b2.status == 410
        assert ("lineup_a", "admin", "700001") not in app._failover_cursor
        assert failover_calls == [
          ("700001", (700, 701, 702, 703, 704, 705, 706), None)
        ]

        # 6. Multi-lineup & per-account cursor isolation.
        app._failover_cursor[("lineup_a", "admin", "700001")] = 5
        app._failover_cursor[("lineup_a", "viewer", "700001")] = 5
        app._failover_cursor[("lineup_b", "admin", "700001")] = 5
        app._failover_cursor_loaded_at["lineup_a"] = 1.0
        app._failover_cursor_loaded_at["lineup_b"] = 1.0
        app._sync_failover_cursor_snapshot("lineup_a", 2.0)
        assert ("lineup_a", "admin", "700001") not in app._failover_cursor
        assert ("lineup_a", "viewer", "700001") not in app._failover_cursor
        assert ("lineup_b", "admin", "700001") in app._failover_cursor

        # 7. PLAYBACK_FAILOVER_TIME_BUDGET_SEC stops probing extra candidates.
        failover_calls.clear()
        orig_budget = web_relay_mod.PLAYBACK_FAILOVER_TIME_BUDGET_SEC
        web_relay_mod.PLAYBACK_FAILOVER_TIME_BUDGET_SEC = 0.0
        try:
          async with c.get("/api/stream/501001.ts?lineup=lineup_a") as r_bud:
            assert r_bud.status == 502
        finally:
          web_relay_mod.PLAYBACK_FAILOVER_TIME_BUDGET_SEC = orig_budget
        # Deferred until batch exhausts remaining candidates.
        assert failover_calls == []
        assert app._failover_batch_failed_sids[
          ("lineup_a", "admin", "501001")
        ] == [501]

        # 8. Missing admin_rescan_handler returns 501.
        async with c.post("/api/admin/rescan/900003", json={}) as r_501:
          assert r_501.status == 501

        # 9. shutdown() cancels pending _failover_tasks cleanly.
        app._spawn_failover_task(_failover("999999", (1,), None))
        await asyncio.sleep(0.01)
    finally:
      await runner.cleanup()
      await app.shutdown()
    assert cancelled_flag == [True]


@pytest.mark.asyncio
async def test_admin_rescan_failed_endpoint_auth_csrf_501_202_and_409(
  tmp_path: Path,
) -> None:
  """Cover POST /api/admin/rescan-failed guards and conditional release."""
  ts_bytes = (bytes([0x47, 0x40, 0x00, 0x10]) + b"\xaa" * 184) * 6
  xt_dir = tmp_path / "output" / "xtream"
  xt_dir.mkdir(parents=True)
  (xt_dir / "bellhop_xtream_playlist.json").write_text(
    json.dumps(
      {
        "lineup_info": {"lineup_id": "CAN-TEST-X", "provider": "Test"},
        "server_info": {"timezone": "UTC"},
        "live_categories": [{"category_id": "1", "category_name": "General"}],
        "live_streams": [
          {
            "num": 10,
            "name": "Steady Live",
            "stream_type": "live",
            "stream_id": 904,
            "epg_channel_id": "steady.ca",
            "category_id": "1",
            "category_name": "General",
            "direct_source": "",
            "guide": {"channel_id": "900004", "fallback_stream_ids": []},
          }
        ],
        "missing_channels": [],
      }
    ),
    encoding="utf-8",
  )

  stop_live = asyncio.Event()

  async def mock_upstream(req: web.Request) -> web.StreamResponse:
    if req.path.endswith("/904.ts"):
      resp = web.StreamResponse(
        status=200, headers={"Content-Type": "video/mp2t"}
      )
      await resp.prepare(req)
      await resp.write(ts_bytes)
      with suppress(TimeoutError, ConnectionError):
        await asyncio.wait_for(stop_live.wait(), timeout=2.0)
      return resp
    return web.Response(status=404)

  admin_acct = make_test_account(
    account_id="admin",
    email="admin@example.com",
    web_password_hash=hash_web_password("admin_pw"),
    upstream_username="up_admin",
    upstream_password="pw",
    pipeline=True,
  )
  viewer_acct = make_test_account(
    account_id="viewer",
    email="viewer@example.com",
    web_password_hash=hash_web_password("viewer_pw"),
    upstream_username="up_viewer",
    upstream_password="pw",
    pipeline=False,
  )
  auth = WebAuthManager(
    WebAuthConfig(
      accounts=(admin_acct, viewer_acct),
      secret_file=tmp_path / "session.key",
    )
  )

  async with MockHttpServer(mock_upstream) as mock:
    # 1. Missing handler returns 501.
    app_501 = WebGuideApp(
      LineupGuideStore(xt_dir),
      auth=auth,
      upstream_server_url=mock.base_url,
      settle_sec=0.0,
      session_factory=mock.session_factory,
    )
    await app_501.startup()
    r501, p501 = await start_site(app_501.build_app(), "127.0.0.1", 0)
    try:
      async with new_test_session(f"http://127.0.0.1:{p501}") as c:
        await c.post(
          "/api/auth/login",
          json={"email": "admin@example.com", "password": "admin_pw"},
        )
        async with c.post("/api/admin/rescan-failed", json={}) as resp:
          assert resp.status == 501
    finally:
      await r501.cleanup()
      await app_501.shutdown()

    # 2. Wired handler: 403 viewer, 415 non-JSON, 409 keeps tuner, 202 releases.
    next_result = (False, "No currently failed channels to rescan.")
    call_before_start = False
    app_ref: list[WebGuideApp] = []
    tuner_released_before_go: list[bool] = []

    async def _trigger(
      before_start: Any = None,
    ) -> tuple[bool, str]:
      if call_before_start and before_start is not None:
        await before_start()
        tuner_released_before_go.append(
          app_ref[0].active_tuner_for("admin") is None
        )
      return next_result

    app = WebGuideApp(
      LineupGuideStore(xt_dir),
      auth=auth,
      upstream_server_url=mock.base_url,
      settle_sec=0.0,
      session_factory=mock.session_factory,
      admin_rescan_failed_trigger=_trigger,
    )
    app_ref.append(app)
    await app.startup()
    runner, port = await start_site(app.build_app(), "127.0.0.1", 0)
    base = f"http://127.0.0.1:{port}"
    try:
      async with new_test_session(base) as viewer_c:
        await viewer_c.post(
          "/api/auth/login",
          json={"email": "viewer@example.com", "password": "viewer_pw"},
        )
        async with viewer_c.post("/api/admin/rescan-failed", json={}) as r403:
          assert r403.status == 403

      async with new_test_session(base) as admin_c:
        await admin_c.post(
          "/api/auth/login",
          json={"email": "admin@example.com", "password": "admin_pw"},
        )
        async with admin_c.post("/api/admin/rescan-failed", data="x") as r415:
          assert r415.status == 415

        async with admin_c.get("/api/stream/900004.ts") as r_live:
          assert r_live.status == 200
          _ = await r_live.content.read(188)
          assert app.active_tuner_for("admin") is not None

          # 409 conflict must NOT release active admin tuner.
          async with admin_c.post("/api/admin/rescan-failed", json={}) as r409:
            assert r409.status == 409
          assert app.active_tuner_for("admin") is not None

          # 202 accepted invokes before_start and releases active admin tuner.
          call_before_start = True
          next_result = (True, "Rescanning 2 failed channels (3 streams).")
          async with admin_c.post("/api/admin/rescan-failed", json={}) as r202:
            assert r202.status == 202
            body = await r202.json()
            assert body["ok"] is True
            assert body["started"] is True
          assert tuner_released_before_go == [True]
          stop_live.set()
    finally:
      stop_live.set()
      await runner.cleanup()
      await app.shutdown()


@pytest.mark.asyncio
async def test_audit_elevation_epg_cooldown_cross_lineup_chno_and_hls_account_error(
  tmp_path: Path,
  caplog: pytest.LogCaptureFixture,
) -> None:
  """Cover audit elevation, EPG 429 cooldown, chno isolation & HLS errors."""
  from bellhop.common.api_contracts import EpgStatusDict
  from bellhop.common.export_bundle import (
    LineupBundleSpec,
    MultiExportBundleReader,
  )
  from bellhop.common.logging_utils import emit_audit_event
  from bellhop.common.text_utils import has_account_error_marker
  from bellhop.web.tuner import TunerSessionManager

  # 1. Admin rescan audit events emit at WARNING (logged under "failures").
  with caplog.at_level(logging.WARNING, logger=AUDIT_LOGGER_NAME):
    emit_audit_event(
      outcome="ok",
      event="admin_rescan_failed_triggered",
      surface="web_admin",
      ip="192.0.2.10",
      account_id="admin",
    )
    emit_audit_event(
      outcome="ok",
      event="admin_channel_rescan",
      surface="web_admin",
      ip="192.0.2.10",
      account_id="admin",
    )
  assert any(
    "admin_rescan_failed_triggered" in rec.getMessage()
    for rec in caplog.records
  )
  assert any(
    "admin_channel_rescan" in rec.getMessage() for rec in caplog.records
  )

  # 2. HLS manifest account-error marker detection.
  assert has_account_error_marker("#EXTM3U\n/video/limit.ts\n") is True
  assert has_account_error_marker("#EXTM3U\nseg1.ts\n") is False

  # 3. Preempted HLS poll returns (None, False) without poisoning _wait_ticket.
  tm = TunerSessionManager(settle_sec=0.05)
  s1, acquired1 = await tm.acquire_or_renew_hls(
    chno=1,
    channel_name="One",
    channel_id="ch-1",
    client_id="c1",
    tune_token="tok-old",
  )
  assert s1 is not None and acquired1 is True
  await tm.release_all()
  assert tm.active_session_id(mode="hls", channel_id="ch-1") == ""
  ticket_before = tm._wait_ticket
  stale, acquired_stale = await tm.acquire_or_renew_hls(
    chno=1,
    channel_name="One",
    channel_id="ch-1",
    client_id="c1",
    tune_token="tok-old",
  )
  assert stale is None and acquired_stale is False
  assert tm._wait_ticket == ticket_before

  # 4. EPG manual refresh 30s cooldown & cross-lineup numeric chno isolation.
  la = tmp_path / "out" / "a"
  lb = tmp_path / "out" / "b"
  la.mkdir(parents=True)
  lb.mkdir(parents=True)
  for d, lid, missing in (
    (la, "CAN-0000001-A", []),
    (
      lb,
      "CAN-0000002-B",
      [
        {
          "chno": 108,
          "name": "Other Lineup Dead",
          "channel_id": "other-108",
          "status": "failed_validation",
          "reason": "dead",
        }
      ],
    ),
  ):
    (d / "bellhop_xtream_playlist.json").write_text(
      json.dumps(
        {
          "lineup_info": {"lineup_id": lid, "provider": "Test"},
          "server_info": {"timezone": "UTC"},
          "live_categories": [{"category_id": "1", "category_name": "All"}],
          "live_streams": [],
          "missing_channels": missing,
        }
      ),
      encoding="utf-8",
    )
  multi = MultiExportBundleReader(
    [
      LineupBundleSpec("a", "A", "CAN-0000001-A", la, is_default=True),
      LineupBundleSpec("b", "B", "CAN-0000002-B", lb, is_default=False),
    ]
  )
  now_ref = [1000.0]

  class _StubRefresher(EpgRefreshService):
    def __init__(self, st: LineupGuideStore) -> None:
      super().__init__(st, EpgRefreshConfig(enabled=False))
      self.calls = 0

    def status_dict(self, *, now_ts: int | None = None) -> EpgStatusDict:
      _ = now_ts
      return {
        "enabled": True,
        "configured": True,
        "refreshing": False,
        "state": "ok",
        "last_updated": None,
        "last_attempt": None,
        "last_reason": "manual",
        "last_error": None,
        "program_count": 1,
        "active_program_count": 1,
        "channels_with_epg": 1,
        "max_stop_timestamp": 0,
        "refresh_hours": 6.0,
      }

    async def refresh_now(
      self, *, force: bool = False, reason: str = "manual"
    ) -> EpgStatusDict:
      _ = force, reason
      self.calls += 1
      return self.status_dict()

  store_ab = LineupGuideStore(multi_reader=multi)
  refresher = _StubRefresher(store_ab)
  acct = make_test_account(
    account_id="admin",
    email="admin@example.com",
    web_password_hash=hash_web_password("pw"),
    pipeline=True,
  )
  auth = WebAuthManager(
    WebAuthConfig(accounts=(acct,), secret_file=tmp_path / "sec.key")
  )
  app = WebGuideApp(
    store_ab,
    auth=auth,
    epg_refresher=refresher,
    clock=lambda: now_ref[0],
  )
  await app.startup()
  runner, port = await start_site(app.build_app(), "127.0.0.1", 0)
  try:
    async with new_test_session(f"http://127.0.0.1:{port}") as cli:
      await cli.post(
        "/api/auth/login",
        json={"email": "admin@example.com", "password": "pw"},
      )
      # Cross-lineup numeric 108 must return 404, not lineup B's 410.
      async with cli.get("/api/stream/108.ts") as r_108:
        assert r_108.status == 404
      # First manual EPG refresh succeeds; immediate retry hits 429 cooldown.
      async with cli.post("/api/epg/refresh") as r_ok:
        assert r_ok.status == 200
      async with cli.post("/api/epg/refresh") as r_429:
        assert r_429.status == 429
        assert int(r_429.headers["Retry-After"]) >= 1
      now_ref[0] += 31.0
      async with cli.post("/api/epg/refresh") as r_ok2:
        assert r_ok2.status == 200
      assert refresher.calls == 2
  finally:
    await runner.cleanup()
    await app.shutdown()


def test_web_server_module_split_is_acyclic() -> None:
  """Verify acyclic imports and re-exports across split web modules."""
  import ast

  import bellhop.web.server as server_mod

  web_dir = Path(__file__).resolve().parents[1] / "src" / "bellhop" / "web"

  def _imported_web_siblings(module_stem: str) -> set[str]:
    path = web_dir / f"{module_stem}.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    siblings: set[str] = set()
    for node in ast.walk(tree):
      if isinstance(node, ast.ImportFrom) and node.module:
        if node.module.startswith("bellhop.web."):
          siblings.add(node.module.split(".")[2])
      elif isinstance(node, ast.Import):
        for alias in node.names:
          if alias.name.startswith("bellhop.web."):
            siblings.add(alias.name.split(".")[2])
    return siblings

  assert not (
    _imported_web_siblings("http_helpers")
    & {"server", "admin", "admin_accounts", "auth_routes", "relay"}
  )
  for sibling in ("admin", "auth_routes", "relay"):
    forbidden = {"server", "admin", "admin_accounts", "auth_routes", "relay"}
    assert not (_imported_web_siblings(sibling) & forbidden), (
      f"{sibling}.py must not import {forbidden}"
    )
  assert not (
    _imported_web_siblings("admin_accounts") & {"server", "relay", "admin"}
  )

  for sym in (
    "ActiveTunerSession",
    "TunerActiveInfoDict",
    "TunerSessionManager",
    "WebGuideApp",
    "detect_device_ip",
    "rewrite_hls_manifest",
    "MANUAL_REFRESH_COOLDOWN_SEC",
    "EPG_MANUAL_REFRESH_COOLDOWN_SEC",
    "RESET_REQUEST_IP_MAX",
    "RESET_REQUEST_IP_WINDOW_SEC",
    "RESET_ACCOUNT_COOLDOWN_SEC",
    "RESET_ACCOUNT_WINDOW_MAX",
    "RESET_ACCOUNT_WINDOW_SEC",
    "HLS_TUNER_CLAIM_TTL_SEC",
    "PLAYBACK_FAILOVER_MAX_CANDIDATES",
    "PLAYBACK_FAILOVER_TIME_BUDGET_SEC",
    "PLAYBACK_OFFLINE_WAIT_TIMEOUT_SEC",
  ):
    assert hasattr(server_mod, sym), f"Missing re-export {sym}"


def test_account_activity_store_permissions_lifecycle_and_corruption(
  tmp_path: Path,
) -> None:
  """Verify AccountActivityStore `0600` persistence, transitions, & recovery."""
  path = tmp_path / ACCOUNT_ACTIVITY_FILENAME
  store = AccountActivityStore(path)
  store.record_invite("guest", sent_at=1000, expires_at=2000)
  assert stat.S_IMODE(path.stat().st_mode) == 0o600

  long_label = " 101 - " + ("A" * 150)
  store.record_xtream_redirect("guest", long_label, now_ts=1100)
  store.record_xtream_redirect("guest", "   ", now_ts=1200)

  reloaded = AccountActivityStore(path)
  rec = reloaded.get("guest")
  assert rec.invite_pending is True
  assert rec.invite_sent_at == 1000
  assert rec.invite_expires_at == 2000
  assert rec.last_xtream_channel is not None
  assert len(rec.last_xtream_channel) == 120
  assert rec.last_xtream_at == 1100

  after_login = reloaded.record_login("guest", now_ts=1500)
  assert after_login.invite_pending is False
  assert after_login.invite_sent_at is None
  assert after_login.invite_expires_at is None
  assert after_login.last_login_at == 1500
  assert after_login.last_xtream_channel == rec.last_xtream_channel

  reloaded.delete("guest")
  assert AccountActivityStore(path).snapshot() == {}

  path.write_text("{not valid json", encoding="utf-8")
  corrupt_store = AccountActivityStore(path)
  assert corrupt_store.get("guest").is_empty()


async def test_xtream_auth_error_distinguishes_invalid_from_unreachable() -> (
  None
):
  """Distinguish explicit `auth=0` rejections from upstream HTTP errors."""
  calls: dict[str, int] = {}

  async def _handler(request: web.Request) -> web.StreamResponse:
    user = request.query.get("username", "")
    calls[user] = calls.get(user, 0) + 1
    if user == "ok_user" or (user == "flaky_user" and calls[user] >= 2):
      return web.json_response(
        {
          "user_info": {
            "auth": 1,
            "status": "Active",
            "exp_date": str(int(time.time()) + 30 * 86400),
            "is_trial": "0",
            "active_cons": "0",
            "max_connections": "2",
            "allowed_output_formats": ["ts", "m3u8"],
          }
        }
      )
    if user == "flaky_user":
      return web.Response(status=404, text="burst rate limit")
    if user == "bad_user":
      return web.json_response({"user_info": {"auth": 0}})
    return web.Response(status=500, text="boom")

  async with MockHttpServer(_handler) as upstream:
    fetcher = make_upstream_tuner_fetcher(timeout_sec=2.0, retry_delay_sec=0.01)

    ok_acct = make_test_account(
      upstream_username="ok_user", upstream_password="pw"
    )
    flaky_acct = make_test_account(
      upstream_username="flaky_user", upstream_password="pw"
    )
    bad_acct = make_test_account(
      upstream_username="bad_user", upstream_password="pw"
    )
    err_acct = make_test_account(
      upstream_username="err_user", upstream_password="pw"
    )

    ok_info = await fetcher(upstream.base_url, ok_acct)
    assert ok_info is not None
    assert ok_info.status == "Active"
    assert ok_info.max_connections == 2

    # Transient HTTP 404 recovers cleanly on single retry.
    flaky_info = await fetcher(upstream.base_url, flaky_acct)
    assert flaky_info is not None
    assert flaky_info.status == "Active"
    assert calls["flaky_user"] == 2

    # Explicit auth=0 is never retried.
    bad_info = await fetcher(upstream.base_url, bad_acct)
    assert bad_info is not None
    assert bad_info.status == "Invalid"
    assert calls["bad_user"] == 1

    assert await fetcher(upstream.base_url, err_acct) is None
    assert calls["err_user"] == 2

    v_ok, v_ok_info, v_ok_msg = await validate_upstream_credentials(
      upstream.base_url, "ok_user", "pw", timeout_sec=2.0
    )
    assert v_ok is True
    assert v_ok_info is not None
    assert v_ok_info.max_connections == 2
    assert v_ok_msg == ""

    v_bad, v_bad_info, v_bad_msg = await validate_upstream_credentials(
      upstream.base_url, "bad_user", "pw", timeout_sec=2.0
    )
    assert v_bad is False
    assert v_bad_info is not None
    assert v_bad_info.status == "Invalid"
    assert "authentication failed" in v_bad_msg.lower()

    v_err, v_err_info, v_err_msg = await validate_upstream_credentials(
      upstream.base_url, "err_user", "pw", timeout_sec=2.0
    )
    assert v_err is False
    assert v_err_info is None
    assert "500" in v_err_msg


async def test_admin_page_guards_and_dedicated_routes(
  tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
  """Verify `/admin` redirects unauthenticated & non-admin users properly."""
  xt_dir = tmp_path / "out" / "xtream"
  write_minimal_xtream_export(xt_dir)
  store = LineupGuideStore(xt_dir)
  admin_acct = make_test_account(
    account_id="admin",
    email="admin@example.com",
    web_password_hash=TEST_PASSWORD_HASH,
    xtream_username="admuser1",
    xtream_password="admpass1",
    upstream_username="up_adm",
    upstream_password="pw",
    pipeline=True,
  )
  viewer_acct = make_test_account(
    account_id="viewer",
    email="viewer@example.com",
    web_password_hash=TEST_PASSWORD_HASH,
    xtream_username="vwruser1",
    xtream_password="vwrpass1",
    upstream_username="up_vwr",
    upstream_password="pw",
    pipeline=False,
  )
  auth = WebAuthManager(
    WebAuthConfig(
      accounts=(admin_acct, viewer_acct),
      secret_file=tmp_path / "sec.key",
    )
  )
  app = WebGuideApp(store, auth=auth)
  await app.startup()
  runner, port = await start_site(app.build_app(), "127.0.0.1", 0)
  try:
    async with new_test_session(f"http://127.0.0.1:{port}") as anon:
      for path, expected_next in (
        ("/admin", "/login?next=%2Fadmin"),
        ("/admin/", "/login?next=%2Fadmin%2F"),
      ):
        async with anon.get(path, allow_redirects=False) as resp:
          assert resp.status == 302
          assert resp.headers["Location"] == expected_next

    async with new_test_session(f"http://127.0.0.1:{port}") as vwr:
      await vwr.post(
        "/api/auth/login",
        json={"email": "viewer@example.com", "password": TEST_WEB_PASSWORD},
      )
      with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER_NAME):
        async with vwr.get("/admin", allow_redirects=False) as resp:
          assert resp.status == 302
          assert resp.headers["Location"] == "/"
      assert any("admin_forbidden" in r.getMessage() for r in caplog.records)

    async with new_test_session(f"http://127.0.0.1:{port}") as adm:
      await adm.post(
        "/api/auth/login",
        json={"email": "admin@example.com", "password": TEST_WEB_PASSWORD},
      )
      async with adm.get("/admin", allow_redirects=False) as resp:
        assert resp.status == 200
        body = await resp.text()
        assert "admin-accounts-slot" in body
        assert "Bellhop — Admin Console" in body
        assert "admin-open-invite-top-btn" not in body
        assert "inv-toggle-pass-btn" in body
        assert "inv-send-email" in body
        assert "edit-reset-result" in body
  finally:
    await runner.cleanup()
    await app.shutdown()


async def test_admin_accounts_full_lifecycle_invite_reveal_teardown_and_contracts(
  tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
  """Exercise `/api/admin/accounts*`, invite acceptance, reveal & teardown."""
  now = int(time.time())
  up_db: dict[str, tuple[str, str, str | None, int]] = {
    "up_admin": ("pw_admin", "Active", str(now + 45 * 86400), 2),
    "up_viewer": ("pw_viewer", "Active", str(now + 5 * 86400), 1),
    "up_expired": ("pw_exp", "Active", str(now - 3600), 1),
    "up_guest": ("pw_guest", "Active", str(now + 60 * 86400), 1),
    "up_guest2": ("pw_guest2", "Active", str(now + 60 * 86400), 1),
    "up_guest3": ("pw_guest3", "Active", str(now + 60 * 86400), 1),
    "up_guest_skip": ("pw_guest_skip", "Active", str(now + 60 * 86400), 1),
  }

  async def _player_api(request: web.Request) -> web.StreamResponse:
    user = request.query.get("username", "")
    pw = request.query.get("password", "")
    entry = up_db.get(user)
    if entry is None or entry[0] != pw:
      return web.json_response({"user_info": {"auth": 0}})
    _exp_pw, status, exp_date, max_cons = entry
    return web.json_response(
      {
        "user_info": {
          "auth": 1,
          "status": status,
          "exp_date": exp_date or "",
          "is_trial": "0",
          "active_cons": "0",
          "max_connections": str(max_cons),
          "allowed_output_formats": ["ts", "m3u8"],
        }
      }
    )

  async def _live_ts(request: web.Request) -> web.StreamResponse:
    resp = web.StreamResponse(
      status=200, headers={"Content-Type": "video/mp2t"}
    )
    await resp.prepare(request)
    pkt = make_mpegts_packet(0x41, count=4)
    try:
      while True:
        await resp.write(pkt)
        await asyncio.sleep(0.05)
    except (ConnectionResetError, asyncio.CancelledError):
      return resp

  def _extract_token(invite_url: str) -> str:
    parsed = urlsplit(invite_url)
    assert parsed.path == "/accept-invite"
    toks = parse_qs(parsed.query).get("token")
    assert toks and toks[0]
    return toks[0]

  async def _upstream_dispatch(request: web.Request) -> web.StreamResponse:
    if request.path == "/player_api.php":
      return await _player_api(request)
    if request.path.startswith("/live/") and request.path.endswith(".ts"):
      return await _live_ts(request)
    return web.Response(status=404)

  async with MockHttpServer(_upstream_dispatch) as upstream:
    out_dir = tmp_path / "output" / "xtream" / "bell"
    write_minimal_xtream_export(out_dir)
    creds_path = tmp_path / "credentials.yaml"
    creds_path.write_text(
      "accounts:\n"
      "  admin:\n"
      "    email: 'admin@example.com'\n"
      f"    web_password_hash: '{TEST_PASSWORD_HASH}'\n"
      "    xtream_username: 'admuser1'\n"
      "    xtream_password: 'admpass1'\n"
      "    upstream_username: 'up_admin'\n"
      "    upstream_password: 'pw_admin'\n"
      "    pipeline: true\n"
      "  viewer:\n"
      "    email: 'viewer@example.com'\n"
      f"    web_password_hash: '{TEST_PASSWORD_HASH}'\n"
      "    xtream_username: 'vwruser1'\n"
      "    xtream_password: 'vwrpass1'\n"
      "    upstream_username: 'up_viewer'\n"
      "    upstream_password: 'pw_viewer'\n"
      "    pipeline: false\n",
      encoding="utf-8",
    )
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
      f'credentials_file: "{creds_path}"\n'
      "paths:\n"
      f'  state_dir: "{tmp_path / "state"}"\n'
      f'  cache_dir: "{tmp_path / "cache"}"\n'
      f'  xtream_output_dir: "{tmp_path / "output" / "xtream"}"\n'
      "upstream_xtream:\n"
      f'  server_url: "{upstream.base_url}"\n'
      "pipeline:\n"
      "  default_lineup: bell\n"
      "  lineups:\n"
      "    bell:\n"
      "      lineup_id: 'CAN-0000001-X'\n"
      "  validation:\n"
      "    enabled: false\n"
      "web_server:\n"
      "  enabled: true\n"
      "  host: '127.0.0.1'\n"
      "  port: 0\n"
      "  tuner_settle_ms: 0\n"
      "xtream_server:\n"
      "  enabled: true\n"
      "schedule:\n"
      "  enabled: false\n",
      encoding="utf-8",
    )
    cfg = load_config(cfg_path, persist_credential_updates=False)
    sender = DummyEmailSender()
    srv = UnifiedServeServer.from_config(cfg, email_sender=sender)
    await srv.start()
    base = f"http://127.0.0.1:{srv.bound_port}"
    assert srv.web_app is not None
    try:
      async with (
        new_test_session(base) as adm,
        new_test_session(base) as vwr,
        new_test_session(base) as anon,
      ):
        await adm.post(
          "/api/auth/login",
          json={"email": "admin@example.com", "password": TEST_WEB_PASSWORD},
        )
        await vwr.post(
          "/api/auth/login",
          json={"email": "viewer@example.com", "password": TEST_WEB_PASSWORD},
        )

        # Viewer gets 403 on admin accounts endpoints.
        async with vwr.get("/api/admin/accounts") as r_forb:
          assert r_forb.status == 403
        async with vwr.post(
          "/api/admin/accounts/viewer/reveal",
          json={"field": "xtream_password"},
        ) as r_rev_forb:
          assert r_rev_forb.status == 403

        # Trigger an Xtream redirect to verify last_xtream_channel tracking.
        async with anon.get(
          "/live/vwruser1/vwrpass1/410101.ts", allow_redirects=False
        ) as r_redir:
          assert r_redir.status == 302

        # List accounts: auto-validated health, no secret leakage.
        async with adm.get("/api/admin/accounts?refresh=1") as r_list:
          assert r_list.status == 200
          list_data = await r_list.json()
        validate_typed_dict_payload(list_data, AdminAccountsListResponseDict)
        assert list_data["writable"] is True
        assert list_data["email_configured"] is True
        raw_text = json.dumps(list_data)
        for secret in ("pw_admin", "pw_viewer", "admpass1", "vwrpass1"):
          assert secret not in raw_text
        by_id = {row["account_id"]: row for row in list_data["accounts"]}
        assert by_id["admin"]["upstream_validity"] == "ok"
        assert by_id["admin"]["last_login_at"] is not None
        assert by_id["viewer"]["upstream_validity"] == "expiring_soon"
        assert by_id["viewer"]["last_xtream_channel"] is not None

        # CSRF checks on mutating endpoints.
        async with adm.post(
          "/api/admin/accounts/validate-upstream",
          json={"upstream_username": "up_guest", "upstream_password": "pw"},
          headers={"Origin": "https://evil.example"},
        ) as r_csrf_orig:
          assert r_csrf_orig.status == 403
        async with adm.post(
          "/api/admin/accounts/viewer/rotate-xtream",
          data="not-json",
          headers={"Content-Type": "text/plain"},
        ) as r_csrf_ct:
          assert r_csrf_ct.status == 415

        # validate-upstream: valid, auth=0, expired, duplicate, blank fallback.
        for req_body, exp_valid, exp_validity, exp_dup in (
          (
            {"upstream_username": "up_guest", "upstream_password": "pw_guest"},
            True,
            "ok",
            False,
          ),
          (
            {"upstream_username": "up_guest", "upstream_password": "wrong"},
            False,
            "invalid",
            False,
          ),
          (
            {"upstream_username": "up_expired", "upstream_password": "pw_exp"},
            False,
            "expired",
            False,
          ),
          (
            {
              "upstream_username": "up_viewer",
              "upstream_password": "pw_viewer",
            },
            False,
            "expiring_soon",
            True,
          ),
          (
            {
              "upstream_username": "up_viewer",
              "upstream_password": "",
              "exclude_account_id": "viewer",
            },
            True,
            "expiring_soon",
            False,
          ),
        ):
          async with adm.post(
            "/api/admin/accounts/validate-upstream", json=req_body
          ) as r_val:
            assert r_val.status == 200
            assert r_val.headers.get("Cache-Control") == "no-store"
            val_data = await r_val.json()
          validate_typed_dict_payload(
            val_data, AdminValidateUpstreamResponseDict
          )
          assert val_data["valid"] is exp_valid
          assert val_data["validity"] == exp_validity
          assert val_data["duplicate"] is exp_dup

        # Hard-gate account creation on invalid & duplicate upstream creds.
        async with adm.post(
          "/api/admin/accounts",
          json={
            "account_id": "bad_g",
            "email": "bad_g@example.com",
            "upstream_username": "up_guest",
            "upstream_password": "wrong",
          },
        ) as r_bad_create:
          assert r_bad_create.status == 400
        async with adm.post(
          "/api/admin/accounts",
          json={
            "account_id": "dup_g",
            "email": "dup_g@example.com",
            "upstream_username": "up_viewer",
            "upstream_password": "pw_viewer",
          },
        ) as r_dup_create:
          assert r_dup_create.status == 409

        # Create account with SMTP `sent`.
        async with adm.post(
          "/api/admin/accounts",
          json={
            "account_id": "guest",
            "email": "guest@example.com",
            "upstream_username": "up_guest",
            "upstream_password": "pw_guest",
            "lineup_id": "bell",
            "logo_theme": "light",
            "prefix_channel_numbers": False,
          },
        ) as r_create:
          assert r_create.status == 201
          assert r_create.headers.get("Cache-Control") == "no-store"
          created_data = await r_create.json()
        validate_typed_dict_payload(
          created_data, AdminAccountCreateResponseDict
        )
        assert created_data["invite"]["email_status"] == "sent"
        assert created_data["account"]["invite_pending"] is True
        inv_url_1 = created_data["invite"]["invite_url"]
        tok_1 = _extract_token(inv_url_1)
        assert len(sender.sent) == 1

        # Reject non-boolean send_email; allow send_email=False (manual test).
        async with adm.post(
          "/api/admin/accounts",
          json={
            "account_id": "guest_bad_se",
            "email": "guest_bad_se@example.com",
            "upstream_username": "up_guest_skip",
            "upstream_password": "pw_guest_skip",
            "send_email": "yes",
          },
        ) as r_bad_se:
          assert r_bad_se.status == 400

        async with adm.post(
          "/api/admin/accounts",
          json={
            "account_id": "guest_skip",
            "email": "guest_skip@example.com",
            "upstream_username": "up_guest_skip",
            "upstream_password": "pw_guest_skip",
            "send_email": False,
          },
        ) as r_skip:
          assert r_skip.status == 201
          skip_data = await r_skip.json()
        validate_typed_dict_payload(skip_data, AdminAccountCreateResponseDict)
        assert skip_data["invite"]["email_status"] == "skipped"
        assert skip_data["invite"]["email_error"] is None
        assert skip_data["account"]["invite_pending"] is True
        assert _extract_token(skip_data["invite"]["invite_url"])
        assert len(sender.sent) == 1
        async with adm.delete("/api/admin/accounts/guest_skip", json={}) as r_d:
          assert r_d.status == 200

        # Create second account while SMTP fails -> still returns invite_url!
        sender.fail_with = RuntimeError("smtp down")
        async with adm.post(
          "/api/admin/accounts",
          json={
            "account_id": "guest2",
            "email": "guest2@example.com",
            "upstream_username": "up_guest2",
            "upstream_password": "pw_guest2",
          },
        ) as r_create2:
          assert r_create2.status == 201
          created2 = await r_create2.json()
        validate_typed_dict_payload(created2, AdminAccountCreateResponseDict)
        assert created2["invite"]["email_status"] == "failed"
        assert "smtp down" in (created2["invite"]["email_error"] or "")
        tok_2_old = _extract_token(created2["invite"]["invite_url"])
        sender.fail_with = None

        # Pending account cannot use send-reset (409).
        async with adm.post(
          "/api/admin/accounts/guest2/send-reset", json={}
        ) as r_sr_p:
          assert r_sr_p.status == 409

        # Resend invite rotates lock hash, invalidating old invite token.
        async with adm.post(
          "/api/admin/accounts/guest2/resend-invite", json={}
        ) as r_resend:
          assert r_resend.status == 200
          assert r_resend.headers.get("Cache-Control") == "no-store"
          resend_data = await r_resend.json()
        validate_typed_dict_payload(
          resend_data, AdminAccountResendInviteResponseDict
        )
        assert resend_data["invite"]["email_status"] == "sent"
        tok_2_new = _extract_token(resend_data["invite"]["invite_url"])
        assert tok_2_new != tok_2_old

        # Old invite token fails; pwd_reset token rejected (domain separation).
        guest_acct = srv.web_app.auth.account_by_id("guest")
        assert guest_acct is not None
        reset_tok, _rinfo = srv.web_app.auth.create_password_reset_token(
          guest_acct, ttl_sec=3600
        )
        async with anon.post(
          "/api/auth/accept-invite",
          json={"token": reset_tok, "new_password": "ValidPassword123!"},
        ) as r_wrong_typ:
          assert r_wrong_typ.status == 400
        async with anon.post(
          "/api/auth/accept-invite",
          json={"token": tok_2_old, "new_password": "ValidPassword123!"},
        ) as r_stale_tok:
          assert r_stale_tok.status == 400

        # Scanner-safe GET /accept-invite & /reset-password render toggles.
        async with anon.get(f"/accept-invite?token={tok_1}") as r_inv_pg:
          assert r_inv_pg.status == 200
          inv_html = await r_inv_pg.text()
          assert "accept-invite-form" in inv_html
          assert 'data-toggle-password="invite-new-password"' in inv_html
          assert 'data-toggle-password="invite-confirm-password"' in inv_html
        async with anon.get(f"/reset-password?token={reset_tok}") as r_rst_pg:
          assert r_rst_pg.status == 200
          rst_html = await r_rst_pg.text()
          assert "reset-password-form" in rst_html
          assert 'data-toggle-password="reset-new-password"' in rst_html
          assert 'data-toggle-password="reset-confirm-password"' in rst_html

        # Accept invite once -> sets cookie, clears pending, records login.
        async with new_test_session(base) as guest_cli:
          async with guest_cli.post(
            "/api/auth/accept-invite",
            json={"token": tok_1, "new_password": "GuestPassword!9"},
          ) as r_acc:
            assert r_acc.status == 200
            acc_data = await r_acc.json()
            validate_typed_dict_payload(acc_data, ResetPasswordResponseDict)
            assert SESSION_COOKIE_NAME in guest_cli.cookie_jar.filter_cookies(
              URL(base)
            )
          async with guest_cli.post(
            "/api/auth/accept-invite",
            json={"token": tok_1, "new_password": "GuestPassword!9"},
          ) as r_replay:
            assert r_replay.status == 400
        # Accepted account cannot resend invite (409).
        async with adm.post(
          "/api/admin/accounts/guest/resend-invite", json={}
        ) as r_res_done:
          assert r_res_done.status == 409

        # Audited reveal for both xtream_password & upstream_password.
        with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER_NAME):
          for field_name, expected in (
            ("xtream_password", "vwrpass1"),
            ("upstream_password", "pw_viewer"),
          ):
            async with adm.post(
              "/api/admin/accounts/viewer/reveal", json={"field": field_name}
            ) as r_rev:
              assert r_rev.status == 200
              assert r_rev.headers.get("Cache-Control") == "no-store"
              assert r_rev.headers.get("Pragma") == "no-cache"
              rev_data = await r_rev.json()
            validate_typed_dict_payload(
              rev_data, AdminAccountRevealResponseDict
            )
            assert rev_data["value"] == expected
        assert any(
          "admin_secret_revealed" in r.getMessage() for r in caplog.records
        )
        async with adm.post(
          "/api/admin/accounts/viewer/reveal", json={"field": "web_password"}
        ) as r_rev_bad:
          assert r_rev_bad.status == 400

        # Send password reset for accepted account (SMTP enabled).
        async with adm.post(
          "/api/admin/accounts/guest/send-reset", json={}
        ) as r_sr:
          assert r_sr.status == 200
          sr_data = await r_sr.json()
        validate_typed_dict_payload(sr_data, AdminAccountResetEmailResponseDict)
        assert sr_data["ok"] is True
        assert sr_data["email_status"] == "sent"

        # Rotate Xtream credentials.
        async with adm.post(
          "/api/admin/accounts/viewer/rotate-xtream", json={}
        ) as r_rot:
          assert r_rot.status == 200
          rot_data = await r_rot.json()
        validate_typed_dict_payload(rot_data, AdminAccountMutationResponseDict)
        assert rot_data["account"]["xtream_username"] != "vwruser1"

        # Last-admin demotion guard via PATCH.
        async with adm.patch(
          "/api/admin/accounts/admin", json={"pipeline": False}
        ) as r_demote:
          assert r_demote.status == 400

        # Start a live Web relay on viewer; verify upstream change tears down.
        stream_task = asyncio.create_task(
          vwr.get("/api/stream/1101.ts").__aenter__()
        )
        try:
          await await_until(
            lambda: (
              srv.web_app is not None
              and srv.web_app.active_tuner_for("viewer") is not None
            ),
            description="viewer active web relay",
          )
          async with adm.patch(
            "/api/admin/accounts/viewer",
            json={
              "upstream_username": "up_guest3",
              "upstream_password": "pw_guest3",
              "logo_theme": "light",
            },
          ) as r_upd:
            assert r_upd.status == 200
            upd_data = await r_upd.json()
          validate_typed_dict_payload(
            upd_data, AdminAccountMutationResponseDict
          )
          assert upd_data["account"]["upstream_username"] == "up_guest3"
          assert upd_data["account"]["xtream_logo_theme"] == "light"
          assert srv.web_app.active_tuner_for("viewer") is None
        finally:
          stream_task.cancel()
          with suppress(BaseException):
            await stream_task

        # Delete guards: self & last admin; delete guest cleans up activity.
        async with adm.delete("/api/admin/accounts/admin", json={}) as r_del_s:
          assert r_del_s.status == 400
        async with vwr.delete("/api/admin/accounts/admin", json={}) as r_del_v:
          assert r_del_v.status == 403
        async with adm.delete("/api/admin/accounts/guest", json={}) as r_del_g:
          assert r_del_g.status == 200
          del_data = await r_del_g.json()
        validate_typed_dict_payload(del_data, AdminAccountDeleteResponseDict)
        assert del_data["account_id"] == "guest"
        assert (
          AccountActivityStore(tmp_path / "cache" / ACCOUNT_ACTIVITY_FILENAME)
          .get("guest")
          .is_empty()
        )
        # Deleted guest credentials are immediately rejected.
        async with (
          new_test_session(base) as guest_post,
          guest_post.post(
            "/api/auth/login",
            json={"email": "guest@example.com", "password": "GuestPassword!9"},
          ) as r_gl,
        ):
          assert r_gl.status == 401
    finally:
      await srv.stop()

    # Verify invite creation, accept-invite, and send-reset without SMTP.
    srv_no_smtp = UnifiedServeServer.from_config(cfg, email_sender=None)
    await srv_no_smtp.start()
    base2 = f"http://127.0.0.1:{srv_no_smtp.bound_port}"
    try:
      async with new_test_session(base2) as adm2:
        await adm2.post(
          "/api/auth/login",
          json={"email": "admin@example.com", "password": TEST_WEB_PASSWORD},
        )
        async with adm2.post(
          "/api/admin/accounts",
          json={
            "account_id": "guest_nosmtp",
            "email": "nosmtp@example.com",
            "upstream_username": "up_guest",
            "upstream_password": "pw_guest",
          },
        ) as r_c3:
          assert r_c3.status == 201
          c3 = await r_c3.json()
        validate_typed_dict_payload(c3, AdminAccountCreateResponseDict)
        assert c3["invite"]["email_status"] == "not_configured"
        tok_3 = _extract_token(c3["invite"]["invite_url"])

        async with (
          new_test_session(base2) as g3,
          g3.post(
            "/api/auth/accept-invite",
            json={"token": tok_3, "new_password": "NoSmtpPassword!1"},
          ) as r_acc3,
        ):
          assert r_acc3.status == 200

        async with adm2.post(
          "/api/admin/accounts/guest_nosmtp/send-reset", json={}
        ) as r_sr_none:
          assert r_sr_none.status == 200
          sr_none = await r_sr_none.json()
        validate_typed_dict_payload(sr_none, AdminAccountResetEmailResponseDict)
        assert sr_none["ok"] is False
        assert sr_none["email_status"] == "not_configured"
    finally:
      await srv_no_smtp.stop()


def test_account_activity_store_lru_delete_missing_and_inode_reload(
  tmp_path: Path,
) -> None:
  """Cover LRU pruning, untracked delete, missing file reset & inode reload."""
  path = tmp_path / ACCOUNT_ACTIVITY_FILENAME
  store = AccountActivityStore(path, max_accounts=2)
  store.record_login("a", now_ts=100)
  store.record_login("b", now_ts=200)
  # Touching "a" moves it to MRU so adding "c" evicts "b".
  store.record_login("a", now_ts=300)
  store.record_login("c", now_ts=400)
  snap = store.snapshot()
  assert set(snap.keys()) == {"a", "c"}

  # Deleting an untracked account is a safe no-op.
  store.delete("nonexistent")
  assert set(store.snapshot().keys()) == {"a", "c"}

  # Replacing the file atomically (new inode) reloads even with identical size.
  payload_bytes = json.dumps(
    {
      "v": 1,
      "accounts": {
        "a": {
          "last_login_at": 999,
          "invite_pending": False,
          "invite_sent_at": None,
          "invite_expires_at": None,
          "last_xtream_channel": None,
          "last_xtream_at": None,
        },
        "c": {
          "last_login_at": 400,
          "invite_pending": False,
          "invite_sent_at": None,
          "invite_expires_at": None,
          "last_xtream_channel": None,
          "last_xtream_at": None,
        },
      },
    },
    separators=(",", ":"),
  )
  tmp_swap = path.with_suffix(".swap")
  tmp_swap.write_text(payload_bytes, encoding="utf-8")
  tmp_swap.replace(path)
  assert store.get("a").last_login_at == 999

  # Deleting the file clears cached in-memory records.
  path.unlink()
  assert store.snapshot() == {}


async def test_admin_pages_static_gate_and_readonly_501_endpoints(
  tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
  """Cover `no-store` headers, `/static/admin.html` gate, & read-only 501s."""
  xt_dir = tmp_path / "out" / "xtream"
  write_minimal_xtream_export(xt_dir)
  store = LineupGuideStore(xt_dir)
  admin_acct = make_test_account(
    account_id="admin",
    email="admin@example.com",
    web_password_hash=TEST_PASSWORD_HASH,
    xtream_username="admuser1",
    xtream_password="admpass1",
    upstream_username="up_adm",
    upstream_password="pw",
    pipeline=True,
  )
  viewer_acct = make_test_account(
    account_id="viewer",
    email="viewer@example.com",
    web_password_hash=TEST_PASSWORD_HASH,
    xtream_username="vwruser1",
    xtream_password="vwrpass1",
    upstream_username="up_vwr",
    upstream_password="pw",
    pipeline=False,
  )
  auth = WebAuthManager(
    WebAuthConfig(
      accounts=(admin_acct, viewer_acct),
      secret_file=tmp_path / "sec.key",
    )
  )
  app = WebGuideApp(store, auth=auth)
  await app.startup()
  runner, port = await start_site(app.build_app(), "127.0.0.1", 0)
  base = f"http://127.0.0.1:{port}"
  try:
    async with (
      new_test_session(base) as anon,
      new_test_session(base) as vwr,
      new_test_session(base) as adm,
    ):
      await vwr.post(
        "/api/auth/login",
        json={"email": "viewer@example.com", "password": TEST_WEB_PASSWORD},
      )
      await adm.post(
        "/api/auth/login",
        json={"email": "admin@example.com", "password": TEST_WEB_PASSWORD},
      )

      # `/admin` and `/static/admin.html` send `Cache-Control: no-store`.
      async with adm.get("/admin") as r_adm:
        assert r_adm.status == 200
        assert r_adm.headers.get("Cache-Control") == "no-store"
      async with adm.get("/static/admin.html") as r_sa:
        assert r_sa.status == 200
        assert r_sa.headers.get("Cache-Control") == "no-store"

      # Viewer blocked from `/static/admin.html` with audit event.
      with caplog.at_level(logging.INFO, logger=AUDIT_LOGGER_NAME):
        async with vwr.get("/static/admin.html") as r_sv:
          assert r_sv.status == 403
      assert any("admin_forbidden" in r.getMessage() for r in caplog.records)

      # `/login` renders password toggle; invalid token pages are no-store.
      async with anon.get("/login") as r_lg:
        assert r_lg.status == 200
        assert 'data-toggle-password="password"' in await r_lg.text()
      async with anon.get("/accept-invite") as r_ai:
        assert r_ai.status == 400
        assert r_ai.headers.get("Cache-Control") == "no-store"
      async with anon.get("/reset-password?token=bad") as r_rp:
        assert r_rp.status == 400
        assert r_rp.headers.get("Cache-Control") == "no-store"

      # Read-only `/api/admin/accounts` returns writable=False & fallback stats.
      async with adm.get("/api/admin/accounts") as r_list:
        assert r_list.status == 200
        list_data = await r_list.json()
      validate_typed_dict_payload(list_data, AdminAccountsListResponseDict)
      assert list_data["writable"] is False
      assert list_data["accounts"][0]["upstream_validity"] == "unknown"

      # `validate-upstream`: empty -> invalid; no validator -> unreachable.
      async with adm.post(
        "/api/admin/accounts/validate-upstream",
        json={"upstream_username": "", "upstream_password": ""},
      ) as r_empty:
        assert r_empty.status == 200
        e_data = await r_empty.json()
      validate_typed_dict_payload(e_data, AdminValidateUpstreamResponseDict)
      assert e_data["validity"] == "invalid"

      async with adm.post(
        "/api/admin/accounts/validate-upstream",
        json={"upstream_username": "x", "upstream_password": "y"},
      ) as r_unreach:
        assert r_unreach.status == 200
        u_data = await r_unreach.json()
      validate_typed_dict_payload(u_data, AdminValidateUpstreamResponseDict)
      assert u_data["validity"] == "unreachable"

      # All mutators & accept-invite return 501 in read-only mode.
      for method, path, body in (
        ("POST", "/api/admin/accounts", {}),
        ("PATCH", "/api/admin/accounts/viewer", {}),
        ("DELETE", "/api/admin/accounts/viewer", {}),
        ("POST", "/api/admin/accounts/viewer/resend-invite", {}),
        ("POST", "/api/admin/accounts/viewer/rotate-xtream", {}),
        ("POST", "/api/admin/accounts/viewer/send-reset", {}),
        (
          "POST",
          "/api/auth/accept-invite",
          {"token": "t", "new_password": "p"},
        ),
      ):
        async with adm.request(method, path, json=body) as r_501:
          assert r_501.status == 501, f"{method} {path} returned {r_501.status}"
  finally:
    await runner.cleanup()
    await app.shutdown()


async def test_admin_accounts_edge_cases_teardown_self_email_and_cas(
  tmp_path: Path,
) -> None:
  """Cover 404/409/400 errors, old-key claim teardown, self-email & CAS 409."""
  now = int(time.time())
  up_db: dict[str, tuple[str, str, str | None]] = {
    "up_admin": ("pw_admin", "Active", str(now + 40 * 86400)),
    "up_viewer": ("pw_viewer", "Active", str(now + 40 * 86400)),
    "up_viewer2": ("pw_viewer2", "Active", str(now + 40 * 86400)),
    "up_banned": ("pw_ban", "Banned", str(now + 40 * 86400)),
    "up_nostatus": ("pw_ns", "", str(now + 40 * 86400)),
    "up_guest": ("pw_guest", "Active", str(now + 40 * 86400)),
  }

  async def _upstream_handler(request: web.Request) -> web.StreamResponse:
    if request.path == "/player_api.php":
      user = request.query.get("username", "")
      pw = request.query.get("password", "")
      if user == "up_500":
        return web.Response(status=500, text="boom")
      entry = up_db.get(user)
      if entry is None or entry[0] != pw:
        return web.json_response({"user_info": {"auth": 0}})
      _exp_pw, status, exp_date = entry
      user_info: dict[str, Any] = {
        "auth": 1,
        "exp_date": exp_date or "",
        "is_trial": "0",
        "active_cons": "0",
        "max_connections": "1",
        "allowed_output_formats": ["ts", "m3u8"],
      }
      if status:
        user_info["status"] = status
      return web.json_response({"user_info": user_info})
    if request.path.startswith("/live/") and request.path.endswith(".ts"):
      resp = web.StreamResponse(
        status=200, headers={"Content-Type": "video/mp2t"}
      )
      await resp.prepare(request)
      pkt = make_mpegts_packet(0x42, count=4)
      try:
        while True:
          await resp.write(pkt)
          await asyncio.sleep(0.05)
      except (ConnectionResetError, asyncio.CancelledError):
        return resp
    return web.Response(status=404)

  async with MockHttpServer(_upstream_handler) as upstream:
    out_dir = tmp_path / "output" / "xtream" / "bell"
    write_minimal_xtream_export(out_dir)
    creds_path = tmp_path / "credentials.yaml"
    creds_path.write_text(
      "accounts:\n"
      "  admin:\n"
      "    email: 'admin@example.com'\n"
      f"    web_password_hash: '{TEST_PASSWORD_HASH}'\n"
      "    xtream_username: 'admuser1'\n"
      "    xtream_password: 'admpass1'\n"
      "    upstream_username: 'up_admin'\n"
      "    upstream_password: 'pw_admin'\n"
      "    pipeline: true\n"
      "  viewer:\n"
      "    email: 'viewer@example.com'\n"
      f"    web_password_hash: '{TEST_PASSWORD_HASH}'\n"
      "    xtream_username: 'vwruser1'\n"
      "    xtream_password: 'vwrpass1'\n"
      "    upstream_username: 'up_viewer'\n"
      "    upstream_password: 'pw_viewer'\n"
      "    pipeline: false\n",
      encoding="utf-8",
    )
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
      f'credentials_file: "{creds_path}"\n'
      "paths:\n"
      f'  state_dir: "{tmp_path / "state"}"\n'
      f'  cache_dir: "{tmp_path / "cache"}"\n'
      f'  xtream_output_dir: "{tmp_path / "output" / "xtream"}"\n'
      "upstream_xtream:\n"
      f'  server_url: "{upstream.base_url}"\n'
      "pipeline:\n"
      "  default_lineup: bell\n"
      "  lineups:\n"
      "    bell:\n"
      "      lineup_id: 'CAN-0000001-X'\n"
      "  validation:\n"
      "    enabled: false\n"
      "web_server:\n"
      "  enabled: true\n"
      "  host: '127.0.0.1'\n"
      "  port: 0\n"
      "  tuner_settle_ms: 0\n"
      "xtream_server:\n"
      "  enabled: true\n"
      "schedule:\n"
      "  enabled: false\n",
      encoding="utf-8",
    )
    cfg = load_config(cfg_path, persist_credential_updates=False)
    srv = UnifiedServeServer.from_config(cfg, email_sender=DummyEmailSender())
    await srv.start()
    base = f"http://127.0.0.1:{srv.bound_port}"
    assert srv.web_app is not None
    assert srv._tuner_usage is not None
    try:
      async with (
        new_test_session(base) as adm,
        new_test_session(base) as vwr,
      ):
        await adm.post(
          "/api/auth/login",
          json={"email": "admin@example.com", "password": TEST_WEB_PASSWORD},
        )
        await vwr.post(
          "/api/auth/login",
          json={"email": "viewer@example.com", "password": TEST_WEB_PASSWORD},
        )

        # 404 across all target-account endpoints.
        for method, path, body in (
          ("PATCH", "/api/admin/accounts/ghost", {"logo_theme": "light"}),
          ("DELETE", "/api/admin/accounts/ghost", {}),
          (
            "POST",
            "/api/admin/accounts/ghost/reveal",
            {"field": "xtream_password"},
          ),
          ("POST", "/api/admin/accounts/ghost/resend-invite", {}),
          ("POST", "/api/admin/accounts/ghost/rotate-xtream", {}),
          ("POST", "/api/admin/accounts/ghost/send-reset", {}),
        ):
          async with adm.request(method, path, json=body) as r_404:
            assert r_404.status == 404, f"{method} {path} -> {r_404.status}"

        # Preflight local conflicts (409) & unknown lineup (400).
        async with adm.post(
          "/api/admin/accounts",
          json={
            "account_id": "viewer",
            "email": "fresh@example.com",
            "upstream_username": "up_guest",
            "upstream_password": "pw_guest",
          },
        ) as r_dup_id:
          assert r_dup_id.status == 409
        async with adm.post(
          "/api/admin/accounts",
          json={
            "account_id": "fresh",
            "email": "viewer@example.com",
            "upstream_username": "up_guest",
            "upstream_password": "pw_guest",
          },
        ) as r_dup_email:
          assert r_dup_email.status == 409
        async with adm.post(
          "/api/admin/accounts",
          json={
            "account_id": "fresh",
            "email": "fresh@example.com",
            "upstream_username": "up_guest",
            "upstream_password": "pw_guest",
            "lineup_id": "unknown_lu",
          },
        ) as r_bad_lu:
          assert r_bad_lu.status == 400
        async with adm.patch(
          "/api/admin/accounts/viewer",
          json={"prefix_channel_numbers": "true"},
        ) as r_bad_pref:
          assert r_bad_pref.status == 400

        # validate-upstream: 500 unreachable, Banned, missing status.
        for up_u, up_p, exp_validity in (
          ("up_500", "pw", "unreachable"),
          ("up_banned", "pw_ban", "invalid"),
          ("up_nostatus", "pw_ns", "unknown"),
        ):
          async with adm.post(
            "/api/admin/accounts/validate-upstream",
            json={"upstream_username": up_u, "upstream_password": up_p},
          ) as r_v:
            assert r_v.status == 200
            vdata = await r_v.json()
          validate_typed_dict_payload(vdata, AdminValidateUpstreamResponseDict)
          assert vdata["valid"] is False
          assert vdata["validity"] == exp_validity
          assert "Valid active account" not in vdata["message"]

        # Non-upstream PATCH keeps active Web relay alive; upstream_username
        # change releases the OLD tuner_key claim (no leak).
        old_vwr = srv.web_app.auth.account_by_id("viewer")
        assert old_vwr is not None
        old_key = tuner_key_for(upstream.base_url, "up_viewer")
        stream_task = asyncio.create_task(
          vwr.get("/api/stream/1101.ts").__aenter__()
        )
        try:
          await await_until(
            lambda: (
              srv.web_app is not None
              and srv.web_app.active_tuner_for("viewer") is not None
            ),
            description="viewer web relay started",
          )
          async with adm.patch(
            "/api/admin/accounts/viewer", json={"logo_theme": "light"}
          ) as r_non_up:
            assert r_non_up.status == 200
          assert srv.web_app.active_tuner_for("viewer") is not None

          async with adm.patch(
            "/api/admin/accounts/viewer",
            json={
              "upstream_username": "up_viewer2",
              "upstream_password": "pw_viewer2",
            },
          ) as r_up_chg:
            assert r_up_chg.status == 200
          assert srv.web_app.active_tuner_for("viewer") is None
          assert old_key
          old_entry = srv._tuner_usage._store.read_entry(
            old_key, now=time.time()
          )
          assert not any(
            c.kind == "web_relay" for c in old_entry.claims.values()
          )
        finally:
          stream_task.cancel()
          with suppress(BaseException):
            await stream_task

        # Self-email edit rotates cookie so subsequent request stays 200.
        async with adm.patch(
          "/api/admin/accounts/admin",
          json={"email": "admin-new@example.com"},
        ) as r_self_email:
          assert r_self_email.status == 200
          assert SESSION_COOKIE_NAME in r_self_email.cookies
        async with adm.get("/api/admin/accounts") as r_still_ok:
          assert r_still_ok.status == 200
          sdata = await r_still_ok.json()
        assert any(
          a["email"] == "admin-new@example.com" for a in sdata["accounts"]
        )

        # Create invited account; simulate CAS conflict on resend-invite (409).
        async with adm.post(
          "/api/admin/accounts",
          json={
            "account_id": "cas_guest",
            "email": "cas@example.com",
            "upstream_username": "up_guest",
            "upstream_password": "pw_guest",
          },
        ) as r_cas_create:
          assert r_cas_create.status == 201

        orig_rotator = srv.web_app._admin_invite_lock_rotator
        assert orig_rotator is not None

        def _cas_conflict(
          account_id: str, *, expected_old_hash: str | None = None
        ) -> UserAccount:
          raise RuntimeError(
            "Account password changed concurrently; please retry."
          )

        srv.web_app._admin_invite_lock_rotator = _cas_conflict
        try:
          async with adm.post(
            "/api/admin/accounts/cas_guest/resend-invite", json={}
          ) as r_cas_409:
            assert r_cas_409.status == 409
        finally:
          srv.web_app._admin_invite_lock_rotator = orig_rotator

        # DELETE passes schedule_teardown=False so no trailing reconcile runs.
        with unittest.mock.patch.object(
          srv._tuner_usage,
          "release_web_relay",
          wraps=srv._tuner_usage.release_web_relay,
        ) as spy_rel:
          async with adm.delete(
            "/api/admin/accounts/cas_guest", json={}
          ) as r_del:
            assert r_del.status == 200
          assert any(
            call.kwargs.get("schedule_teardown") is False
            for call in spy_rel.call_args_list
          )
    finally:
      await srv.stop()

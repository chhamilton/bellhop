"""End-to-end tests driving `PipelineRunner` and `WebGuideApp` mocked."""

from __future__ import annotations

import asyncio
import json
import time
from io import BytesIO
from pathlib import Path

import aiohttp
import pytest
from PIL import Image, ImageDraw

from bellhop.common.accounts import hash_web_password
from bellhop.common.http_utils import start_site
from bellhop.config import load_config
from bellhop.epg.refresh import EpgRefreshConfig, EpgRefreshService
from bellhop.pipeline.runner import PipelineRunner, PipelineRunOptions
from bellhop.web.auth import WebAuthConfig, WebAuthManager
from bellhop.web.server import WebGuideApp
from bellhop.web.store import LineupGuideStore
from tests.conftest import (
  make_mock_sd_lineup_payload,
  make_test_account,
  write_mock_sd_snapshot,
)
from tests.fake_xtream_server import (
  FakeProgram,
  FakeStreamDef,
  FakeXtreamServer,
)
from tests.http_mock import new_test_session


def _make_e2e_dark_glyph_png() -> bytes:
  img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
  draw = ImageDraw.Draw(img)
  draw.rectangle([8, 26, 55, 38], fill=(15, 15, 15, 255))
  draw.rectangle([26, 8, 38, 55], fill=(15, 15, 15, 255))
  buf = BytesIO()
  img.save(buf, format="PNG")
  return buf.getvalue()


def _write_e2e_sd_snapshot(state_dir: Path, *, logo_url: str = "") -> None:
  cbft_station: dict[str, object] = {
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
  }
  if logo_url:
    cbft_station["stationLogo"] = [{"URL": logo_url, "width": 64, "height": 64}]
  write_mock_sd_snapshot(
    state_dir,
    make_mock_sd_lineup_payload(
      lineup_id="CAN-0000001-X",
      provider="Sample Fiber TV",
      market="Montréal, QC",
      stations=[
        cbft_station,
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


async def _read_first_ts_chunk(
  resp: aiohttp.ClientResponse,
  *,
  min_bytes: int = 188,
  timeout: float = 5.0,
) -> bytes:
  buf = bytearray()

  async def _collect() -> bytes:
    async for chunk in resp.content.iter_any():
      buf.extend(chunk)
      if len(buf) >= min_bytes:
        return bytes(buf)
    return bytes(buf)

  return await asyncio.wait_for(_collect(), timeout=timeout)


@pytest.mark.slow
@pytest.mark.asyncio
async def test_e2e_pipeline_to_web_guide_passthrough_epg_and_single_tuner(
  tmp_path: Path,
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  from bellhop.pipeline import validator as val_mod

  monkeypatch.setattr(val_mod, "DEFAULT_INTER_PROBE_DELAY_SEC", 0.05)
  monkeypatch.setattr(val_mod, "DEFAULT_HTTP_TIMEOUT_SEC", 5.0)
  monkeypatch.setattr(val_mod, "DEFAULT_MIN_BYTES_TO_READ", 4096)
  monkeypatch.setattr(val_mod, "DEFAULT_USE_FFPROBE", False)
  now_ts = int(time.time())
  fake = FakeXtreamServer(
    username="e2e_user",
    password="e2e_secret_password",
    max_connections=1,
    enforce_max_connections=True,
    categories=[
      {"category_id": "99", "category_name": "CA| FR RAW", "parent_id": 0}
    ],
    streams=[
      # Higher-ranked 4K stream redirects to /video/black.ts offline placeholder
      # -> validator must reject!
      FakeStreamDef(
        stream_id=410100,
        name="CA FR: ICI RADIO-CANADA MONTREAL 4K",
        category_id="99",
        epg_channel_id="ICITeleMontreal.ca",
        offline_placeholder=True,
      ),
      # Working fallback FHD stream -> validator must rescue Ch 1101 with this
      # stream!
      FakeStreamDef(
        stream_id=410101,
        name="CA FR: ICI RADIO-CANADA MONTREAL FHD",
        category_id="99",
        epg_channel_id="ICITeleMontreal.ca",
        marker_byte=0xA1,
      ),
      FakeStreamDef(
        stream_id=410108,
        name="CA FR: RDS RAW 60FPS",
        category_id="99",
        epg_channel_id="RDS.ca",
        marker_byte=0xB8,
      ),
    ],
    static_files={
      "/mock_logos/cbft_dark.png": (_make_e2e_dark_glyph_png(), "image/png")
    },
    programs=[
      FakeProgram(
        channel_id="ICITeleMontreal.ca",
        title="Le Téléjournal",
        start_ts=now_ts - 900,
        stop_ts=now_ts + 2700,
        description="Short",
      ),
      FakeProgram(
        channel_id="ICITeleMontreal.ca",
        title="Le Téléjournal",
        start_ts=now_ts - 900,
        stop_ts=now_ts + 2700,
        description="Édition complète de Montréal en direct.",
      ),
      FakeProgram(
        channel_id="ICITeleMontreal.ca",
        title="Tout le monde en parle",
        start_ts=now_ts + 2700,
        stop_ts=now_ts + 10800,
      ),
      FakeProgram(
        channel_id="RDS.ca",
        title="Hockey 360",
        start_ts=now_ts - 600,
        stop_ts=now_ts + 9000,
      ),
    ],
  )

  async with fake:
    _write_e2e_sd_snapshot(
      tmp_path / "state", logo_url=f"{fake.base_url}/mock_logos/cbft_dark.png"
    )

    creds_path = tmp_path / "credentials.yaml"
    creds_path.write_text(
      f"""\
accounts:
  e2e_admin:
    email: "e2e_admin@example.com"
    web_password_hash: "{hash_web_password("e2e_web_pw")}"
    xtream_username: "xt_e2e_01"
    xtream_password: "xt_e2e_pw"
    upstream_username: "{fake.username}"
    upstream_password: "{fake.password}"
    pipeline: true
""",
      encoding="utf-8",
    )

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
      f"""\
credentials_file: "{creds_path}"
paths:
  cache_dir: "cache"
  state_dir: "state"
  report_path: "output/report.json"
  xtream_output_dir: "output/xtream"
upstream_xtream:
  server_url: "{fake.base_url}"
  stream_format: "ts"
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
  validation:
    enabled: true
    max_tuner_count: 4
    unchanged:
      min_age_hours: 18.0
      max_age_hours: 42.0
    failed:
      min_age_hours: 1.0
      max_age_hours: 6.0
  epg:
    verify: true
    refresh_hours: 6.0
  logos:
    enabled: true
    timeout_sec: 1.5
""",
      encoding="utf-8",
    )

    # 1. Run full 5-phase pipeline against FakeXtreamServer
    cfg = load_config(cfg_path)
    result = await PipelineRunner(cfg).run(PipelineRunOptions())
    assert result.xtream_result is not None
    assert result.xtream_result.epg_verified is True
    assert result.xtream_result.emitted_streams == 4
    assert result.logo_sync_stats is not None
    assert result.logo_sync_stats.stations_with_local_logo >= 1
    assert (cfg.logos_dir() / "index.json").is_file()
    assert fake.peak_concurrent_streams == 1
    assert fake.connection_limit_violations == 0

    # Passthrough EPG only: no static get_epg.json / xmltv.xml; creds omitted.
    xt_dir = tmp_path / "output" / "xtream"
    assert not (xt_dir / "get_epg.json").exists()
    assert not (xt_dir / "xmltv.xml").exists()
    assert (tmp_path / "output" / "report.json").is_file()
    bundle_on_disk = json.loads(
      (xt_dir / "bellhop_xtream_playlist.json").read_text(encoding="utf-8")
    )
    assert bundle_on_disk["server_info"]["xmltv_url"] == ""
    assert fake.password not in (
      xt_dir / "bellhop_xtream_playlist.json"
    ).read_text(encoding="utf-8")

    # Validator rejected /video/black.ts (#410100) and rescued Ch 1101 with
    # #410101; dial slots keep unique stream_id=chno with upstream_stream_id
    # preserved in guide metadata and SD mirrors coalesced onto HD EPG.
    exported_streams = json.loads(
      (xt_dir / "get_live_streams.json").read_text(encoding="utf-8")
    )
    stream_by_chno = {s["num"]: s for s in exported_streams}
    assert stream_by_chno[1101]["stream_id"] == 1101
    assert stream_by_chno[1101]["guide"]["upstream_stream_id"] == 410101
    assert stream_by_chno[1101]["guide"]["is_duplicate"] is False
    assert stream_by_chno[101]["guide"]["is_duplicate"] is True
    assert stream_by_chno[101]["guide"]["canonical_chno"] == 1101
    assert (
      stream_by_chno[101]["epg_channel_id"]
      == stream_by_chno[1101]["epg_channel_id"]
    )
    assert stream_by_chno[1108]["stream_id"] == 1108
    assert stream_by_chno[1108]["guide"]["upstream_stream_id"] == 410108

    # 2. Boot real Bellhop Web Guide server against the exported files &
    #    FakeXtreamServer
    store = LineupGuideStore(xt_dir, fallback_xmltv_url=fake.xmltv_url)
    epg_cache = tmp_path / "cache" / "epg.sqlite3"
    refresher = EpgRefreshService(
      store,
      EpgRefreshConfig(enabled=True, refresh_hours=6.0, cache_file=epg_cache),
    )
    auth = WebAuthManager(
      WebAuthConfig(
        accounts=cfg.accounts,
        secret_file=tmp_path / "session.key",
      )
    )
    app = WebGuideApp(
      store,
      auth=auth,
      logos_dir=cfg.logos_dir(),
      upstream_server_url=fake.base_url,
      upstream_stream_format=cfg.xtream.stream_format,
      settle_sec=0.05,
      epg_refresher=refresher,
    )
    await app.startup()
    web_runner, web_port = await start_site(app.build_app(), "127.0.0.1", 0)
    web_base = f"http://127.0.0.1:{web_port}"

    try:
      async with new_test_session(web_base, timeout=10.0) as client:
        async with client.post(
          "/api/auth/login",
          json={"email": "e2e_admin@example.com", "password": "e2e_web_pw"},
        ) as login_r:
          assert login_r.status == 200
        # Wait for automatic passthrough EPG fetch & disk cache persistence
        health: dict[str, object] = {}
        for _ in range(60):
          async with client.get("/api/health") as r_h:
            health = await r_h.json()
          epg_st = health.get("epg_status")
          active_cnt = health.get("epg_active_program_count")
          if (
            isinstance(epg_st, dict)
            and epg_st.get("state") == "ok"
            and isinstance(active_cnt, int)
            and active_cnt > 0
          ):
            break
          await asyncio.sleep(0.05)

        assert epg_cache.is_file()
        assert b"e2e_secret_password" not in epg_cache.read_bytes()
        assert "e2e_secret_password" not in json.dumps(health)

        async with client.get("/api/lineup") as r_lu:
          lu = await r_lu.json()
        ch_1101 = next(c for c in lu["channels"] if c["chno"] == 1101)
        assert ch_1101["now_playing"]["title"] == "Le Téléjournal"
        assert "Montréal en direct" in ch_1101["now_playing"]["description"]
        assert ch_1101["logo"].startswith("/logos/")
        assert ch_1101["logo_light"].startswith("/logos/")
        assert ch_1101["logo"] != ch_1101["logo_light"]

        async with new_test_session(web_base, timeout=5.0) as anon:
          async with anon.get(ch_1101["logo"]) as r_dark_logo:
            assert r_dark_logo.status == 200
            assert r_dark_logo.headers["Content-Type"].startswith("image/png")
          async with anon.get(ch_1101["logo_light"]) as r_light_logo:
            assert r_light_logo.status == 200
            assert r_light_logo.headers["Content-Type"].startswith("image/png")

        # Stream Ch 1101 live, then switch to Ch 1108 without releasing first
        # (tuner preemption!)
        async with client.get("/api/stream/1101.ts?client=viewer-1") as s1:
          assert s1.status == 200
          data1 = await _read_first_ts_chunk(s1)
          assert data1[0] == 0x47 and data1[4] == 0xA1

          async with client.get("/api/stream/1108.ts?client=viewer-1") as s2:
            assert s2.status == 200
            data2 = await _read_first_ts_chunk(s2)
            assert data2[0] == 0x47 and data2[4] == 0xB8

        async with client.post("/api/tuner/release?client=viewer-1") as rel:
          assert rel.status == 200
        assert fake.peak_concurrent_streams == 1
        assert fake.connection_limit_violations == 0
    finally:
      await web_runner.cleanup()
      await app.shutdown()


@pytest.mark.slow
@pytest.mark.asyncio
async def test_e2e_reload_channel_deep_link_race_placeholder_failover_and_hls(
  tmp_path: Path,
) -> None:
  fake = FakeXtreamServer(
    username="u",
    password="p",
    max_connections=1,
    enforce_max_connections=True,
    categories=[
      {"category_id": "1", "category_name": "General", "parent_id": 0}
    ],
    streams=[
      FakeStreamDef(
        stream_id=100,
        name="Dead Primary",
        category_id="1",
        offline_placeholder=True,
      ),
      FakeStreamDef(
        stream_id=101, name="Live Backup", category_id="1", marker_byte=0x55
      ),
      FakeStreamDef(
        stream_id=108, name="RDS Live", category_id="1", marker_byte=0x77
      ),
    ],
  )

  async with fake:
    xt_dir = tmp_path / "output" / "xtream"
    xt_dir.mkdir(parents=True, exist_ok=True)
    categories = [
      {"category_id": "1", "category_name": "General", "parent_id": 0}
    ]
    streams = [
      {
        "num": 1101,
        "name": "Channel With Dead Primary",
        "stream_type": "live",
        "stream_id": 100,
        "epg_channel_id": "ch1101.ca",
        "category_id": "1",
        "category_name": "General",
        # Primary redirects to /video/black.ts -> WebGuideApp must fail over to
        # #101!
        "direct_source": fake.stream_url(100),
        "guide": {
          "language": "fr",
          "quality_tier": "hd",
          "fallback_sources": [fake.stream_url(101)],
        },
      },
      {
        "num": 1108,
        "name": "RDS",
        "stream_type": "live",
        "stream_id": 108,
        "epg_channel_id": "RDS.ca",
        "category_id": "1",
        "category_name": "General",
        "direct_source": fake.stream_url(108),
        "guide": {
          "language": "fr",
          "quality_tier": "fhd",
          "fallback_sources": [],
        },
      },
    ]
    bundle = {
      "lineup_info": {
        "lineup_id": "CAN-BELLFIBE-MTL-X",
        "provider": "Bell Fibe TV",
        "market": "Montréal, QC",
      },
      "server_info": {
        "timezone": "UTC",
        "xmltv_url": fake.xmltv_url,
      },
      "live_categories": categories,
      "live_streams": streams,
    }
    (xt_dir / "bellhop_xtream_playlist.json").write_text(
      json.dumps(bundle), encoding="utf-8"
    )

    store = LineupGuideStore(xt_dir, fallback_xmltv_url=fake.xmltv_url)
    auth = WebAuthManager(
      WebAuthConfig(
        accounts=(
          make_test_account(
            account_id="e2e_admin",
            email="e2e_admin@example.com",
            web_password_hash=hash_web_password("e2e_web_pw"),
            upstream_username=fake.username,
            upstream_password=fake.password,
          ),
        ),
        secret_file=tmp_path / "session2.key",
      )
    )
    app = WebGuideApp(
      store,
      auth=auth,
      upstream_server_url=fake.base_url,
      settle_sec=0.05,
    )
    await app.startup()
    web_runner, web_port = await start_site(app.build_app(), "127.0.0.1", 0)
    web_base = f"http://127.0.0.1:{web_port}"

    try:
      async with new_test_session(web_base, timeout=10.0) as client:
        async with client.post(
          "/api/auth/login",
          json={"email": "e2e_admin@example.com", "password": "e2e_web_pw"},
        ) as login_r:
          assert login_r.status == 200
        # 1. Reload race: tab-old is streaming Ch 1101 (failing over past
        #    /video/black.ts to #101),
        #    then reloaded tab-new opens /api/stream/1101.ts?client=tab-new,
        # then tab-old's delayed pagehide beacon hits
        # /api/tuner/release?client=tab-old!
        async with client.get("/api/stream/1101.ts?client=tab-old") as old_st:
          assert old_st.status == 200
          old_chunk = await _read_first_ts_chunk(old_st)
          assert (
            old_chunk[0] == 0x47 and old_chunk[4] == 0x55
          )  # rescued via fallback #101!

          async with client.get("/api/stream/1101.ts?client=tab-new") as new_st:
            assert new_st.status == 200
            new_iter = new_st.content.iter_any()
            new_chunk_1 = await asyncio.wait_for(anext(new_iter), timeout=5.0)
            assert new_chunk_1[0] == 0x47 and new_chunk_1[4] == 0x55

            # Delayed pagehide beacon from tab-old arrives AFTER tab-new
            # acquired the tuner
            async with client.post(
              "/api/tuner/release?client=tab-old"
            ) as stale_rel:
              assert stale_rel.status == 200
              assert (await stale_rel.json())["released"] is False

            # tab-new MUST keep receiving live chunks uninterrupted!
            new_chunk_2 = await asyncio.wait_for(anext(new_iter), timeout=5.0)
            assert len(new_chunk_2) > 0
            assert bytes([0x47, 0x40, 0x00, 0x10, 0x55]) in (
              new_chunk_1 + new_chunk_2
            )

        # Releasing from tab-new closes the tuner cleanly
        async with client.post("/api/tuner/release?client=tab-new") as own_rel:
          assert own_rel.status == 200
        await asyncio.sleep(0.05)
        assert fake.active_live_streams == 0
        assert fake.peak_concurrent_streams == 1
        assert fake.connection_limit_violations == 0

        # 2. HLS mode: 302 edge redirect + manifest rewrite + 60s edge session
        #    affinity
        async with client.get("/api/hls/1108/index.m3u8?client=hls-tab") as h1:
          assert h1.status == 200
          hls1_text = await h1.text()
        seg_url = next(
          ln
          for ln in hls1_text.splitlines()
          if ln.startswith("/api/hls/") and "/asset?u=" in ln
        )
        async with client.get(seg_url) as seg_resp:
          assert seg_resp.status == 200
          seg_bytes = await seg_resp.read()
        assert seg_bytes[0] == 0x47 and seg_bytes[4] == 0x77

        # Second manifest refresh reuses cached /edge/tok1/108.m3u8 without
        # minting tok2
        async with client.get("/api/hls/1108/index.m3u8?client=hls-tab") as h2:
          assert h2.status == 200
        assert fake.hls_manifest_requests == [
          "/edge/tok1/108.m3u8",
          "/edge/tok1/108.m3u8",
        ]
    finally:
      await web_runner.cleanup()
      await app.shutdown()

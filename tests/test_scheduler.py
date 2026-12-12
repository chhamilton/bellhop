"""Tests for daily scheduling, next-run cache horizon, & `PipelineScheduler`."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from aiohttp import web

from bellhop.cli_ui import render_serve_banner
from bellhop.common.file_utils import write_private_json
from bellhop.common.ipc import PipelineLock
from bellhop.common.logging_utils import LoggingConfig, setup_logging
from bellhop.common.schedule import (
  DEFAULT_SCHEDULE_TIME,
  compute_schedule_window,
  is_cache_fresh,
  normalize_time_of_day,
  parse_time_of_day,
  resolve_schedule_tz,
)
from bellhop.config import (
  AppConfig,
  ConfigManager,
  LineupConfig,
  ScheduleConfig,
  StateConfig,
  XtreamConfig,
  load_config,
)
from bellhop.logos import LogoCacheService, LogoCandidate, LogoSyncConfig
from bellhop.pipeline.catalog_fetcher import fetch_daily_iptv_catalog
from bellhop.pipeline.lineup_loader import RawSdLineup
from bellhop.pipeline.lineup_retriever import retrieve_raw_lineup
from bellhop.pipeline.providers.base import LineupProvider
from bellhop.scheduler import (
  EXIT_PIPELINE_LOCK_BUSY,
  PipelineScheduler,
  build_pipeline_subprocess_cmd,
  find_due_pipeline_reasons,
)
from bellhop.serve import UnifiedServeServer
from tests.conftest import (
  TEST_PASSWORD_HASH,
  TEST_WEB_PASSWORD,
  make_mock_sd_lineup_payload,
  make_test_account,
  write_minimal_xtream_export,
  write_mock_sd_snapshot,
)
from tests.fake_xtream_server import FakeStreamDef, FakeXtreamServer
from tests.http_mock import MockHttpServer, TestHttpClient

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_creds(creds_path: Path) -> None:
  creds_path.write_text(
    f"""\
accounts:
  admin:
    email: "admin@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    xtream_username: "xtuser01"
    xtream_password: "xtpass01"
    upstream_username: "up_user"
    upstream_password: "up_secret"
    pipeline: true
""",
    encoding="utf-8",
  )


def _write_cfg(
  tmp_path: Path,
  *,
  creds_path: Path,
  server_url: str = "",
  schedule_block: str = "",
  logos_enabled: bool = False,
  epg_verify: bool = False,
  refresh_hours: float = 24.0,
) -> Path:
  cfg_path = tmp_path / "config.yaml"
  cfg_path.write_text(
    f"""\
credentials_file: "{creds_path}"
paths:
  cache_dir: "{tmp_path / "cache"}"
  state_dir: "{tmp_path / "state"}"
  log_dir: "{tmp_path / "logs"}"
  mapping_path: "{tmp_path / "state" / "channel_mapping.json"}"
  report_path: "{tmp_path / "output" / "lineup_report.json"}"
  xtream_output_dir: "{tmp_path / "output" / "xtream"}"
upstream_xtream:
  server_url: "{server_url}"
  stream_format: "ts"
  refresh_hours: {refresh_hours}
web_server:
  host: "127.0.0.1"
  port: 0
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
    refresh_days: 30.0
  logos:
    enabled: {str(logos_enabled).lower()}
    refresh_days: 30.0
  epg:
    verify: {str(epg_verify).lower()}
{schedule_block}""",
    encoding="utf-8",
  )
  return cfg_path


def test_parse_time_and_dst_schedule_windows() -> None:
  """Verify `HH:MM` parsing, YAML int rejection, TZ resolution, & DST."""
  assert DEFAULT_SCHEDULE_TIME == "04:00"
  assert parse_time_of_day("04:00") == (4, 0)
  assert parse_time_of_day("4:05") == (4, 5)
  assert normalize_time_of_day("4:05") == "04:05"
  assert normalize_time_of_day("23:59") == "23:59"

  for bad in (840, True, "", "24:00", "12:60", "ab:cd"):
    with pytest.raises(ValueError):
      parse_time_of_day(bad)

  assert resolve_schedule_tz("America/New_York") == ZoneInfo("America/New_York")
  assert resolve_schedule_tz(None) is not None
  with pytest.raises(ValueError, match="Unknown schedule timezone"):
    resolve_schedule_tz("Mars/Olympus_Mons")

  # Standard UTC day around 04:00
  slot_0400 = datetime(2026, 6, 15, 4, 0, tzinfo=timezone.utc).timestamp()
  slot_prev = datetime(2026, 6, 14, 4, 0, tzinfo=timezone.utc).timestamp()
  slot_next = datetime(2026, 6, 16, 4, 0, tzinfo=timezone.utc).timestamp()

  before = compute_schedule_window("04:00", tz_name="UTC", now=slot_0400 - 1.0)
  assert before.prev_run_ts == slot_prev
  assert before.next_run_ts == slot_0400

  exact = compute_schedule_window("04:00", tz_name="UTC", now=slot_0400)
  assert exact.prev_run_ts == slot_0400
  assert exact.next_run_ts == slot_next

  # DST spring-forward in America/New_York (2026-03-08 02:00 jumps to 03:00):
  ny = ZoneInfo("America/New_York")
  spring_before = datetime(2026, 3, 8, 1, 30, tzinfo=ny).timestamp()
  w_spring = compute_schedule_window(
    "04:00", tz_name="America/New_York", now=spring_before
  )
  assert (w_spring.next_run_ts - w_spring.prev_run_ts) == 23.0 * 3600.0

  # Non-existent 02:30 on spring-forward day still resolves monotonically:
  w_gap = compute_schedule_window(
    "02:30", tz_name="America/New_York", now=spring_before
  )
  assert w_gap.next_run_ts > spring_before
  assert w_gap.prev_run_ts <= spring_before

  # DST fall-back in America/New_York (2026-11-01 is 25h long):
  fall_mid = datetime(2026, 11, 1, 5, 0, tzinfo=ny).timestamp()
  w_fall = compute_schedule_window(
    "04:00", tz_name="America/New_York", now=fall_mid
  )
  assert (fall_mid - w_fall.prev_run_ts) < 25.0 * 3600.0
  assert w_fall.next_run_local.hour == 4


def test_is_cache_fresh_next_run_horizon_and_short_ttl_guards() -> None:
  """Verify lookahead cache invalidation enforces TTL before the next run."""
  slot_0400 = datetime(2026, 6, 15, 4, 0, tzinfo=timezone.utc).timestamp()
  slot_next = datetime(2026, 6, 16, 4, 0, tzinfo=timezone.utc).timestamp()
  win_scheduled = compute_schedule_window("04:00", tz_name="UTC", now=slot_0400)
  ttl_24h = 24.0 * 3600.0

  # 0. Non-positive TTL and already-expired entries are always stale.
  assert (
    is_cache_fresh(slot_0400, 0.0, now=slot_0400, schedule_window=win_scheduled)
    is False
  )
  assert (
    is_cache_fresh(
      slot_0400 - ttl_24h - 5.0,
      ttl_24h,
      now=slot_0400,
      schedule_window=win_scheduled,
    )
    is False
  )

  # 1. Without schedule window: strictly age-based.
  saved_yest = slot_0400 - ttl_24h + 10.0  # 23h59m50s old
  assert (
    is_cache_fresh(
      saved_yest, ttl_24h, now=slot_0400 + 1.0, schedule_window=None
    )
    is True
  )

  # 2. 04:00 schedule: 23h59m50s snapshot expires at 04:00:10 -> refresh now.
  assert (
    is_cache_fresh(
      saved_yest, ttl_24h, now=slot_0400 + 1.0, schedule_window=win_scheduled
    )
    is False
  )
  # Once refreshed at 04:00:05, valid past next day 04:00:00!
  assert (
    is_cache_fresh(
      slot_0400 + 5.0,
      ttl_24h,
      now=slot_0400 + 6.0,
      schedule_window=win_scheduled,
    )
    is True
  )

  # 3. Manual CLI run at 14:00 (14h before next 04:00):
  # Snapshot from 03:30 (10.5h old) expires tomorrow 03:30 (before 04:00)
  # -> refreshed now at 14:00, and then immediately fresh at 14:01.
  now_1400 = slot_0400 + 10.0 * 3600.0
  win_1400 = compute_schedule_window("04:00", tz_name="UTC", now=now_1400)
  saved_0330 = slot_0400 - 1800.0
  assert (
    is_cache_fresh(saved_0330, ttl_24h, now=now_1400, schedule_window=win_1400)
    is False
  )
  assert (
    is_cache_fresh(
      now_1400, ttl_24h, now=now_1400 + 60.0, schedule_window=win_1400
    )
    is True
  )

  # 4. 30-day lineup TTL: Day 29 (<1 day left) refreshes at Day 29 04:00;
  # Day 28 (2 days left > 1 day) stays cached.
  ttl_30d = 30.0 * 86400.0
  assert (
    is_cache_fresh(
      slot_0400 - 28.0 * 86400.0 + 30.0,
      ttl_30d,
      now=slot_0400,
      schedule_window=win_scheduled,
    )
    is True
  )
  assert (
    is_cache_fresh(
      slot_0400 - 29.0 * 86400.0 - 600.0,
      ttl_30d,
      now=slot_0400,
      schedule_window=win_scheduled,
    )
    is False
  )

  # 5. Short 12h TTL guard: manual run at 04:05 expires 16:05 (< next 04:00).
  # Immediate second manual run at 04:06 must NOT re-fetch in a loop.
  ttl_12h = 12.0 * 3600.0
  saved_0405 = slot_0400 + 300.0
  assert (
    is_cache_fresh(
      saved_0405, ttl_12h, now=saved_0405 + 60.0, schedule_window=win_scheduled
    )
    is True
  )
  assert slot_next > saved_0405


def test_schedule_config_parsing_examples_and_banner(tmp_path: Path) -> None:
  """Verify `ScheduleConfig` YAML loading, validation, strict, & banner."""
  creds_path = tmp_path / "credentials.yaml"
  _write_creds(creds_path)

  # Defaults when `schedule:` omitted
  cfg_def = load_config(_write_cfg(tmp_path, creds_path=creds_path))
  assert cfg_def.schedule == ScheduleConfig(
    enabled=True, time="04:00", timezone=None
  )
  assert cfg_def.to_dict()["schedule"] == {
    "enabled": True,
    "time": "04:00",
    "timezone": None,
  }

  # Explicit valid schedule + strict: true passes unknown-key checks
  cfg_custom = load_config(
    _write_cfg(
      tmp_path,
      creds_path=creds_path,
      schedule_block="""\
strict: true
schedule:
  enabled: true
  time: "4:30"
  timezone: "America/Toronto"
""",
    )
  )
  assert cfg_custom.schedule.time == "04:30"
  assert cfg_custom.schedule.timezone == "America/Toronto"

  # Disabled schedule returns None for schedule_window()
  cfg_off = load_config(
    _write_cfg(
      tmp_path,
      creds_path=creds_path,
      schedule_block="""\
schedule:
  enabled: false
  time: "04:00"
""",
    )
  )
  assert cfg_off.schedule.enabled is False
  assert cfg_off.schedule_window() is None

  # Invalid schedule variants raise ValueError
  for bad_sched in (
    "schedule: true\n",
    "schedule:\n  enabled: 'yes'\n",
    "schedule:\n  time: 14:00\n",
    'schedule:\n  time: "25:00"\n',
    'schedule:\n  timezone: "Bad/Zone"\n',
    "schedule:\n  timezone: 123\n",
  ):
    bad_path = _write_cfg(
      tmp_path, creds_path=creds_path, schedule_block=bad_sched
    )
    with pytest.raises(ValueError):
      load_config(bad_path, persist_credential_updates=False)

  # Strict mode catches unknown keys under `schedule:`
  unknown_cfg = _write_cfg(
    tmp_path,
    creds_path=creds_path,
    schedule_block="""\
strict: true
schedule:
  enabled: true
  bogus_key: 1
""",
  )
  with pytest.raises(ValueError, match="schedule.bogus_key"):
    load_config(unknown_cfg, persist_credential_updates=False)

  # Documented example configs validate with ScheduleConfig
  for template in (
    REPO_ROOT / "config.example.yaml",
    REPO_ROOT / "docker" / "config.docker.yaml",
  ):
    tpl_raw = template.read_text(encoding="utf-8")
    test_tpl = tmp_path / template.name
    test_tpl.write_text(
      tpl_raw.replace('"/config/credentials.yaml"', f'"{creds_path}"').replace(
        '"credentials.yaml"', f'"{creds_path}"'
      ),
      encoding="utf-8",
    )
    loaded_tpl = load_config(test_tpl, persist_credential_updates=False)
    assert loaded_tpl.schedule == ScheduleConfig(
      enabled=True, time="04:00", timezone=None
    )

  # Serve banner surfaces Auto-Refresh line cleanly for enabled and disabled
  write_minimal_xtream_export(
    cfg_custom.resolve_path(cfg_custom.output.xtream_dir)
  )
  srv_en = UnifiedServeServer.from_config(cfg_custom)
  srv_dis = UnifiedServeServer.from_config(cfg_off)
  snap = srv_en.xtream_app.store.get_snapshot()
  with setup_logging(LoggingConfig(), project_root=tmp_path) as log_mgr:
    banner_en = str(
      render_serve_banner(srv_en, cfg_custom, snap, log_mgr).renderable
    )
    banner_dis = str(
      render_serve_banner(srv_dis, cfg_off, snap, log_mgr).renderable
    )
  assert "Auto-Refresh:" in banner_en
  assert "daily at 04:30 America/Toronto" in banner_en
  assert "schedule.enabled: false" in banner_dis


@pytest.mark.asyncio
async def test_pipeline_fetchers_honor_next_run_lookahead(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  """Verify lineup, catalog, & logo caches refresh before the next run."""
  # Scenario at 2026-06-15 04:00:05 UTC (04:00 UTC schedule; next run is +24h).
  now_ts = datetime(2026, 6, 15, 4, 0, 5, tzinfo=timezone.utc).timestamp()
  monkeypatch.setattr(
    "bellhop.pipeline.lineup_retriever.time.time", lambda: now_ts
  )
  monkeypatch.setattr(
    "bellhop.pipeline.catalog_fetcher.time.time", lambda: now_ts
  )

  # 1. Phase 1 Lineup: 29d 12h old with 30d TTL -> expires before next 04:00!
  class _CountSdProvider(LineupProvider):
    calls = 0

    async def fetch_raw_lineup(
      self, lineup_id: str, *, postal_code: str = ""
    ) -> RawSdLineup:
      _ = postal_code
      self.calls += 1
      return RawSdLineup.from_payload(lineup_id, make_mock_sd_lineup_payload())

  cfg_en = AppConfig(
    project_root=tmp_path,
    accounts=(make_test_account(upstream_username="u", upstream_password="p"),),
    lineup=LineupConfig(lineup_id="CAN-0000001-X", refresh_days=30.0),
    state=StateConfig(state_dir=Path("state")),
    schedule=ScheduleConfig(enabled=True, time="04:00", timezone="UTC"),
  )
  write_mock_sd_snapshot(
    tmp_path / "state",
    make_mock_sd_lineup_payload(),
    saved_ts=now_ts - (29.5 * 86400.0),
  )

  # With schedule disabled -> strictly age-based -> cache hit (calls=0)
  cfg_dis = AppConfig(
    project_root=tmp_path,
    accounts=cfg_en.accounts,
    lineup=cfg_en.lineup,
    state=cfg_en.state,
    schedule=ScheduleConfig(enabled=False),
  )
  prov = _CountSdProvider()
  lu_dis = await retrieve_raw_lineup(cfg_dis, provider=prov)
  assert lu_dis.from_cache is True
  assert prov.calls == 0

  # With schedule enabled -> expires before next run -> fetches fresh (calls=1)
  lu_en = await retrieve_raw_lineup(cfg_en, provider=prov)
  assert lu_en.from_cache is False
  assert prov.calls == 1

  # 2. Phase 2 Catalog: saved yesterday at 04:00:15 (24h TTL -> expires in
  # 10s, before tomorrow's 04:00 run), so proactive refresh triggers.
  calls = {"n": 0}

  def _xt_handler(req: web.Request) -> web.Response:
    calls["n"] += 1
    act = req.query.get("action")
    if act is None:
      return web.json_response(
        {
          "user_info": {
            "username": "u",
            "status": "Active",
            "max_connections": "1",
          }
        }
      )
    if act == "get_live_categories":
      return web.json_response([{"category_id": "1", "category_name": "News"}])
    return web.json_response(
      [{"stream_id": 1, "name": "C1", "category_id": "1"}]
    )

  async with MockHttpServer(_xt_handler) as mock, mock.new_session() as client:
    xt_cfg_en = AppConfig(
      project_root=tmp_path,
      accounts=(
        make_test_account(upstream_username="u", upstream_password="p"),
      ),
      xtream=XtreamConfig(server_url=mock.base_url, cache_ttl_hours=24.0),
      state=StateConfig(state_dir=Path("state")),
      schedule=ScheduleConfig(enabled=True, time="04:00", timezone="UTC"),
    )
    cat_path = xt_cfg_en.catalog_snapshot_path()
    cat_path.parent.mkdir(parents=True, exist_ok=True)
    write_private_json(
      cat_path,
      {
        "saved_timestamp": now_ts - 86390.0,
        "account": {"username": "u"},
        "categories": {"1": "News"},
        "streams": [{"stream_id": 1, "name": "C1", "category_id": "1"}],
      },
    )
    r1 = await fetch_daily_iptv_catalog(xt_cfg_en, client=client)
    assert r1.from_cache is False
    assert calls["n"] == 3
    # Subsequent check immediately hits cache!
    r2 = await fetch_daily_iptv_catalog(xt_cfg_en, client=client)
    assert r2.from_cache is True
    assert calls["n"] == 3

  # 3. Phase 5 Logos: 29.5d logo revalidates before next run
  from io import BytesIO

  from PIL import Image

  buf = BytesIO()
  Image.new("RGBA", (32, 32), (20, 120, 220, 255)).save(buf, format="PNG")
  png_bytes = buf.getvalue()
  logo_fetches = {"n": 0}

  def _logo_handler(req: web.Request) -> web.Response:
    _ = req
    logo_fetches["n"] += 1
    return web.Response(
      body=png_bytes,
      content_type="image/png",
      headers={"ETag": '"v1"'},
    )

  win_today = compute_schedule_window("04:00", tz_name="UTC", now=now_ts)
  cur_clock = [now_ts - 29.5 * 86400.0]

  async with MockHttpServer(_logo_handler) as logo_mock:
    svc = LogoCacheService(
      tmp_path / "logos",
      config=LogoSyncConfig(refresh_days=30.0),
      session_factory=logo_mock.session_factory,
      clock=lambda: cur_clock[0],
    )
    cands = {
      "st1": [LogoCandidate(url="http://cdn.example/l.png", source="iptv_org")]
    }
    await svc.sync_stations(
      cands, allow_private_origins=[("127.0.0.1", logo_mock.port)]
    )
    assert logo_fetches["n"] == 1

    cur_clock[0] = now_ts
    # Without schedule_window: 29.5d <= 30d -> cached (0 fetches)
    _, st_no_win = await svc.sync_stations(
      cands, allow_private_origins=[("127.0.0.1", logo_mock.port)]
    )
    assert st_no_win.cache_hits == 1
    assert logo_fetches["n"] == 1

    # With schedule_window expiring before tomorrow 04:00 -> revalidates (200)
    await svc.sync_stations(
      cands,
      schedule_window=win_today,
      allow_private_origins=[("127.0.0.1", logo_mock.port)],
    )
    assert logo_fetches["n"] == 2


@pytest.mark.asyncio
async def test_find_due_pipeline_reasons_and_scheduler_loop(
  tmp_path: Path,
) -> None:
  """Verify cold-start trigger, due checks, fake clock wakes, & error paths."""
  creds_path = tmp_path / "credentials.yaml"
  _write_creds(creds_path)
  cfg_path = _write_cfg(
    tmp_path,
    creds_path=creds_path,
    server_url="http://panel.example",
    logos_enabled=True,
    epg_verify=False,
    schedule_block="""\
schedule:
  enabled: true
  time: "04:00"
  timezone: "UTC"
""",
  )
  cfg = load_config(cfg_path)
  slot_today = datetime(2026, 6, 15, 4, 0, tzinfo=timezone.utc).timestamp()
  base_ts = slot_today - 60.0

  # Cold start (no exported bundles) is ALWAYS due to initialize deploys
  assert find_due_pipeline_reasons(cfg, now=base_ts) == ["exports_missing"]

  # Populate valid export + snapshots fresh past today's 04:00 UTC window
  write_minimal_xtream_export(cfg.resolve_path(cfg.output.xtream_dir))
  fresh_ts = base_ts
  write_mock_sd_snapshot(
    tmp_path / "state",
    make_mock_sd_lineup_payload(),
    saved_ts=fresh_ts,
  )
  cat_path = cfg.catalog_snapshot_path()
  cat_path.parent.mkdir(parents=True, exist_ok=True)
  write_private_json(cat_path, {"saved_timestamp": fresh_ts})
  logos_idx = cfg.logos_dir() / "index.json"
  logos_idx.parent.mkdir(parents=True, exist_ok=True)
  write_private_json(
    logos_idx,
    {
      "schema_version": 2,
      "entries": {
        "http://img.example/a.png": {"status": "ok", "fetched_at": fresh_ts}
      },
    },
  )

  assert find_due_pipeline_reasons(cfg, now=base_ts) == []
  # At 04:01, a 24h catalog saved at 03:59 expires before tomorrow's 04:00
  assert find_due_pipeline_reasons(cfg, now=slot_today + 60.0) == ["catalog"]

  # Oldest logo > 29d old triggers both lookahead reasons until catalog runs
  write_private_json(
    logos_idx,
    {
      "schema_version": 2,
      "entries": {
        "http://img.example/new.png": {"status": "ok", "fetched_at": fresh_ts},
        "http://img.example/old.png": {
          "status": "ok",
          "fetched_at": fresh_ts - 29.5 * 86400.0,
        },
      },
    },
  )
  assert find_due_pipeline_reasons(cfg, now=slot_today + 60.0) == [
    "catalog",
    "logos",
  ]
  write_private_json(cat_path, {"saved_timestamp": slot_today + 30.0})
  assert find_due_pipeline_reasons(cfg, now=slot_today + 60.0) == ["logos"]

  # Use a 36h catalog TTL so 03:59 snapshot stays valid past Day 2 04:00 and
  # becomes lookahead-due on Day 2 04:00:02 before Day 3 04:00.
  cfg_path = _write_cfg(
    tmp_path,
    creds_path=creds_path,
    server_url="http://panel.example",
    logos_enabled=True,
    epg_verify=False,
    refresh_hours=36.0,
    schedule_block="""\
schedule:
  enabled: true
  time: "04:00"
  timezone: "UTC"
""",
  )
  cfg = load_config(cfg_path)
  write_private_json(cat_path, {"saved_timestamp": fresh_ts})
  write_private_json(
    logos_idx,
    {
      "schema_version": 2,
      "entries": {
        "http://img.example/new.png": {"status": "ok", "fetched_at": fresh_ts}
      },
    },
  )

  # Subprocess command builder includes -c <config_file> and --quiet
  cmd = build_pipeline_subprocess_cmd(cfg)
  assert cmd == [
    sys.executable,
    "-m",
    "bellhop",
    "run",
    "--quiet",
    "-c",
    str(cfg_path.resolve()),
  ]

  # Background scheduler loop with fake clock:
  # Must NOT run at start (03:59), skip if fresh, and fire once at Day 2 04:00.
  fake_now = [base_ts]
  launched: list[list[str]] = []
  next_rc = [0]
  raise_err = [False]

  async def _fake_runner(
    cmd_args: Sequence[str], _cwd: Path
  ) -> tuple[int, str]:
    launched.append(list(cmd_args))
    if raise_err[0]:
      raise RuntimeError("boom")
    return next_rc[0], "stderr msg" if next_rc[0] else ""

  mgr = ConfigManager(cfg_path, initial_config=cfg)
  sched = PipelineScheduler(
    mgr,
    clock=lambda: fake_now[0],
    command_runner=_fake_runner,
    poll_cap_sec=0.05,
  )
  await sched.start()
  try:
    assert sched.is_running is True
    await asyncio.sleep(0.12)
    assert launched == []  # Did not run on startup

    # Advance to Day 1 04:00:05 when everything stays valid -> skips cleanly
    fake_now[0] = slot_today + 5.0
    await asyncio.sleep(0.15)
    assert launched == []

    # Advance to Day 2 04:00:02: 36h catalog expires 15:59 < Day 3 04:00
    fake_now[0] = datetime(
      2026, 6, 16, 4, 0, 2, tzinfo=timezone.utc
    ).timestamp()
    for _ in range(20):
      if launched:
        break
      await asyncio.sleep(0.05)
    assert len(launched) == 1
    # Staying at the same timestamp must not double-trigger
    await asyncio.sleep(0.12)
    assert len(launched) == 1

    # Direct cycle calls covering exit 3 (lock busy), error, exc, & disabled
    next_rc[0] = EXIT_PIPELINE_LOCK_BUSY
    res_busy = await sched.run_cycle_if_due(now=fake_now[0])
    assert res_busy.triggered is True
    assert res_busy.exit_code == EXIT_PIPELINE_LOCK_BUSY

    next_rc[0] = 2
    res_fail = await sched.run_cycle_if_due(now=fake_now[0])
    assert res_fail.exit_code == 2

    raise_err[0] = True
    res_err = await sched.run_cycle_if_due(now=fake_now[0])
    assert res_err.triggered is True
    assert res_err.exit_code == 1
    raise_err[0] = False

    # Live disable in config.yaml -> skipped without restart
    cfg_path.write_text(
      cfg_path.read_text(encoding="utf-8").replace(
        "schedule:\n  enabled: true",
        "schedule:\n  enabled: false",
        1,
      ),
      encoding="utf-8",
    )
    os_utime_bump = time.time() + 5.0
    os.utime(cfg_path, (os_utime_bump, os_utime_bump))
    res_dis = await sched.run_cycle_if_due()
    assert res_dis.triggered is False
    assert res_dis.reasons == ()
  finally:
    await sched.stop()
  assert sched.is_running is False


@pytest.mark.asyncio
async def test_scheduler_e2e_real_subprocess_and_serve_ipc_reload(
  tmp_path: Path,
) -> None:
  """Verify real `bellhop run` child updates live `UnifiedServeServer`."""
  fake_xt = FakeXtreamServer(
    username="up_user",
    password="up_secret",
    categories=[{"category_id": "10", "category_name": "CANADA FR"}],
    streams=[
      FakeStreamDef(
        stream_id=710101,
        name="CA-FR: ICI RADIO-CANADA MONTREAL HD",
        category_id="10",
        epg_channel_id="ICITeleMontreal.ca",
      )
    ],
  )
  await fake_xt.start()
  try:
    creds_path = tmp_path / "credentials.yaml"
    _write_creds(creds_path)
    cfg_path = _write_cfg(
      tmp_path,
      creds_path=creds_path,
      server_url=fake_xt.base_url,
      logos_enabled=False,
      epg_verify=False,
      schedule_block="""\
schedule:
  enabled: true
  time: "04:00"
  timezone: "UTC"
""",
    )
    # Pre-seed fresh SD lineup so child stays local to FakeXtreamServer
    write_mock_sd_snapshot(
      tmp_path / "state",
      make_mock_sd_lineup_payload(
        lineup_id="CAN-0000001-X",
        stations=[
          {
            "stationID": "10101",
            "name": "ICI Radio-Canada Télé (Montréal)",
            "callsign": "CBFTDT",
            "affiliate": "SRC",
            "broadcastLanguage": ["fr"],
          }
        ],
        channel_map=[{"stationID": "10101", "channel": "1101"}],
      ),
      saved_ts=time.time() - 60.0,
    )

    cfg = load_config(cfg_path)
    mgr = ConfigManager(cfg_path, initial_config=cfg)
    server = UnifiedServeServer.from_config(cfg, config_manager=mgr)
    assert server.scheduler is not None

    await server.start()
    try:
      assert server.scheduler.is_running is True
      # 1. Cold start: no exports -> /api/lineup is empty
      async with TestHttpClient(
        base_url=f"http://127.0.0.1:{server.bound_port}", timeout=10.0
      ) as client:
        assert (
          await client.post(
            "/api/auth/login",
            json={"email": "admin@example.com", "password": TEST_WEB_PASSWORD},
          )
        ).status_code == 200
        before = (await client.get("/api/lineup")).json()
        assert before["channels"] == []

        # 2. With PipelineLock held, real subprocess exits 3 cleanly
        with PipelineLock(cfg.pipeline_lock_path()):
          busy_res = await server.scheduler.run_cycle_if_due()
          assert busy_res.triggered is True
          assert busy_res.exit_code == EXIT_PIPELINE_LOCK_BUSY

        # 3. Release lock -> real `bellhop run --quiet` exports & IPC reloads
        real_res = await server.scheduler.run_cycle_if_due()
        assert real_res.triggered is True
        assert real_res.reasons == ("exports_missing",)
        assert real_res.exit_code == 0

        after = (await client.get("/api/lineup")).json()
        assert len(after["channels"]) == 1
        assert after["channels"][0]["channel_id"] == "10101"
    finally:
      await server.stop()
    assert server.scheduler.is_running is False
  finally:
    await fake_xt.stop()

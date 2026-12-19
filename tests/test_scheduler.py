"""Tests for daily scheduling, next-run cache horizon, & `PipelineScheduler`."""

from __future__ import annotations

import asyncio
import logging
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
from bellhop.common.file_utils import read_json_mapping, write_private_json
from bellhop.common.ipc import PipelineLock
from bellhop.common.logging_utils import LoggingConfig, setup_logging
from bellhop.common.schedule import (
  DEFAULT_SCHEDULE_TIME,
  ScheduleWindow,
  compute_schedule_window,
  compute_stream_fingerprint,
  compute_url_fingerprint,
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
  inspect_admin_pipeline_status,
  inspect_probing_health,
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
  validation_enabled: bool = False,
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
  validation:
    enabled: {str(validation_enabled).lower()}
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

  # Subprocess command builder includes -c <config_file>, --quiet, & --log-level
  cmd = build_pipeline_subprocess_cmd(cfg)
  assert cmd == [
    sys.executable,
    "-m",
    "bellhop",
    "run",
    "--quiet",
    "--log-level",
    cfg.logging.level,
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


def test_find_due_pipeline_reasons_validation_policy(tmp_path: Path) -> None:
  """Verify scheduler `validation` reason honours pool ages, & null caps."""
  from datetime import timedelta

  day0 = datetime(2026, 6, 1, 4, 0, 1, tzinfo=timezone.utc)
  day0_ts = day0.timestamp()
  win0 = compute_schedule_window("04:00", tz_name="UTC", now=day0_ts)

  creds_path = tmp_path / "credentials.yaml"
  _write_creds(creds_path)
  write_minimal_xtream_export(tmp_path / "output" / "xtream")

  ufp1 = compute_url_fingerprint("http://provider.example/live/u/p/101.ts")
  ufp2 = compute_url_fingerprint("http://provider.example/live/u/p/102.ts")
  fp1 = compute_stream_fingerprint("CA", "CA: ONE", ufp1)
  fp2 = compute_stream_fingerprint("CA", "CA: TWO", ufp2)

  # 1. Absent mapping -> no validation due even when enabled.
  cfg_path = _write_cfg(
    tmp_path,
    creds_path=creds_path,
    validation_enabled=True,
    schedule_block="""\
schedule:
  enabled: true
  time: "04:00"
  timezone: "UTC"
""",
  )
  cfg_on = load_config(cfg_path)
  write_mock_sd_snapshot(
    tmp_path / "state",
    make_mock_sd_lineup_payload(lineup_id="CAN-0000001-X"),
    saved_ts=day0_ts - 60.0,
  )
  assert (
    find_due_pipeline_reasons(cfg_on, now=day0_ts, schedule_window=win0) == []
  )

  # 2. Candidates present without probes -> due only when enabled.
  mapping_path = cfg_on.mapping_path_for()
  probes_path = cfg_on.stream_probes_path()

  def _write_mapping(with_candidates: bool = True) -> None:
    cands = (
      [
        {
          "stream_id": 101,
          "name": "CA: ONE",
          "category_name": "CA",
          "url_fingerprint": ufp1,
        },
        {
          "stream_id": 102,
          "name": "CA: TWO",
          "category_name": "CA",
          "url_fingerprint": ufp2,
        },
      ]
      if with_candidates
      else []
    )
    write_private_json(
      mapping_path,
      {
        "version": 1,
        "channels": {
          "c1": {
            "chno": 1,
            "name": "One",
            "candidates": cands,
          }
        },
      },
    )

  _write_mapping(with_candidates=False)
  assert (
    find_due_pipeline_reasons(cfg_on, now=day0_ts, schedule_window=win0) == []
  )

  _write_mapping(with_candidates=True)
  assert find_due_pipeline_reasons(
    cfg_on, now=day0_ts, schedule_window=win0
  ) == ["validation"]

  cfg_off = load_config(
    _write_cfg(
      tmp_path,
      creds_path=creds_path,
      validation_enabled=False,
      schedule_block="""\
schedule:
  enabled: true
  time: "04:00"
  timezone: "UTC"
""",
    )
  )
  assert (
    find_due_pipeline_reasons(cfg_off, now=day0_ts, schedule_window=win0) == []
  )

  # Restore enabled config file for remaining checks.
  cfg_on = load_config(
    _write_cfg(
      tmp_path,
      creds_path=creds_path,
      validation_enabled=True,
      schedule_block="""\
schedule:
  enabled: true
  time: "04:00"
  timezone: "UTC"
""",
    )
  )

  # 3. Mismatched fingerprint, empty fingerprint, or invalid timestamp -> due.
  write_private_json(
    probes_path,
    {
      "version": 1,
      "probes": {
        "101": {
          "stream_id": 101,
          "ok": True,
          "checked_at": day0.isoformat(),
          "stream_fingerprint": fp1,
        },
        "102": {
          "stream_id": 102,
          "ok": True,
          "checked_at": day0.isoformat(),
          "stream_fingerprint": "wrongfp000000000",
        },
      },
    },
  )
  assert find_due_pipeline_reasons(
    cfg_on, now=day0_ts, schedule_window=win0
  ) == ["validation"]
  write_private_json(
    probes_path,
    {
      "version": 1,
      "probes": {
        "101": {
          "stream_id": 101,
          "ok": True,
          "checked_at": day0.isoformat(),
          "stream_fingerprint": fp1,
        },
        "102": {
          "stream_id": 102,
          "ok": True,
          "checked_at": "not-a-ts",
          "stream_fingerprint": fp2,
        },
      },
    },
  )
  assert find_due_pipeline_reasons(
    cfg_on, now=day0_ts, schedule_window=win0
  ) == ["validation"]

  # 4. Both fresh on Day 0 -> not due; Day 1 (1/N paced) -> due until 1 runs.
  write_private_json(
    probes_path,
    {
      "version": 1,
      "probes": {
        "101": {
          "stream_id": 101,
          "ok": True,
          "checked_at": day0.isoformat(),
          "stream_fingerprint": fp1,
        },
        "102": {
          "stream_id": 102,
          "ok": True,
          "checked_at": day0.isoformat(),
          "stream_fingerprint": fp2,
        },
      },
    },
  )
  later0_ts = (day0 + timedelta(hours=2)).timestamp()
  win0_later = compute_schedule_window("04:00", tz_name="UTC", now=later0_ts)
  assert (
    find_due_pipeline_reasons(cfg_on, now=later0_ts, schedule_window=win0_later)
    == []
  )

  day1 = day0 + timedelta(days=1)
  day1_ts = day1.timestamp()
  win1 = compute_schedule_window("04:00", tz_name="UTC", now=day1_ts)
  assert find_due_pipeline_reasons(
    cfg_on, now=day1_ts, schedule_window=win1
  ) == ["validation"]

  # Updating stream 101 to Day 1 fulfills the 1/2 daily target -> not due.
  write_private_json(
    probes_path,
    {
      "version": 1,
      "probes": {
        "101": {
          "stream_id": 101,
          "ok": True,
          "checked_at": day1.isoformat(),
          "stream_fingerprint": fp1,
        },
        "102": {
          "stream_id": 102,
          "ok": True,
          "checked_at": day0.isoformat(),
          "stream_fingerprint": fp2,
        },
      },
    },
  )
  day1_after_ts = (day1 + timedelta(hours=1)).timestamp()
  win1_after = compute_schedule_window(
    "04:00", tz_name="UTC", now=day1_after_ts
  )
  assert (
    find_due_pipeline_reasons(
      cfg_on, now=day1_after_ts, schedule_window=win1_after
    )
    == []
  )

  # 5. Failed stream checked 7h ago -> overdue (>= 6h); < 1h or 3h -> skipped.
  day1_mid = day1 + timedelta(hours=10)
  day1_mid_ts = day1_mid.timestamp()
  win1_mid = compute_schedule_window("04:00", tz_name="UTC", now=day1_mid_ts)
  write_private_json(
    probes_path,
    {
      "version": 1,
      "probes": {
        "101": {
          "stream_id": 101,
          "ok": True,
          "checked_at": day1_mid.isoformat(),
          "stream_fingerprint": fp1,
        },
        "102": {
          "stream_id": 102,
          "ok": False,
          "checked_at": (day1_mid - timedelta(hours=23)).isoformat(),
          "stream_fingerprint": fp2,
        },
      },
    },
  )
  assert find_due_pipeline_reasons(
    cfg_on, now=day1_mid_ts, schedule_window=win1_mid
  ) == ["validation"]

  write_private_json(
    probes_path,
    {
      "version": 1,
      "probes": {
        "101": {
          "stream_id": 101,
          "ok": True,
          "checked_at": day1_mid.isoformat(),
          "stream_fingerprint": fp1,
        },
        "102": {
          "stream_id": 102,
          "ok": False,
          "checked_at": (day1_mid - timedelta(hours=3)).isoformat(),
          "stream_fingerprint": fp2,
        },
      },
    },
  )
  assert (
    find_due_pipeline_reasons(cfg_on, now=day1_mid_ts, schedule_window=win1_mid)
    == []
  )

  # 6. `max_age_hours: null` suppresses revalidation even for very old probes.
  null_cfg_path = tmp_path / "config_null.yaml"
  null_cfg_path.write_text(
    f"""\
credentials_file: "{creds_path}"
paths:
  cache_dir: "{tmp_path / "cache"}"
  state_dir: "{tmp_path / "state"}"
  log_dir: "{tmp_path / "logs"}"
  mapping_path: "{mapping_path}"
  report_path: "{tmp_path / "output" / "lineup_report.json"}"
  xtream_output_dir: "{tmp_path / "output" / "xtream"}"
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
    refresh_days: 30.0
  validation:
    enabled: true
    unchanged:
      min_age_hours: 18.0
      max_age_hours: null
    failed:
      min_age_hours: 1.0
      max_age_hours: null
  logos:
    enabled: false
  epg:
    verify: false
schedule:
  enabled: true
  time: "04:00"
  timezone: "UTC"
""",
    encoding="utf-8",
  )
  cfg_null = load_config(null_cfg_path)
  day20_ts = (day0 + timedelta(days=20)).timestamp()
  win20 = compute_schedule_window("04:00", tz_name="UTC", now=day20_ts)
  write_mock_sd_snapshot(
    tmp_path / "state",
    make_mock_sd_lineup_payload(lineup_id="CAN-0000001-X"),
    saved_ts=day20_ts - 60.0,
  )
  assert (
    find_due_pipeline_reasons(cfg_null, now=day20_ts, schedule_window=win20)
    == []
  )


def test_inspect_probing_health_and_admin_pipeline_status(
  tmp_path: Path,
) -> None:
  """Verify probing health, report vs bundle fallback, & last_run summaries."""
  import json

  creds_path = tmp_path / "credentials.yaml"
  creds_path.write_text(
    f"""\
accounts:
  ops:
    email: "ops@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    upstream_username: "u_ops"
    upstream_password: "secret_pw_ops"
    pipeline: true
""",
    encoding="utf-8",
  )
  cfg_path = tmp_path / "config.yaml"
  mapping_path = tmp_path / "state" / "channel_mapping.json"
  probes_path = tmp_path / "state" / "stream_probes.json"
  report_path = tmp_path / "output" / "lineup_report.json"
  xt_dir = tmp_path / "output" / "xtream"
  cfg_path.write_text(
    f"""\
credentials_file: "{creds_path}"
paths:
  cache_dir: "{tmp_path / "cache"}"
  state_dir: "{tmp_path / "state"}"
  log_dir: "{tmp_path / "logs"}"
  mapping_path: "{mapping_path}"
  report_path: "{report_path}"
  xtream_output_dir: "{xt_dir}"
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
    refresh_days: 7.0
  validation:
    enabled: true
    unchanged:
      min_age_hours: 18.0
      max_age_hours: 42.0
    failed:
      min_age_hours: 1.0
      max_age_hours: 6.0
schedule:
  enabled: true
  time: "04:00"
  timezone: "UTC"
""",
    encoding="utf-8",
  )
  cfg = load_config(cfg_path)
  now_dt = datetime(2026, 6, 10, 5, 0, tzinfo=timezone.utc)
  now_ts = now_dt.timestamp()
  win = compute_schedule_window("04:00", tz_name="UTC", now=now_ts)

  # 1. Probing health counts OK, Failed, Unprobed, and due_now accurately.
  fp_ok = compute_stream_fingerprint("CA News", "News 1", "fp_1")
  fp_fail = compute_stream_fingerprint("CA News", "News 2", "fp_2")
  fp_unp = compute_stream_fingerprint("CA News", "News 3", "fp_3")
  assert fp_unp
  write_private_json(
    mapping_path,
    {
      "updated_at": now_dt.isoformat(),
      "last_summary": {
        "new_slots": 3,
        "upgraded_slots": 1,
        "replaced_missing_slots": 0,
        "replaced_invalid_slots": 1,
        "candidates_updated_slots": 0,
        "unchanged_slots": 10,
        "removed_channel_ids": ["c999"],
      },
      "channels": {
        "c1": {
          "candidates": [
            {
              "stream_id": 101,
              "category_name": "CA News",
              "name": "News 1",
              "url_fingerprint": "fp_1",
            },
            {
              "stream_id": 102,
              "category_name": "CA News",
              "name": "News 2",
              "url_fingerprint": "fp_2",
            },
            {
              "stream_id": 103,
              "category_name": "CA News",
              "name": "News 3",
              "url_fingerprint": "fp_3",
            },
          ]
        }
      },
    },
  )
  write_private_json(
    probes_path,
    {
      "version": 1,
      "probes": {
        "101": {
          "stream_id": 101,
          "ok": True,
          "checked_at": (now_dt.replace(hour=4, minute=30)).isoformat(),
          "stream_fingerprint": fp_ok,
        },
        "102": {
          "stream_id": 102,
          "ok": False,
          "checked_at": "2026-06-09T04:00:00+00:00",
          "stream_fingerprint": fp_fail,
        },
      },
    },
  )
  ph = inspect_probing_health(cfg, now=now_ts, schedule_window=win)
  assert ph.validation_enabled is True
  assert ph.total_candidate_streams == 3
  assert ph.validated_ok == 1
  assert ph.validated_failed == 1
  assert ph.unprobed == 1
  assert ph.due_now >= 2  # unprobed 103 + stale failed 102

  # 2. Bundle fallback uses ExportMissingChannelRecord attrs.
  write_minimal_xtream_export(xt_dir)
  bundle_file = xt_dir / "bellhop_xtream_playlist.json"
  bundle_doc = json.loads(bundle_file.read_text(encoding="utf-8"))
  bundle_doc["lineup_info"] = {"lineup_id": "CAN-BUNDLE-99"}
  bundle_doc["missing_channels"] = [
    {
      "chno": 900,
      "channel_number": "900",
      "name": "Dead Ch",
      "status": "failed_validation",
      "reason": "HTTP 404",
    },
    {
      "chno": 901,
      "channel_number": "901",
      "name": "NoMatch Ch",
      "status": "unmatched",
      "reason": "No match",
    },
  ]
  bundle_file.write_text(json.dumps(bundle_doc), encoding="utf-8")

  snap_bundle = inspect_admin_pipeline_status(cfg, now=now_ts)
  assert snap_bundle.last_run["has_run"] is True
  assert snap_bundle.last_run["trigger"] == "existing"
  assert snap_bundle.last_run["new_channels"] == 3
  assert snap_bundle.last_run["changed_channels"] == 2
  assert snap_bundle.last_run["unchanged_channels"] == 10
  assert snap_bundle.last_run["removed_channels"] == 1
  assert len(snap_bundle.lineups) == 1
  lu_row = snap_bundle.lineups[0]
  assert lu_row["lineup_id"] == "CAN-BUNDLE-99"
  assert lu_row["failed_validation"] == 1
  assert lu_row["unmatched"] == 1
  assert lu_row["total_channels"] == lu_row["active_channels"] + 2

  # 3. Report + explicit last_run.json override fallbacks cleanly.
  write_private_json(
    report_path,
    {
      "lineup_id": "CAN-REPORT-1",
      "generated_at": "2026-06-10T04:05:00Z",
      "summary": {
        "total_lineup_channels": 50,
        "active_channels_emitted": 48,
        "failed_validation": 1,
        "unmatched": 1,
        "coverage_percent": 96.0,
      },
    },
  )
  write_private_json(
    cfg.last_run_path(),
    {
      "schema_version": 1,
      "status": "ok",
      "trigger": "manual",
      "started_at": "2026-06-10T04:00:00Z",
      "finished_at": "2026-06-10T04:05:00Z",
      "duration_sec": 300.0,
      "executed_phases": ["lineup", "catalog", "match", "validate", "export"],
      "skipped_phases": [],
      "new_channels": 5,
      "changed_channels": 2,
      "unchanged_channels": 41,
      "removed_channels": 1,
      "probed_streams": 8,
      "probed_ok": 7,
      "probed_failed": 1,
      "validation_due": 2,
      "validation_skipped_reason": None,
      "error": None,
    },
  )
  snap_rep = inspect_admin_pipeline_status(cfg, now=now_ts)
  assert snap_rep.last_run["trigger"] == "manual"
  assert snap_rep.last_run["probed_ok"] == 7
  assert snap_rep.last_run["probed_failed"] == 1
  assert snap_rep.lineups[0]["lineup_id"] == "CAN-REPORT-1"
  assert snap_rep.lineups[0]["coverage_percent"] == 96.0


@pytest.mark.asyncio
async def test_scheduler_manual_sync_trigger_conflicts_and_error_redaction(
  tmp_path: Path,
) -> None:
  """Cover trigger_manual_run, busy guards, and secret-redacted failure logs."""
  creds_path = tmp_path / "credentials.yaml"
  secret_pw = "ultra_secret_xtream_pw"
  creds_path.write_text(
    f"""\
accounts:
  ops:
    email: "ops@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    upstream_username: "u_ops"
    upstream_password: "{secret_pw}"
    pipeline: true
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
  log_dir: "{tmp_path / "logs"}"
  mapping_path: "{tmp_path / "state" / "channel_mapping.json"}"
  report_path: "{tmp_path / "output" / "lineup_report.json"}"
  xtream_output_dir: "{tmp_path / "output" / "xtream"}"
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
    refresh_days: 7.0
schedule:
  enabled: true
  time: "04:00"
  timezone: "UTC"
""",
    encoding="utf-8",
  )
  mgr = ConfigManager(cfg_path)
  cfg = mgr.get()
  assert "--force-refresh" in build_pipeline_subprocess_cmd(
    cfg, force_refresh=("lineup", "catalog", "epg")
  )

  gate = asyncio.Event()
  calls: list[list[str]] = []
  next_rc = 0
  next_err = ""

  async def _fake_runner(cmd: Sequence[str], _cwd: Path) -> tuple[int, str]:
    calls.append(list(cmd))
    await gate.wait()
    return next_rc, next_err

  sched = PipelineScheduler(mgr, command_runner=_fake_runner)
  try:
    started, msg = await sched.trigger_manual_run()
    assert started is True and "started" in msg.lower()
    assert sched.is_sync_in_progress is True

    # Second concurrent trigger & scheduled cycle while active both refuse/skip.
    started2, msg2 = await sched.trigger_manual_run()
    assert started2 is False and "already" in msg2.lower()

    now_ts = datetime(2026, 6, 10, 4, 1, tzinfo=timezone.utc).timestamp()
    cyc = await sched.run_cycle_if_due(now=now_ts, slot_ts=now_ts - 60.0)
    assert cyc.triggered is False
    assert cyc.exit_code == EXIT_PIPELINE_LOCK_BUSY

    gate.set()
    assert sched._manual_task is not None
    await sched._manual_task
    assert len(calls) == 1
    assert "--force-refresh" in calls[0]
    assert "lineup,catalog,epg" in calls[0]

    # Failure subprocess error tail is redacted in last_run.json.
    gate.clear()
    next_rc = 2
    next_err = f"Failed GET http://panel.example:8080/u_ops/{secret_pw}/stream"
    started3, _ = await sched.trigger_manual_run()
    assert started3 is True
    gate.set()
    assert sched._manual_task is not None
    await sched._manual_task

    snap_err = inspect_admin_pipeline_status(cfg)
    assert snap_err.last_run["status"] == "error"
    assert snap_err.last_run["trigger"] == "manual"
    assert secret_pw not in str(snap_err.last_run["error"])

    # External pipeline.lock also blocks manual trigger.
    with PipelineLock(
      cfg.pipeline_lock_path(), metadata={"phases": ["export"]}
    ):
      snap_locked = inspect_admin_pipeline_status(cfg)
      assert snap_locked.pipeline_lock["locked"] is True
      assert snap_locked.schedule["sync_in_progress"] is True
      started4, msg4 = await sched.trigger_manual_run()
      assert started4 is False
      assert "lock" in msg4.lower()
  finally:
    await sched.stop()


def test_forward_child_stderr_and_sync_completion_summary_logging(
  tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
  """Verify child stderr forwarding, secret redaction, and sync summaries."""
  from bellhop.scheduler import (
    _forward_child_stderr_logs,
    _log_sync_completion_summary,
  )

  secret = "child_secret_pw"
  lines = [
    f"2026-12-17T01:00:{i:02d}Z INFO bellhop.x: old-{i}" for i in range(65)
  ]
  lines.extend(
    [
      "2026-12-17T01:01:05Z WARNING bellhop.pipeline: Warn http://host/u/child_secret_pw/1.ts",
      f"2026-12-17T01:01:06Z ERROR bellhop.pipeline: Boom http://host/u/{secret}/2.ts",
    ]
  )
  with caplog.at_level(logging.INFO, logger="bellhop.scheduler"):
    _forward_child_stderr_logs(
      "\n".join(lines), trigger="manual", secret=secret
    )

  # Cap at trailing 60 lines, preserve severities, & redact secrets.
  assert not any("old-0" in r.message for r in caplog.records)
  assert len(caplog.records) == 60
  warn_recs = [r for r in caplog.records if r.levelno == logging.WARNING]
  err_recs = [r for r in caplog.records if r.levelno == logging.ERROR]
  assert len(warn_recs) == 1
  assert len(err_recs) == 1
  assert secret not in warn_recs[0].message
  assert secret not in err_recs[0].message
  assert "[pipeline/manual] WARNING bellhop.pipeline:" in warn_recs[0].message
  assert "[pipeline/manual] ERROR bellhop.pipeline:" in err_recs[0].message

  creds_path = tmp_path / "credentials.yaml"
  creds_path.write_text(
    f"""\
accounts:
  ops:
    email: "ops@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    upstream_username: "u_ops"
    upstream_password: "{secret}"
    pipeline: true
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
  log_dir: "{tmp_path / "logs"}"
  mapping_path: "{tmp_path / "state" / "channel_mapping.json"}"
  report_path: "{tmp_path / "output" / "lineup_report.json"}"
  xtream_output_dir: "{tmp_path / "output" / "xtream"}"
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
    refresh_days: 7.0
""",
    encoding="utf-8",
  )
  cfg = load_config(cfg_path)

  # Clean run logs INFO summary.
  write_private_json(
    cfg.last_run_path(),
    {
      "schema_version": 1,
      "status": "ok",
      "trigger": "manual",
      "started_at": "2026-12-17T04:00:00Z",
      "finished_at": "2026-12-17T04:02:00Z",
      "duration_sec": 120.0,
      "executed_phases": ["lineup", "validate", "export"],
      "skipped_phases": [],
      "new_channels": 1,
      "changed_channels": 2,
      "unchanged_channels": 50,
      "removed_channels": 0,
      "probed_streams": 10,
      "probed_ok": 9,
      "probed_failed": 1,
      "validation_due": 10,
      "validation_skipped_reason": None,
      "error": None,
    },
  )
  caplog.clear()
  with caplog.at_level(logging.INFO, logger="bellhop.scheduler"):
    _log_sync_completion_summary(
      cfg, label="Manual pipeline sync", reasons=("validation",)
    )
  assert len(caplog.records) == 1
  assert caplog.records[0].levelno == logging.INFO
  assert "probed=10/10 (ok=9, failed=1)" in caplog.records[0].message

  # Deferred validation logs WARNING with reason.
  write_private_json(
    cfg.last_run_path(),
    {
      "schema_version": 1,
      "status": "ok",
      "trigger": "manual",
      "started_at": "2026-12-17T04:00:00Z",
      "finished_at": "2026-12-17T04:02:00Z",
      "duration_sec": 120.0,
      "executed_phases": ["lineup", "validate", "export"],
      "skipped_phases": [],
      "new_channels": 0,
      "changed_channels": 0,
      "unchanged_channels": 50,
      "removed_channels": 0,
      "probed_streams": 37,
      "probed_ok": 20,
      "probed_failed": 17,
      "validation_due": 181,
      "validation_skipped_reason": "Upstream tuner busy",
      "error": None,
    },
  )
  caplog.clear()
  with caplog.at_level(logging.INFO, logger="bellhop.scheduler"):
    _forward_child_stderr_logs(
      "",
      trigger="manual",
    )
    assert len(caplog.records) == 0
    _forward_child_stderr_logs(
      "INFO [bellhop.pipeline] Connection ERROR recovered\n"
      "ERROR [bellhop.pipeline] Actual fatal boom",
      trigger="manual",
    )
    assert [r.levelno for r in caplog.records] == [logging.INFO, logging.ERROR]
    assert "Connection ERROR recovered" in caplog.records[0].message
    assert "Actual fatal boom" in caplog.records[1].message

  caplog.clear()
  with caplog.at_level(logging.INFO, logger="bellhop.scheduler"):
    _log_sync_completion_summary(cfg, label="Manual pipeline sync")
  assert len(caplog.records) == 1
  assert caplog.records[0].levelno == logging.WARNING
  assert "Upstream tuner busy" in caplog.records[0].message


@pytest.mark.asyncio
async def test_scheduler_manual_run_errors_secrets_lock_busy_and_subproc_helpers(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  """Verify secret redaction, lock-busy exit, invalid config & tail cap."""
  creds_path = tmp_path / "credentials.yaml"
  creds_path.write_text(
    f"""\
accounts:
  admin:
    email: "admin@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    xtream_username: "xtuser01"
    xtream_password: "xtpass01"
    upstream_username: "up_user"
    upstream_password: "up_secret_val"
    pipeline: true
schedules_direct:
  username: "sd_user"
  password: "sd_secret_val"
  auto_add_lineup: false
""",
    encoding="utf-8",
  )
  cfg_path = _write_cfg(tmp_path, creds_path=creds_path)
  cfg = load_config(cfg_path)
  mgr = ConfigManager(cfg_path, initial_config=cfg)

  # 1. Manual run unhandled exception scrubs secrets and truncates [-300:].
  async def _raising_runner(*_a: object, **_k: object) -> tuple[int, str]:
    raise RuntimeError(
      "prefix_" + ("x" * 450) + " tail_up_secret_val_and_sd_secret_val_end"
    )

  sched_err = PipelineScheduler(mgr, command_runner=_raising_runner)
  ok_err, _msg_err = await sched_err.trigger_manual_run()
  assert ok_err is True
  task_err = sched_err._manual_task
  assert task_err is not None
  await task_err
  assert sched_err._manual_task is None
  last_err = read_json_mapping(cfg.last_run_path())
  assert last_err is not None
  assert last_err["status"] == "error"
  assert last_err["trigger"] == "manual"
  err_str = str(last_err.get("error") or "")
  assert len(err_str) <= 300
  assert "up_secret_val" not in err_str
  assert "sd_secret_val" not in err_str
  assert "tail_" in err_str
  assert "prefix_" not in err_str

  # 2. _record_subprocess_error_if_missing ignores rc {0, LOCK_BUSY}.
  cfg.last_run_path().unlink()
  PipelineScheduler._record_subprocess_error_if_missing(
    cfg,
    trigger="manual",
    started_ts=100.0,
    finished_ts=101.0,
    duration_sec=1.0,
    rc=0,
    err_tail="ignored",
  )
  PipelineScheduler._record_subprocess_error_if_missing(
    cfg,
    trigger="manual",
    started_ts=100.0,
    finished_ts=101.0,
    duration_sec=1.0,
    rc=EXIT_PIPELINE_LOCK_BUSY,
    err_tail="ignored",
  )
  assert not cfg.last_run_path().exists()

  # 3. Child EXIT_PIPELINE_LOCK_BUSY cleans _manual_task without error file.
  async def _busy_runner(*_a: object, **_k: object) -> tuple[int, str]:
    return (EXIT_PIPELINE_LOCK_BUSY, "locked")

  sched_busy = PipelineScheduler(mgr, command_runner=_busy_runner)
  ok_busy, _msg_busy = await sched_busy.trigger_manual_run()
  assert ok_busy is True
  task_busy = sched_busy._manual_task
  assert task_busy is not None
  busy_res = await task_busy
  assert busy_res.exit_code == EXIT_PIPELINE_LOCK_BUSY
  assert sched_busy._manual_task is None
  assert not cfg.last_run_path().exists()

  # 4. Invalid config error during trigger_manual_run returns (False, msg).
  def _bad_cfg(*, force_reload: bool = False) -> AppConfig:
    raise ValueError("broken config yaml")

  monkeypatch.setattr(mgr, "get", _bad_cfg)
  ok_bad, msg_bad = await sched_busy.trigger_manual_run()
  assert ok_bad is False
  assert "broken config yaml" in msg_bad
  assert sched_busy._manual_task is None


@pytest.mark.asyncio
async def test_scheduler_subprocess_tail_and_terminate_escalation(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  """Verify >400-char stderr tail cap & stop() SIGTERM->SIGKILL."""
  creds_path = tmp_path / "credentials.yaml"
  _write_creds(creds_path)
  cfg_path = _write_cfg(tmp_path, creds_path=creds_path)
  cfg = load_config(cfg_path)
  mgr = ConfigManager(cfg_path, initial_config=cfg)
  sched = PipelineScheduler(mgr)

  # 1. _run_default_subprocess truncates >400-char stderr from the tail.
  class _TailProc:
    returncode: int | None = 1

    async def communicate(self) -> tuple[bytes, bytes]:
      return (
        b"",
        ("PREFIX_TRUNCATED_" + "z" * 450 + "END_MARKER_TAIL").encode("utf-8"),
      )

  async def _spawn_tail(*_a: object, **_k: object) -> _TailProc:
    return _TailProc()

  monkeypatch.setattr(asyncio, "create_subprocess_exec", _spawn_tail)
  rc_tail, msg_tail = await sched._run_default_subprocess(
    [sys.executable, "-c", "pass"], Path(tmp_path), trigger="manual"
  )
  assert rc_tail == 1
  assert len(msg_tail) <= 400
  assert "END_MARKER_TAIL" in msg_tail
  assert "PREFIX_TRUNCATED_" not in msg_tail

  # 2. stop() cancels _manual_task -> triggers SIGTERM then SIGKILL on timeout.
  started = asyncio.Event()
  gate = asyncio.Event()
  events: list[str] = []

  class _HungProc:
    returncode: int | None = None

    async def communicate(self) -> tuple[bytes, bytes]:
      started.set()
      await gate.wait()
      return (b"", b"")

    def terminate(self) -> None:
      events.append("terminate")

    def kill(self) -> None:
      events.append("kill")
      self.returncode = -9

    async def wait(self) -> int:
      events.append("wait")
      if "kill" not in events:
        raise TimeoutError("wait timed out")
      return -9

  async def _spawn_hung(*_a: object, **_k: object) -> _HungProc:
    return _HungProc()

  monkeypatch.setattr(asyncio, "create_subprocess_exec", _spawn_hung)
  ok_start, _ = await sched.trigger_manual_run()
  assert ok_start is True
  await asyncio.wait_for(started.wait(), timeout=2.0)
  await sched.stop()
  assert events == ["terminate", "wait", "kill", "wait"]
  assert sched._manual_task is None


def test_probing_health_embedded_fallback_and_lineup_health_excludes_excluded(
  tmp_path: Path,
) -> None:
  """Verify embedded probe fallback, malformed skips, & excluded filter."""
  creds_path = tmp_path / "credentials.yaml"
  _write_creds(creds_path)
  cfg_path = _write_cfg(
    tmp_path, creds_path=creds_path, validation_enabled=True
  )
  cfg = load_config(cfg_path)
  now_ts = time.time()
  win = ScheduleWindow(
    prev_run_ts=now_ts - 86400.0,
    next_run_ts=now_ts + 86400.0,
    next_run_local=datetime.fromtimestamp(now_ts + 86400.0, tz=timezone.utc),
  )

  fp = compute_stream_fingerprint("", "", "")
  write_private_json(
    cfg.mapping_path_for(),
    {
      "channels": {
        "bad_slot": "not_a_mapping",
        "100": {"candidates": "not_a_list"},
        "101": {
          "candidates": [
            "not_a_mapping",
            {"stream_id": "not_an_int"},
            {
              "stream_id": 201,
              "probe": {
                "ok": True,
                "stream_fingerprint": fp,
                "checked_at": datetime.fromtimestamp(
                  now_ts - 180000.0, tz=timezone.utc
                ).isoformat(),
              },
            },
            {
              "stream_id": 202,
              "probe": {
                "ok": False,
                "stream_fingerprint": fp,
                "checked_at": datetime.fromtimestamp(
                  now_ts - 90000.0, tz=timezone.utc
                ).isoformat(),
              },
            },
          ]
        },
      }
    },
  )
  ph = inspect_probing_health(cfg, now=now_ts, schedule_window=win)
  assert ph.total_candidate_streams == 2
  assert ph.validated_ok == 1
  assert ph.validated_failed == 1
  assert ph.unprobed == 0
  assert ph.due_now == 2

  lineup_key = cfg.default_lineup
  write_private_json(
    cfg.xtream_dir_for(lineup_key) / "bellhop_xtream_playlist.json",
    {
      "lineup_info": {"lineup_id": "CAN-0000001-X", "provider": "Bellhop"},
      "live_categories": [{"category_id": "1", "category_name": "All"}],
      "live_streams": [
        {
          "num": 101,
          "name": "One",
          "stream_id": 201,
          "category_id": "1",
        }
      ],
      "missing_channels": [
        {"chno": 102, "name": "Missing", "status": "unmatched"},
        {"chno": 103, "name": "Blocked", "status": "excluded"},
        {"chno": 104, "name": "Dead", "status": "failed_validation"},
      ],
    },
  )
  rows = inspect_admin_pipeline_status(cfg).lineups
  assert len(rows) == 1
  assert rows[0]["active_channels"] == 1
  assert rows[0]["unmatched"] == 1
  assert rows[0]["failed_validation"] == 1


def test_multi_lineup_coverage_matrix_entities(tmp_path: Path) -> None:
  """Verify Slots, Stations, Feeds, and Streams math across all 3 read paths."""
  creds_path = tmp_path / "credentials.yaml"
  _write_creds(creds_path)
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
  server_url: "http://provider.example:8080"
pipeline:
  default_lineup: "alpha"
  lineups:
    alpha:
      label: "Alpha Lineup"
      lineup_id: "CAN-ALPHA-X"
    beta:
      label: "Beta Lineup"
      lineup_id: "CAN-BETA-X"
    gamma:
      label: "Gamma Fallback"
      lineup_id: "USA-GAMMA-X"
  validation:
    enabled: true
""",
    encoding="utf-8",
  )
  cfg = load_config(cfg_path)
  now_iso = datetime.now(timezone.utc).isoformat()
  fp = compute_stream_fingerprint("", "", "")

  # 20 raw catalog streams
  write_private_json(
    cfg.catalog_snapshot_path(),
    {
      "saved_timestamp": time.time(),
      "stream_count": 20,
      "streams": [{"stream_id": i, "name": f"Raw {i}"} for i in range(1, 21)],
    },
  )

  # Phase (1) lineup snapshots for feed metadata (`iptv_feed_id`, `is_4k`)
  write_private_json(
    cfg.lineup_snapshot_path("CAN-ALPHA-X"),
    {
      "lineup": {
        "lineup_id": "CAN-ALPHA-X",
        "channels": [
          {
            "channel_id": "100",
            "tvg_id": "CBFT.ca",
            "iptv_feed_id": "SD",
            "is_4k": False,
          },
          {
            "channel_id": "101",
            "tvg_id": "CBFT.ca",
            "iptv_feed_id": "HD",
            "is_4k": False,
          },
          {
            "channel_id": "200",
            "tvg_id": "TVA.ca",
            "iptv_feed_id": "East",
            "is_4k": False,
          },
          {
            "channel_id": "300",
            "tvg_id": "UNM.ca",
            "iptv_feed_id": None,
            "is_4k": False,
          },
        ],
      }
    },
  )
  write_private_json(
    cfg.lineup_snapshot_path("CAN-BETA-X"),
    {
      "lineup": {
        "lineup_id": "CAN-BETA-X",
        "channels": [
          {
            "channel_id": "101",
            "tvg_id": "CBFT.ca",
            "iptv_feed_id": "HD",
            "is_4k": False,
          },
          {
            "channel_id": "102",
            "tvg_id": "CBFT.ca",
            "iptv_feed_id": "HD",
            "is_4k": True,
          },
        ],
      }
    },
  )

  # Global station mapping & standalone probes
  write_private_json(
    cfg.mapping_path_for(),
    {
      "last_summary": {"raw_catalog_streams": 20},
      "channels": {
        "100": {
          "gracenote_station_id": "100",
          "tvg_id": "CBFT.ca",
          "preferred_stream_id": 1,
          "candidates": [{"stream_id": 1}, {"stream_id": 2}],
        },
        "101": {
          "gracenote_station_id": "101",
          "tvg_id": "CBFT.ca",
          "preferred_stream_id": 3,
          "candidates": [{"stream_id": 2}, {"stream_id": 3}, {"stream_id": 6}],
        },
        "102": {
          "gracenote_station_id": "102",
          "tvg_id": "CBFT.ca",
          "preferred_stream_id": 4,
          "candidates": [{"stream_id": 4}],
        },
        "200": {
          "gracenote_station_id": "200",
          "tvg_id": "TVA.ca",
          "preferred_stream_id": None,
          "candidates": [{"stream_id": 5}],
        },
        "300": {
          "gracenote_station_id": "300",
          "tvg_id": "UNM.ca",
          "preferred_stream_id": None,
          "candidates": [],
        },
        "400": {
          "gracenote_station_id": "400",
          "tvg_id": "GAMMA.us",
          "preferred_stream_id": 7,
          "candidates": [{"stream_id": 7}],
        },
      },
    },
  )
  write_private_json(
    cfg.stream_probes_path(),
    {
      "probes": {
        str(sid): {
          "ok": ok,
          "stream_fingerprint": fp,
          "checked_at": now_iso,
        }
        for sid, ok in (
          (1, True),
          (2, True),
          (3, True),
          (4, True),
          (5, False),
          (7, True),
        )
      }
    },
  )

  # Alpha: detailed report + bundle (repeated slot 100 + HD simulcast 101)
  write_private_json(
    cfg.resolve_path(cfg.report_path_for("alpha")),
    {
      "lineup_id": "CAN-ALPHA-X",
      "generated_at": "2026-12-17T04:01:00Z",
      "summary": {
        "total_lineup_channels": 5,
        "active_channels_emitted": 3,
        "failed_validation": 1,
        "unmatched": 1,
        "coverage_percent": 60.0,
      },
      "channels": [
        {
          "chno": 2,
          "gracenote_station_id": "100",
          "status": "active",
          "tvg_id": "CBFT.ca",
        },
        {
          "chno": 202,
          "gracenote_station_id": "100",
          "status": "active",
          "tvg_id": "CBFT.ca",
        },
        {
          "chno": 1002,
          "gracenote_station_id": "101",
          "status": "active",
          "tvg_id": "CBFT.ca",
        },
        {
          "chno": 10,
          "gracenote_station_id": "200",
          "status": "failed_validation",
          "tvg_id": "TVA.ca",
        },
        {
          "chno": 99,
          "gracenote_station_id": "300",
          "status": "unmatched",
          "tvg_id": "UNM.ca",
        },
      ],
    },
  )
  write_private_json(
    cfg.resolve_path(cfg.xtream_dir_for("alpha"))
    / "bellhop_xtream_playlist.json",
    {
      "lineup_info": {"lineup_id": "CAN-ALPHA-X", "provider": "Alpha"},
      "live_categories": [{"category_id": "1", "category_name": "All"}],
      "live_streams": [
        {
          "num": 2,
          "channel_id": "100",
          "name": "CBFT SD",
          "stream_id": 2,
          "epg_channel_id": "sd.100",
          "category_id": "1",
          "guide": {
            "channel_id": "100",
            "gracenote_station_id": "100",
            "official_tvg_id": "CBFT.ca",
            "quality_tier": "sd",
            "is_duplicate": False,
          },
        },
        {
          "num": 1002,
          "channel_id": "101",
          "name": "CBFT HD",
          "stream_id": 1002,
          "epg_channel_id": "sd.101",
          "category_id": "1",
          "guide": {
            "channel_id": "101",
            "gracenote_station_id": "101",
            "official_tvg_id": "CBFT.ca",
            "quality_tier": "hd",
            "is_duplicate": True,
          },
        },
      ],
    },
  )

  # Beta: summary-only report + bundle (tests summary-only fallback path)
  write_private_json(
    cfg.resolve_path(cfg.report_path_for("beta")),
    {
      "lineup_id": "CAN-BETA-X",
      "generated_at": "2026-12-17T04:02:00Z",
      "summary": {
        "total_lineup_channels": 2,
        "active_channels_emitted": 2,
        "failed_validation": 0,
        "unmatched": 0,
        "coverage_percent": 100.0,
      },
    },
  )
  write_private_json(
    cfg.resolve_path(cfg.xtream_dir_for("beta"))
    / "bellhop_xtream_playlist.json",
    {
      "lineup_info": {"lineup_id": "CAN-BETA-X", "provider": "Beta"},
      "live_categories": [{"category_id": "1", "category_name": "All"}],
      "live_streams": [
        {
          "num": 101,
          "channel_id": "101",
          "name": "CBFT HD",
          "stream_id": 101,
          "epg_channel_id": "sd.101",
          "category_id": "1",
          "guide": {
            "channel_id": "101",
            "gracenote_station_id": "101",
            "official_tvg_id": "CBFT.ca",
            "quality_tier": "hd",
            "is_duplicate": False,
          },
        },
        {
          "num": 102,
          "channel_id": "102",
          "name": "CBFT 4K",
          "stream_id": 102,
          "epg_channel_id": "sd.102",
          "category_id": "1",
          "guide": {
            "channel_id": "102",
            "gracenote_station_id": "102",
            "official_tvg_id": "CBFT.ca",
            "quality_tier": "4k",
            "is_duplicate": False,
          },
        },
      ],
    },
  )

  # Gamma: no report, ExportBundleReader fallback only
  write_private_json(
    cfg.resolve_path(cfg.xtream_dir_for("gamma"))
    / "bellhop_xtream_playlist.json",
    {
      "lineup_info": {"lineup_id": "USA-GAMMA-X", "provider": "Gamma"},
      "live_categories": [{"category_id": "1", "category_name": "All"}],
      "live_streams": [
        {
          "num": 500,
          "channel_id": "400",
          "name": "Gamma HD",
          "stream_id": 500,
          "epg_channel_id": "sd.400",
          "category_id": "1",
          "guide": {
            "channel_id": "400",
            "gracenote_station_id": "400",
            "official_tvg_id": "GAMMA.us",
            "quality_tier": "hd",
            "is_duplicate": False,
          },
        }
      ],
      "missing_channels": [
        {"chno": 501, "name": "Gamma Dead", "status": "failed_validation"},
        {"chno": 502, "name": "Gamma Unm", "status": "unmatched"},
      ],
    },
  )

  snap = inspect_admin_pipeline_status(cfg)
  by_key = {row["key"]: row for row in snap.lineups}

  # Alpha (detailed report): 5 slots, 4 stations, 1 active / 1 failed feed,
  # 5 streams ({1, 2, 3, 5, 6}: 3 ok, 1 fail, 1 unprobed).
  alpha = by_key["alpha"]
  assert alpha["total_channels"] == 5
  assert alpha["active_channels"] == 3
  assert alpha["total_stations"] == 4
  assert alpha["active_stations"] == 2
  assert alpha["failed_stations"] == 1
  assert alpha["unmatched_stations"] == 1
  assert alpha["active_feeds"] == 1
  assert alpha["failed_feeds"] == 1
  assert alpha["matched_streams"] == 5
  assert alpha["healthy_streams"] == 3
  assert alpha["failed_streams"] == 1
  assert alpha["unprobed_streams"] == 1

  # Beta (summary-only report fallback)
  beta = by_key["beta"]
  assert beta["total_channels"] == 2
  assert beta["active_channels"] == 2
  assert beta["active_feeds"] == 2

  # Gamma (bundle fallback)
  gamma = by_key["gamma"]
  assert gamma["total_channels"] == 3
  assert gamma["active_channels"] == 1
  assert gamma["active_stations"] == 1
  assert gamma["failed_stations"] == 1
  assert gamma["unmatched_stations"] == 1
  assert gamma["active_feeds"] == 1
  assert gamma["failed_feeds"] == 1
  assert gamma["matched_streams"] == 1
  assert gamma["healthy_streams"] == 1

  # Global coverage union:
  # Slots: 5 + 2 + 3 = 10 total, 3 + 2 + 1 = 6 active
  # Stations: 6 total, 4 active (100,101,102,400), 1 failed (200), 1 unmatched
  # Feeds: CBFT SD+HD -> 1, CBFT 4K -> 1, GAMMA -> 1 (3 active); TVA -> 1 fail
  # Streams: {1..7} -> 7 matched (5 ok, 1 fail, 1 unprobed); raw = 20
  cov = snap.coverage
  assert cov["total_slots"] == 10
  assert cov["active_slots"] == 6
  assert cov["total_stations"] == 6
  assert cov["active_stations"] == 4
  assert cov["failed_stations"] == 1
  assert cov["unmatched_stations"] == 1
  assert cov["active_feeds"] == 3
  assert cov["failed_feeds"] == 1
  assert cov["raw_catalog_streams"] == 20
  assert cov["matched_streams"] == 7
  assert cov["healthy_streams"] == 5
  assert cov["failed_streams"] == 1
  assert cov["unprobed_streams"] == 1

  # Verify East vs West feeds stay distinct while SD/HD simulcasts collapse.
  from bellhop.common.dial import dedup_feed_key

  assert dedup_feed_key(tvg_id="CBFT.ca", iptv_feed_id="SD") == dedup_feed_key(
    tvg_id="CBFT.ca", iptv_feed_id="HD"
  )
  assert dedup_feed_key(tvg_id="TVA.ca", iptv_feed_id="East") != dedup_feed_key(
    tvg_id="TVA.ca", iptv_feed_id="West"
  )
  assert dedup_feed_key(
    tvg_id="CBFT.ca", iptv_feed_id="HD", is_4k=True
  ) != dedup_feed_key(tvg_id="CBFT.ca", iptv_feed_id="HD", is_4k=False)


@pytest.mark.asyncio
async def test_scheduler_targeted_failover_and_rescan_subprocesses(
  tmp_path: Path,
) -> None:
  """Cover trigger_playback_failover & trigger_channel_rescan guards."""
  import json

  creds_path = tmp_path / "credentials.yaml"
  secret_pw = "targeted_secret_pw"
  creds_path.write_text(
    f"""\
accounts:
  ops:
    email: "ops@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    upstream_username: "u_ops"
    upstream_password: "{secret_pw}"
    pipeline: true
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
  log_dir: "{tmp_path / "logs"}"
  mapping_path: "{tmp_path / "state" / "channel_mapping.json"}"
  report_path: "{tmp_path / "output" / "lineup_report.json"}"
  xtream_output_dir: "{tmp_path / "output" / "xtream"}"
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
    refresh_days: 7.0
""",
    encoding="utf-8",
  )
  mgr = ConfigManager(cfg_path)
  cfg = mgr.get()
  captured: list[list[str]] = []
  tmp_paths: list[Path] = []
  next_payload: dict[str, object] = {}
  next_rc = 0
  next_err = ""

  async def _fake_runner(cmd: Sequence[str], _cwd: Path) -> tuple[int, str]:
    argv = list(cmd)
    captured.append(argv)
    if "--result-json" in argv:
      rp = Path(argv[argv.index("--result-json") + 1])
      tmp_paths.append(rp)
      if next_rc == 0 and next_payload:
        rp.write_text(json.dumps(next_payload), encoding="utf-8")
    return next_rc, next_err

  sched = PipelineScheduler(mgr, command_runner=_fake_runner)

  # Invalid channel identifiers & empty failed SIDs fail fast without running.
  assert await sched.trigger_playback_failover("-bad", (101,)) == (False, False)
  assert await sched.trigger_playback_failover(".", (101,)) == (False, False)
  assert await sched.trigger_playback_failover("..", (101,)) == (False, False)
  assert await sched.trigger_playback_failover("sd:100", ()) == (False, False)
  assert await sched.trigger_playback_failover("100", ()) == (False, False)
  bad_res = await sched.trigger_channel_rescan("../etc/passwd")
  assert bad_res["status"] == "error" and bad_res["ok"] is False
  assert captured == []

  # Failover subprocess passes flags, parses result JSON, & cleans temp file.
  next_payload = {
    "ok": True,
    "channel_id": "500001",
    "previous_stream_id": 100,
    "selected_stream_id": None,
    "channel_offline": True,
    "changed": True,
  }
  ok, offline = await sched.trigger_playback_failover(
    "500001", (100, 100, 0), active_sid=101
  )
  assert (ok, offline) == (True, True)
  assert "--failover-channel" in captured[-1]
  assert "500001" in captured[-1]
  assert "--failed-sids" in captured[-1]
  assert captured[-1][captured[-1].index("--failed-sids") + 1] == "100"
  assert captured[-1][captured[-1].index("--active-sid") + 1] == "101"
  assert tmp_paths[-1].parent == cfg.resolve_path(cfg.cache_dir)
  assert not tmp_paths[-1].exists()

  # Rescan subprocess returns structured response & cleans temp file.
  next_payload = {
    "ok": True,
    "channel_id": "500001",
    "started": True,
    "status": "active",
    "probed_streams": 2,
    "probed_ok": 1,
    "probed_failed": 1,
    "previous_stream_id": None,
    "selected_stream_id": 202,
    "changed": True,
    "message": "Rescanned EXCH",
  }
  res = await sched.trigger_channel_rescan("500001")
  assert res["ok"] is True
  assert res["status"] == "active"
  assert res["probed_streams"] == 2
  assert res["selected_stream_id"] == 202
  assert "--reprobe-channel" in captured[-1]
  assert tmp_paths[-1].parent == cfg.resolve_path(cfg.cache_dir)
  assert not tmp_paths[-1].exists()

  # Subprocess error scrubs secrets.
  next_rc = 1
  next_err = f"boom http://panel/{secret_pw}/stream"
  err_res = await sched.trigger_channel_rescan("500001")
  assert err_res["status"] == "error"
  assert secret_pw not in err_res["message"]

  # Busy lock rejects both failover and rescan without invoking subprocess.
  before_count = len(captured)
  with PipelineLock(cfg.pipeline_lock_path(), metadata={"phases": ["export"]}):
    assert await sched.trigger_playback_failover("500001", (100,)) == (
      False,
      False,
    )
    busy_res = await sched.trigger_channel_rescan("500001")
    assert busy_res["status"] == "busy"
    assert busy_res["ok"] is False
  assert len(captured) == before_count

  # EXIT_PIPELINE_LOCK_BUSY & non-zero failover exit code.
  next_rc = EXIT_PIPELINE_LOCK_BUSY
  next_err = "busy"
  assert await sched.trigger_playback_failover("500001", (100,)) == (
    False,
    False,
  )
  lock_res = await sched.trigger_channel_rescan("500001")
  assert lock_res["status"] == "busy"
  assert lock_res["ok"] is False

  next_rc = 1
  next_err = f"failover boom http://panel/{secret_pw}/live"
  assert await sched.trigger_playback_failover("500001", (100,)) == (
    False,
    False,
  )

  # Missing or corrupt result JSON handled gracefully.
  next_rc = 0
  next_err = ""
  next_payload = {}
  assert await sched.trigger_playback_failover("500001", (100,)) == (
    False,
    False,
  )
  miss_res = await sched.trigger_channel_rescan("500001")
  assert miss_res["status"] == "error"

  async def _corrupt_runner(cmd: Sequence[str], _cwd: Path) -> tuple[int, str]:
    argv = list(cmd)
    if "--result-json" in argv:
      Path(argv[argv.index("--result-json") + 1]).write_text(
        "{not-json", encoding="utf-8"
      )
    return 0, ""

  corrupt_sched = PipelineScheduler(mgr, command_runner=_corrupt_runner)
  assert await corrupt_sched.trigger_playback_failover("500001", (100,)) == (
    False,
    False,
  )
  assert (await corrupt_sched.trigger_channel_rescan("500001"))[
    "status"
  ] == "error"

  # Malformed previous_stream_id / selected_stream_id normalized via opt_int.
  next_payload = {
    "ok": True,
    "channel_id": "500001",
    "started": True,
    "status": "active",
    "probed_streams": 1,
    "probed_ok": 1,
    "probed_failed": 0,
    "previous_stream_id": "bad-id",
    "selected_stream_id": "42",
    "changed": True,
    "message": "Normalized",
  }
  norm_res = await sched.trigger_channel_rescan("500001")
  assert norm_res["previous_stream_id"] is None
  assert norm_res["selected_stream_id"] == 42

  # Runner exception scrubs secrets.
  async def _raising_runner(cmd: Sequence[str], _cwd: Path) -> tuple[int, str]:
    _ = cmd
    raise RuntimeError(f"boom http://panel/{secret_pw}/stream")

  raising_sched = PipelineScheduler(mgr, command_runner=_raising_runner)
  exc_res = await raising_sched.trigger_channel_rescan("500001")
  assert exc_res["status"] == "error"
  assert secret_pw not in exc_res["message"]

  # stop() rejects subsequent targeted triggers without invoking subprocess.
  await sched.stop()
  stopped_before = len(captured)
  assert await sched.trigger_playback_failover("500001", (100,)) == (
    False,
    False,
  )
  stopped_res = await sched.trigger_channel_rescan("500001")
  assert stopped_res["status"] == "busy"
  assert len(captured) == stopped_before


@pytest.mark.asyncio
async def test_scheduler_trigger_failed_rescan(tmp_path: Path) -> None:
  """Cover trigger_failed_rescan empty, busy, stop, and before_start hooks."""
  import json

  creds_path = tmp_path / "credentials.yaml"
  creds_path.write_text(
    f"""\
accounts:
  ops:
    email: "ops@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    upstream_username: "u_ops"
    upstream_password: "pw"
    pipeline: true
""",
    encoding="utf-8",
  )
  cfg_path = tmp_path / "config.yaml"
  mpath = tmp_path / "state" / "channel_mapping.json"
  cfg_path.write_text(
    f"""\
credentials_file: "{creds_path}"
paths:
  cache_dir: "{tmp_path / "cache"}"
  state_dir: "{tmp_path / "state"}"
  log_dir: "{tmp_path / "logs"}"
  mapping_path: "{mpath}"
  report_path: "{tmp_path / "output" / "lineup_report.json"}"
  xtream_output_dir: "{tmp_path / "output" / "xtream"}"
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
    refresh_days: 7.0
""",
    encoding="utf-8",
  )
  mgr = ConfigManager(cfg_path)
  cfg = mgr.get()
  mpath.parent.mkdir(parents=True, exist_ok=True)
  captured: list[list[str]] = []
  before_calls: list[str] = []

  async def _fake_runner(cmd: Sequence[str], _cwd: Path) -> tuple[int, str]:
    captured.append(list(cmd))
    return 0, ""

  async def _before_start() -> None:
    before_calls.append("released")

  sched = PipelineScheduler(mgr, command_runner=_fake_runner)

  # 1. No mapping / 0 failed channels -> returns False without before_start.
  ok_empty, msg_empty = await sched.trigger_failed_rescan(_before_start)
  assert ok_empty is False
  assert "no currently failed" in msg_empty.lower()
  assert before_calls == []
  assert captured == []

  # 2. Seed 2 failed channels sharing stream 501 (+ unique 502) and 1 active.
  mpath.write_text(
    json.dumps(
      {
        "schema_version": 2,
        "lineup_id": "CAN-0000001-X",
        "channels": {
          "700001": {
            "preferred_stream_id": 500,
            "candidates": [{"stream_id": 500}],
          },
          "700002": {
            "preferred_stream_id": None,
            "candidates": [{"stream_id": 501}, {"stream_id": 502}],
          },
          "700003": {
            "preferred_stream_id": None,
            "candidates": [{"stream_id": 501}],
          },
          "700004": {"preferred_stream_id": None, "candidates": []},
        },
      }
    ),
    encoding="utf-8",
  )
  ok_go, msg_go = await sched.trigger_failed_rescan(_before_start)
  assert ok_go is True
  assert "2 failed channels" in msg_go
  assert "2 streams" in msg_go
  assert before_calls == ["released"]
  assert sched._manual_task is not None
  await sched._manual_task
  assert "--reprobe-failed" in captured[-1]

  # 3. Busy lock rejects without calling before_start.
  before_calls.clear()
  with PipelineLock(cfg.pipeline_lock_path(), metadata={"phases": ["export"]}):
    ok_busy, _msg_busy = await sched.trigger_failed_rescan(_before_start)
    assert ok_busy is False
  assert before_calls == []

  # 4. stop() rejects subsequent trigger_failed_rescan calls.
  await sched.stop()
  ok_stop, _msg_stop = await sched.trigger_failed_rescan(_before_start)
  assert ok_stop is False
  assert before_calls == []


@pytest.mark.asyncio
async def test_trigger_channel_rescan_before_start_and_cancel_cleanup(
  tmp_path: Path,
) -> None:
  """`before_start` skips on busy/lock; cancelling cleans temp result JSON."""
  creds_path = tmp_path / "credentials.yaml"
  _write_creds(creds_path)
  cfg_path = _write_cfg(tmp_path, creds_path=creds_path)
  cfg = load_config(cfg_path)
  started = asyncio.Event()
  gate = asyncio.Event()
  seen_tmp: list[Path] = []
  before_calls: list[str] = []

  async def _before_start() -> None:
    before_calls.append("released")

  async def _blocking_runner(cmd: Sequence[str], _cwd: Path) -> tuple[int, str]:
    idx = cmd.index("--result-json")
    tmp_p = Path(cmd[idx + 1])
    seen_tmp.append(tmp_p)
    started.set()
    await gate.wait()
    write_private_json(
      tmp_p,
      {
        "ok": True,
        "channel_id": "500001",
        "started": True,
        "status": "active",
      },
    )
    return 0, ""

  sched = PipelineScheduler(
    ConfigManager(cfg_path), command_runner=_blocking_runner
  )
  with PipelineLock(cfg.pipeline_lock_path(), metadata={"phases": ["export"]}):
    locked_res = await sched.trigger_channel_rescan(
      "500001", before_start=_before_start
    )
    assert locked_res["status"] == "busy"
  assert before_calls == []

  task = asyncio.create_task(
    sched.trigger_channel_rescan("500001", before_start=_before_start)
  )
  await asyncio.wait_for(started.wait(), timeout=2.0)
  assert before_calls == ["released"]
  busy_res = await sched.trigger_channel_rescan(
    "500001", before_start=_before_start
  )
  assert busy_res["status"] == "busy"
  assert before_calls == ["released"]
  task.cancel()
  with pytest.raises(asyncio.CancelledError):
    await task
  assert len(seen_tmp) == 1
  assert not seen_tmp[0].exists()


def test_scheduler_package_split_is_acyclic() -> None:
  """Verify acyclic imports and re-exports across `bellhop.scheduler`."""
  import ast

  import bellhop.scheduler as scheduler_pkg

  pkg_dir = (
    Path(__file__).resolve().parents[1] / "src" / "bellhop" / "scheduler"
  )

  def _imported_scheduler_targets(module_stem: str) -> set[str]:
    path = pkg_dir / f"{module_stem}.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    targets: set[str] = set()
    for node in ast.walk(tree):
      if isinstance(node, ast.ImportFrom) and node.module:
        if node.module == "bellhop.scheduler":
          targets.add("<root>")
        elif node.module.startswith("bellhop.scheduler."):
          targets.add(node.module.split(".")[2])
      elif isinstance(node, ast.Import):
        for alias in node.names:
          if alias.name == "bellhop.scheduler":
            targets.add("<root>")
          elif alias.name.startswith("bellhop.scheduler."):
            targets.add(alias.name.split(".")[2])
    return targets

  assert _imported_scheduler_targets("freshness") == set()
  assert _imported_scheduler_targets("status") <= {"freshness"}
  assert "<root>" not in _imported_scheduler_targets("service")

  for sym in (
    "EXIT_PIPELINE_LOCK_BUSY",
    "AdminPipelineSnapshot",
    "PipelineScheduler",
    "ProbingHealthSummary",
    "ScheduleCycleResult",
    "SubprocessRunner",
    "SyncStatusSource",
    "build_pipeline_subprocess_cmd",
    "check_startup_data_freshness",
    "find_due_pipeline_reasons",
    "inspect_admin_pipeline_status",
    "inspect_probing_health",
    "_forward_child_stderr_logs",
    "_log_sync_completion_summary",
  ):
    assert hasattr(scheduler_pkg, sym), f"Missing re-export {sym}"

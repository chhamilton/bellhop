"""IPC, lock, staged switchover, validation default, and freshness tests."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sqlite3
import stat
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from bellhop.cli import main as cli_main
from bellhop.common.file_utils import stage_private_json, write_private_json
from bellhop.common.ipc import (
  MAX_IPC_LINE_BYTES,
  SERVE_SOCKET_FILENAME,
  PipelineLock,
  PipelineLockBusyError,
  ServeIpcServer,
  _format_lock_holder,
  _parse_lock_status_payload,
  _unix_socket_path,
  inspect_pipeline_lock,
  notify_serve_reload,
  send_ipc_request,
)
from bellhop.config import ConfigManager, ValidationConfig, load_config
from bellhop.epg.sync import (
  BundleGuideSnapshot,
  StaticGuideStore,
  build_epg_refresher_from_config,
)
from bellhop.pipeline.iptv_org import IptvOrgStore
from bellhop.pipeline.runner import (
  PipelineConfigError,
  PipelineRunner,
  PipelineRunOptions,
  resolve_active_phases,
)
from bellhop.pipeline.xtream_exporter import stage_xtream_playlist_and_guide
from bellhop.serve import UnifiedServeServer, check_startup_data_freshness
from tests.conftest import (
  TEST_PASSWORD_HASH,
  TEST_WEB_PASSWORD,
  make_mini_iptv_org_dir,
  make_mock_sd_lineup_payload,
  write_mock_sd_snapshot,
)
from tests.fake_xtream_server import (
  FakeProgram,
  FakeStreamDef,
  FakeXtreamServer,
)
from tests.http_mock import TestHttpClient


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


def _write_basic_config(
  tmp_path: Path,
  *,
  creds_path: Path,
  seed_catalog: Path | None = None,
  server_url: str = "",
  multi_lineup: bool = False,
  validation_enabled: bool | None = None,
  logos_enabled: bool = False,
  epg_verify: bool = False,
) -> Path:
  val_block = (
    f"\n  validation:\n    enabled: {str(validation_enabled).lower()}"
    if validation_enabled is not None
    else ""
  )
  seed_line = f'\n  seed_json: "{seed_catalog}"' if seed_catalog else ""
  if multi_lineup:
    lineup_block = """\
  default_lineup: "ca_mtl"
  lineups:
    ca_mtl:
      label: "Montreal"
      lineup_id: "CAN-0000001-X"
    us_ny:
      label: "New York"
      lineup_id: "USA-NY10001-X" """.rstrip()
  else:
    lineup_block = """\
  lineup:
    lineup_id: "CAN-0000001-X" """.rstrip()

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
  xtream_output_dir: "{tmp_path / "output" / "xtream"}"{seed_line}
upstream_xtream:
  server_url: "{server_url}"
  stream_format: "ts"
  request_timeout_sec: 5.0
web_server:
  host: "127.0.0.1"
  port: 0
pipeline:
{lineup_block}{val_block}
  logos:
    enabled: {str(logos_enabled).lower()}
    timeout_sec: 2.0
  epg:
    verify: {str(epg_verify).lower()}
""",
    encoding="utf-8",
  )
  return cfg_path


def test_pipeline_lock_contention_inode_safety_and_cli_modes(
  tmp_path: Path,
) -> None:
  """Verify `flock` lock contention, inode safety, symlink guard, & CLI."""
  lock_path = tmp_path / "state" / "pipeline.lock"

  with PipelineLock(lock_path, metadata={"phases": ["export"]}) as lock1:
    assert lock_path.is_file()
    assert stat.S_IMODE(lock_path.stat().st_mode) == 0o600
    inode_first = lock_path.stat().st_ino
    holder_doc = json.loads(lock_path.read_text(encoding="utf-8"))
    assert holder_doc["pid"] == os.getpid()
    assert holder_doc["phases"] == ["export"]

    with pytest.raises(PipelineLockBusyError) as exc_info:
      PipelineLock(lock_path).acquire()
    assert str(os.getpid()) in str(exc_info.value)
    assert lock1.lock_path.exists()

  # Release preserves lock inode across processes.
  assert lock_path.exists()
  assert lock_path.stat().st_ino == inode_first

  with PipelineLock(lock_path):
    assert lock_path.stat().st_ino == inode_first

  sym_lock = tmp_path / "state" / "symlink.lock"
  sym_lock.symlink_to(tmp_path / "outside.lock")
  with pytest.raises(OSError, match="symlink"):
    PipelineLock(sym_lock).acquire()

  creds_path = tmp_path / "credentials.yaml"
  _write_creds(creds_path)
  seed_catalog = tmp_path / "seed.json"
  seed_catalog.write_text(
    json.dumps(
      [{"stream_id": 101, "name": "CA: ICI RADIO-CANADA MONTREAL HD"}]
    ),
    encoding="utf-8",
  )
  write_mock_sd_snapshot(
    tmp_path / "state",
    make_mock_sd_lineup_payload(
      lineup_id="CAN-0000001-X",
      stations=[
        {
          "stationID": "10101",
          "name": "ICI Radio-Canada Télé",
          "callsign": "CBFTDT",
        }
      ],
      channel_map=[{"stationID": "10101", "channel": "1101"}],
    ),
  )
  cfg_path = _write_basic_config(
    tmp_path, creds_path=creds_path, seed_catalog=seed_catalog
  )

  holder_code = (
    "import sys, time\n"
    "from pathlib import Path\n"
    "from bellhop.common.ipc import PipelineLock\n"
    "with PipelineLock(Path(sys.argv[1]), metadata={'role': 'holder'}):\n"
    "  print('LOCKED', flush=True)\n"
    "  time.sleep(20)\n"
  )
  with subprocess.Popen(
    [
      sys.executable,
      "-c",
      holder_code,
      str(tmp_path / "state" / "pipeline.lock"),
    ],
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    text=True,
  ) as holder:
    try:
      assert holder.stdout is not None
      assert holder.stdout.readline().strip() == "LOCKED"
      assert cli_main(["run", "-c", str(cfg_path), "--quiet"]) == 3
      assert cli_main(["run", "-c", str(cfg_path), "--dry-run", "--quiet"]) == 0
    finally:
      holder.terminate()
      holder.wait(timeout=5)


@pytest.mark.asyncio
async def test_serve_ipc_server_deep_paths_stale_recovery_and_resilience(
  tmp_path: Path,
) -> None:
  """Verify Unix IPC over >107-byte paths, stale cleanup, ping, & errors."""
  deep_dir = (
    tmp_path
    / ("segment_one_" + "a" * 30)
    / ("segment_two_" + "b" * 30)
    / ("segment_three_" + "c" * 30)
  )
  sock_path = deep_dir / SERVE_SOCKET_FILENAME
  assert len(os.fsencode(sock_path)) > 110

  assert await send_ipc_request(sock_path, {"op": "ping"}) is None
  assert await notify_serve_reload(sock_path) is None

  # Stale leftover socket file is recovered cleanly.
  deep_dir.mkdir(parents=True, exist_ok=True)
  sock_path.write_text("stale", encoding="utf-8")

  received: list[dict[str, Any]] = []

  async def _handler(req: dict[str, Any]) -> dict[str, Any]:
    received.append(req)
    if req.get("op") != "reload":
      return {"ok": False, "error": f"Unsupported op: {req.get('op')!r}"}
    return {
      "ok": True,
      "op": "reload",
      "reloaded_lineups": ["default"],
      "epg_programs": 12,
      "epg_active_programs": 6,
      "lineup_updated_at": 1700000123.45,
    }

  srv = ServeIpcServer(sock_path, _handler)
  assert await srv.start() is True
  try:
    assert stat.S_IMODE(sock_path.stat().st_mode) == 0o600

    # A second listener must not steal an active live socket.
    srv_dup = ServeIpcServer(sock_path, _handler)
    assert await srv_dup.start() is False

    ping_resp = await send_ipc_request(sock_path, {"op": "ping"})
    assert ping_resp is not None and ping_resp["ok"] is True

    ack = await notify_serve_reload(
      sock_path, source="test", phases=["export"], lineups=["default"]
    )
    assert ack is not None
    assert ack.reloaded_lineups == ("default",)
    assert ack.epg_programs == 12
    assert received and received[0]["op"] == "reload"

    bad_op = await send_ipc_request(sock_path, {"op": "unknown_cmd"})
    assert bad_op is not None and bad_op["ok"] is False

    # Malformed non-JSON payload is rejected cleanly without killing server.
    with _unix_socket_path(sock_path) as eff_path:
      reader, writer = await asyncio.open_unix_connection(eff_path)
    try:
      writer.write(b"{not-json\n")
      await writer.drain()
      bad_resp = json.loads((await reader.readline()).decode("utf-8"))
      assert bad_resp["ok"] is False
    finally:
      writer.close()
      await writer.wait_closed()
  finally:
    await srv.stop()

  assert not sock_path.exists()

  sym_sock = tmp_path / "sym.sock"
  sym_sock.symlink_to(tmp_path / "missing.sock")
  with pytest.raises(OSError, match="symlink"):
    await ServeIpcServer(sym_sock, _handler).start()


def test_validation_default_true_and_cli_validate_override(
  tmp_path: Path,
) -> None:
  """Verify `validation.enabled` defaults true & `--validate` overrides."""
  assert ValidationConfig().enabled is True

  creds_path = tmp_path / "credentials.yaml"
  _write_creds(creds_path)
  cfg_path = _write_basic_config(tmp_path, creds_path=creds_path)
  cfg = load_config(cfg_path)
  assert cfg.validation.enabled is True

  active_def, skipped_def = resolve_active_phases(cfg)
  assert active_def == ["lineup", "catalog", "match", "validate", "export"]
  assert skipped_def == []

  cfg_disabled = load_config(
    _write_basic_config(
      tmp_path, creds_path=creds_path, validation_enabled=False
    )
  )
  assert cfg_disabled.validation.enabled is False
  active_dis, skipped_dis = resolve_active_phases(cfg_disabled)
  assert active_dis == ["lineup", "catalog", "match", "export"]
  assert skipped_dis == ["validate"]

  active_val, skipped_val = resolve_active_phases(
    cfg_disabled, force_validate=True
  )
  assert active_val == ["lineup", "catalog", "match", "validate", "export"]
  assert skipped_val == []

  active_partial, _ = resolve_active_phases(
    cfg_disabled, include_phases=["match"], force_validate=True
  )
  assert active_partial == ["match", "validate"]

  with pytest.raises(PipelineConfigError, match="Cannot combine"):
    resolve_active_phases(
      cfg_disabled, skip_phases=["validate"], force_validate=True
    )

  assert (
    cli_main(
      [
        "run",
        "-c",
        str(cfg_path),
        "--validate",
        "--skip",
        "validate",
        "--quiet",
      ]
    )
    == 2
  )

  cfg_enabled = load_config(
    _write_basic_config(
      tmp_path, creds_path=creds_path, validation_enabled=True
    )
  )
  assert cfg_enabled.validation.enabled is True
  assert resolve_active_phases(cfg_enabled)[0] == [
    "lineup",
    "catalog",
    "match",
    "validate",
    "export",
  ]


@pytest.mark.asyncio
async def test_startup_freshness_warnings_for_empty_and_expired_state(
  tmp_path: Path,
  caplog: pytest.LogCaptureFixture,
) -> None:
  """Verify startup freshness check warns on empty/expired data passively."""
  creds_path = tmp_path / "credentials.yaml"
  _write_creds(creds_path)
  cfg_path = _write_basic_config(
    tmp_path,
    creds_path=creds_path,
    server_url="http://provider.example:8080",
    logos_enabled=True,
  )
  cfg = load_config(cfg_path)

  cold_warnings = check_startup_data_freshness(cfg, now=1_800_000_000.0)
  assert len(cold_warnings) == 1
  assert "No exported lineup data found" in cold_warnings[0]
  assert "bellhop run" in cold_warnings[0]

  mgr = ConfigManager(cfg_path, initial_config=cfg)
  srv = UnifiedServeServer.from_config(cfg, config_manager=mgr)
  with caplog.at_level(logging.WARNING, logger="bellhop.serve"):
    await srv.start()
  try:
    assert any(
      "No exported lineup data found" in rec.getMessage()
      for rec in caplog.records
    )
    # Startup warnings must NOT trigger background pipeline files/locks.
    assert not (
      cfg.resolve_path(cfg.state.state_dir) / "pipeline.lock"
    ).exists()
    assert not (
      cfg.resolve_path(cfg.output.xtream_dir) / "bellhop_xtream_playlist.json"
    ).exists()
  finally:
    await srv.stop()

  out_dir = cfg.resolve_path(cfg.output.xtream_dir)
  write_private_json(
    out_dir / "bellhop_xtream_playlist.json",
    {
      "lineup_info": {"lineup_id": "CAN-0000001-X", "provider": "Sample"},
      "live_categories": [{"category_id": "1", "category_name": "General"}],
      "live_streams": [
        {
          "num": 1101,
          "name": "SRC",
          "stream_id": 1001,
          "category_id": "1",
        }
      ],
    },
  )
  stale_ts = 1_800_000_000.0 - (40 * 86400.0)
  write_mock_sd_snapshot(
    cfg.resolve_path(cfg.state.state_dir),
    make_mock_sd_lineup_payload(
      lineup_id="CAN-0000001-X",
      stations=[{"stationID": "10101", "name": "SRC", "callsign": "CBFT"}],
      channel_map=[{"stationID": "10101", "channel": "1101"}],
    ),
    saved_ts=stale_ts,
  )
  cat_path = cfg.catalog_snapshot_path()
  cat_path.parent.mkdir(parents=True, exist_ok=True)
  write_private_json(cat_path, {"saved_timestamp": stale_ts})
  write_private_json(
    cfg.logos_dir() / "index.json",
    {
      "schema_version": 2,
      "entries": {"http://img.example/a.png": {"fetched_at": stale_ts}},
    },
  )

  exp_warnings = check_startup_data_freshness(cfg, now=1_800_000_000.0)
  joined = "\n".join(exp_warnings)
  assert "Lineup snapshot" in joined and "expired" in joined
  assert "IPTV catalog snapshot is expired" in joined
  assert "Station logo cache is expired" in joined

  fresh_ts = 1_800_000_000.0 - 60.0
  write_mock_sd_snapshot(
    cfg.resolve_path(cfg.state.state_dir),
    make_mock_sd_lineup_payload(
      lineup_id="CAN-0000001-X",
      stations=[{"stationID": "10101", "name": "SRC", "callsign": "CBFT"}],
      channel_map=[{"stationID": "10101", "channel": "1101"}],
    ),
    saved_ts=fresh_ts,
  )
  write_private_json(cat_path, {"saved_timestamp": fresh_ts})
  write_private_json(
    cfg.logos_dir() / "index.json",
    {
      "schema_version": 2,
      "entries": {"http://img.example/a.png": {"fetched_at": fresh_ts}},
    },
  )
  assert check_startup_data_freshness(cfg, now=1_800_000_000.0) == []


class _SpiedServeServer(UnifiedServeServer):
  """Subclass capturing disk state during the synchronous IPC reload step."""

  old_png_path: Path | None = None
  bundle_path: Path | None = None
  epg_db_path: Path | None = None
  mid_reload_checks: dict[str, Any] = {}

  async def reload_from_disk(
    self,
    *,
    source: str = "ipc",
    phases: Sequence[str] = (),
    lineups: Sequence[str] = (),
  ) -> dict[str, Any]:
    if self.old_png_path is not None:
      self.mid_reload_checks["old_png_still_present"] = (
        self.old_png_path.is_file()
      )
    if self.bundle_path is not None and self.bundle_path.is_file():
      bundle = json.loads(self.bundle_path.read_text(encoding="utf-8"))
      self.mid_reload_checks["bundle_stream_count"] = len(
        bundle.get("live_streams", [])
      )
    if self.epg_db_path is not None and self.epg_db_path.is_file():
      with contextlib.closing(sqlite3.connect(self.epg_db_path)) as conn:
        titles = [
          str(r[0])
          for r in conn.execute("SELECT title FROM guide_airings").fetchall()
        ]
      self.mid_reload_checks["epg_titles_committed"] = titles
    return await super().reload_from_disk(
      source=source, phases=phases, lineups=lineups
    )


@pytest.mark.asyncio
async def test_staged_switchover_epg_precommit_and_post_ack_logo_prune(
  tmp_path: Path,
) -> None:
  """Verify E2E staged switchover, SQLite EPG pre-commit, & post-ACK prune."""
  now_ts = int(time.time())
  svg_v1 = (
    b'<svg xmlns="http://www.w3.org/2000/svg" width="80" height="80">'
    b'<rect x="10" y="10" width="60" height="60" fill="#111111"/></svg>'
  )
  svg_v2 = (
    b'<svg xmlns="http://www.w3.org/2000/svg" width="80" height="80">'
    b'<circle cx="40" cy="40" r="30" fill="#0055aa"/></svg>'
  )

  fake_xt = FakeXtreamServer(
    username="up_user",
    password="up_secret",
    categories=[
      {"category_id": "10", "category_name": "CANADA FR"},
      {"category_id": "20", "category_name": "CANADA SPORTS"},
    ],
    streams=[
      FakeStreamDef(
        stream_id=710101,
        name="CA-FR: ICI RADIO-CANADA MONTREAL HD",
        category_id="10",
        epg_channel_id="ICITeleMontreal.ca",
      )
    ],
    static_files={"/mock_logos/cbft_v1.svg": (svg_v1, "image/svg+xml")},
    programs=[
      FakeProgram(
        channel_id="ICITeleMontreal.ca",
        title="Le Telejournal v1",
        start_ts=now_ts - 600,
        stop_ts=now_ts + 1800,
      )
    ],
  )
  await fake_xt.start()

  try:
    creds_path = tmp_path / "credentials.yaml"
    _write_creds(creds_path)
    cfg_path = _write_basic_config(
      tmp_path,
      creds_path=creds_path,
      server_url=fake_xt.base_url,
      validation_enabled=False,
      logos_enabled=True,
      epg_verify=True,
    )
    state_dir = tmp_path / "state"
    write_mock_sd_snapshot(
      state_dir,
      make_mock_sd_lineup_payload(
        lineup_id="CAN-0000001-X",
        stations=[
          {
            "stationID": "10101",
            "name": "ICI Radio-Canada Télé (Montréal)",
            "callsign": "CBFTDT",
            "affiliate": "SRC",
            "broadcastLanguage": ["fr"],
            "stationLogo": [
              {
                "URL": f"{fake_xt.base_url}/mock_logos/cbft_v1.svg",
                "width": 80,
                "height": 80,
              }
            ],
          }
        ],
        channel_map=[{"stationID": "10101", "channel": "1101"}],
      ),
    )
    iptv_store = IptvOrgStore(make_mini_iptv_org_dir(tmp_path / "iptv_data"))

    # 1. Initial offline run before server startup.
    cfg = load_config(cfg_path)
    res1 = await PipelineRunner(cfg, iptv_org_store=iptv_store).run(
      PipelineRunOptions(force_refresh={"epg"})
    )
    assert res1.ipc_reload_ack is None
    assert res1.xtream_result is not None
    assert res1.xtream_result.emitted_streams == 1
    assets_dir = cfg.logos_dir() / "assets"
    v1_pngs = list(assets_dir.glob("*.png"))
    assert len(v1_pngs) >= 1
    old_png_path = v1_pngs[0]

    # 2. Build & start `_SpiedServeServer`.
    mgr = ConfigManager(cfg_path, initial_config=cfg)
    base_srv = UnifiedServeServer.from_config(cfg, config_manager=mgr)
    serve = _SpiedServeServer(
      base_srv.web_app,
      base_srv.xtream_app,
      epg_refresher=base_srv.epg_refresher,
      config_manager=mgr,
      web_enabled=True,
      web_host="127.0.0.1",
      web_port=0,
      xtream_enabled=True,
      xtream_host="127.0.0.1",
      xtream_port=0,
      logos_dir=cfg.logos_dir(),
      ipc_socket_path=cfg.serve_socket_path(),
    )
    serve.old_png_path = old_png_path
    serve.bundle_path = (
      cfg.resolve_path(cfg.output.xtream_dir) / "bellhop_xtream_playlist.json"
    )
    serve.epg_db_path = cfg.resolve_path(cfg.cache_dir) / "epg.sqlite3"
    serve.mid_reload_checks = {}

    await serve.start()
    try:
      base_url = f"http://127.0.0.1:{serve.bound_port}"
      async with TestHttpClient(
        base_url=base_url, follow_redirects=False, timeout=5.0
      ) as client:
        login_r = await client.post(
          "/api/auth/login",
          json={"email": "admin@example.com", "password": TEST_WEB_PASSWORD},
        )
        assert login_r.status_code == 200

        h1 = (await client.get("/api/health")).json()
        assert h1["channel_count"] == 1
        assert h1["epg_program_count"] == 1
        l1 = (await client.get("/api/lineup")).json()
        assert l1["channels"][0]["now_playing"]["title"] == "Le Telejournal v1"
        v1_logo_url = l1["channels"][0]["logo"]
        assert (await client.get(urlsplit(v1_logo_url).path)).status_code == 200

        xmltv_calls_before = fake_xt.xmltv_requests

        # 3. Mutate upstream catalog, SD lineup, logo SVG, and EPG title,
        #    then run external-style `PipelineRunner.run` against live server.
        fake_xt.streams.append(
          FakeStreamDef(
            stream_id=710401,
            name="CA-EN: TSN 1 FHD",
            category_id="20",
            epg_channel_id="TSN1.ca",
          )
        )
        fake_xt.static_files = {
          "/mock_logos/cbft_v2.svg": (svg_v2, "image/svg+xml")
        }
        fake_xt.programs = [
          FakeProgram(
            channel_id="ICITeleMontreal.ca",
            title="Le Telejournal v2",
            start_ts=now_ts - 600,
            stop_ts=now_ts + 1800,
          ),
          FakeProgram(
            channel_id="TSN1.ca",
            title="SportsCentre Live",
            start_ts=now_ts - 600,
            stop_ts=now_ts + 1800,
          ),
        ]
        write_mock_sd_snapshot(
          state_dir,
          make_mock_sd_lineup_payload(
            lineup_id="CAN-0000001-X",
            stations=[
              {
                "stationID": "10101",
                "name": "ICI Radio-Canada Télé (Montréal)",
                "callsign": "CBFTDT",
                "affiliate": "SRC",
                "broadcastLanguage": ["fr"],
                "stationLogo": [
                  {
                    "URL": f"{fake_xt.base_url}/mock_logos/cbft_v2.svg",
                    "width": 80,
                    "height": 80,
                  }
                ],
              },
              {
                "stationID": "10401",
                "name": "TSN1 HD",
                "callsign": "TSN1HD",
                "affiliate": "TSN",
                "broadcastLanguage": ["en"],
                "isHD": True,
              },
            ],
            channel_map=[
              {"stationID": "10101", "channel": "1101"},
              {"stationID": "10401", "channel": "1401"},
            ],
          ),
        )

        res2 = await PipelineRunner(cfg, iptv_org_store=iptv_store).run(
          PipelineRunOptions(force_refresh={"catalog", "logos", "epg"})
        )
        xmltv_after_run2 = fake_xt.xmltv_requests
        # 1 from `verify_epg_endpoint` + 1 from pre-flip SQLite WAL ingest:
        assert xmltv_after_run2 == xmltv_calls_before + 2
        assert res2.ipc_reload_ack is not None
        assert res2.ipc_reload_ack.reloaded_lineups == ("default",)
        assert res2.ipc_reload_ack.epg_programs == 2
        assert res2.ipc_reload_ack.lineup_updated_at > h1["lineup_updated_at"]

        # Verify staging & WAL pre-commit invariants observed DURING IPC reload:
        assert serve.mid_reload_checks["old_png_still_present"] is True
        assert serve.mid_reload_checks["bundle_stream_count"] == 2
        assert set(serve.mid_reload_checks["epg_titles_committed"]) == {
          "Le Telejournal v2",
          "SportsCentre Live",
        }

        # Verify old logo PNGs were pruned AFTER ACK.
        assert res2.logo_sync_stats is not None
        assert res2.logo_sync_stats.pruned_files == len(v1_pngs)
        for old_png in v1_pngs:
          assert not old_png.exists()

        # Running HTTP server reflects everything immediately without restart or
        # redundant upstream XMLTV re-fetch on `/api/health`.
        h2 = (await client.get("/api/health")).json()
        assert h2["channel_count"] == 2
        assert h2["epg_program_count"] == 2
        assert h2["epg_status"]["refreshing"] is False
        assert h2["lineup_updated_at"] > h1["lineup_updated_at"]
        assert fake_xt.xmltv_requests == xmltv_after_run2

        l2 = (await client.get("/api/lineup")).json()
        by_chno = {c["chno"]: c for c in l2["channels"]}
        assert by_chno[1101]["now_playing"]["title"] == "Le Telejournal v2"
        assert by_chno[1401]["now_playing"]["title"] == "SportsCentre Live"
        v2_logo_url = by_chno[1101]["logo"]
        assert v2_logo_url != v1_logo_url
        assert (await client.get(urlsplit(v2_logo_url).path)).status_code == 200

        xt_r = await client.get(
          "/player_api.php",
          params={
            "username": "xtuser01",
            "password": "xtpass01",
            "action": "get_live_streams",
          },
        )
        assert xt_r.status_code == 200
        assert {int(s["stream_id"]) for s in xt_r.json()} == {1101, 1401}

        epg_r = await client.get(
          "/xmltv.php",
          params={"username": "xtuser01", "password": "xtpass01"},
        )
        assert epg_r.status_code == 200
        assert "Le Telejournal v2" in epg_r.text
        assert "SportsCentre Live" in epg_r.text
    finally:
      await serve.stop()
  finally:
    await fake_xt.stop()


@pytest.mark.asyncio
async def test_multi_lineup_staged_switchover_and_ipc_reload(
  tmp_path: Path,
) -> None:
  """Verify multi-lineup pre-flip EPG sync, atomic switchover, & IPC reload."""
  now_ts = int(time.time())
  fake_xt = FakeXtreamServer(
    username="up_user",
    password="up_secret",
    categories=[
      {"category_id": "10", "category_name": "CANADA FR"},
      {"category_id": "20", "category_name": "US SPORTS"},
    ],
    streams=[
      FakeStreamDef(
        stream_id=710101,
        name="CA-FR: ICI RADIO-CANADA MONTREAL HD",
        category_id="10",
        epg_channel_id="ICITeleMontreal.ca",
      ),
      FakeStreamDef(
        stream_id=720201,
        name="US: ESPN HD",
        category_id="20",
        epg_channel_id="ESPN.us",
      ),
    ],
    programs=[
      FakeProgram(
        channel_id="ICITeleMontreal.ca",
        title="Journal Multi v1",
        start_ts=now_ts - 600,
        stop_ts=now_ts + 1800,
      ),
      FakeProgram(
        channel_id="ESPN.us",
        title="SportsCenter Multi v1",
        start_ts=now_ts - 600,
        stop_ts=now_ts + 1800,
      ),
    ],
  )
  await fake_xt.start()
  try:
    creds_path = tmp_path / "credentials.yaml"
    _write_creds(creds_path)
    cfg_path = _write_basic_config(
      tmp_path,
      creds_path=creds_path,
      server_url=fake_xt.base_url,
      multi_lineup=True,
      validation_enabled=False,
      logos_enabled=False,
      epg_verify=True,
    )
    state_dir = tmp_path / "state"
    write_mock_sd_snapshot(
      state_dir,
      make_mock_sd_lineup_payload(
        lineup_id="CAN-0000001-X",
        stations=[
          {
            "stationID": "10101",
            "name": "ICI Radio-Canada Télé",
            "callsign": "CBFTDT",
          }
        ],
        channel_map=[{"stationID": "10101", "channel": "1101"}],
      ),
    )
    write_mock_sd_snapshot(
      state_dir,
      make_mock_sd_lineup_payload(
        lineup_id="USA-NY10001-X",
        stations=[{"stationID": "32645", "name": "ESPN", "callsign": "ESPN"}],
        channel_map=[{"stationID": "32645", "channel": "570"}],
      ),
    )
    iptv_store = IptvOrgStore(
      make_mini_iptv_org_dir(
        tmp_path / "iptv_multi",
        extra_channels=[
          {
            "id": "ESPN.us",
            "name": "ESPN",
            "country": "US",
            "categories": ["sports"],
          }
        ],
        extra_feeds=[
          {
            "channel": "ESPN.us",
            "id": "Main",
            "is_main": True,
            "languages": ["eng"],
          }
        ],
      )
    )

    cfg = load_config(cfg_path)
    res1 = await PipelineRunner(cfg, iptv_org_store=iptv_store).run(
      PipelineRunOptions(force_refresh={"epg"})
    )
    assert res1.epg_sync_status is not None
    assert res1.epg_sync_status["program_count"] == 2

    mgr = ConfigManager(cfg_path, initial_config=cfg)
    srv = UnifiedServeServer.from_config(cfg, config_manager=mgr)
    await srv.start()
    try:
      async with TestHttpClient(
        base_url=f"http://127.0.0.1:{srv.bound_port}", timeout=5.0
      ) as client:
        assert (
          await client.post(
            "/api/auth/login",
            json={
              "email": "admin@example.com",
              "password": TEST_WEB_PASSWORD,
            },
          )
        ).status_code == 200

        fake_xt.programs = [
          FakeProgram(
            channel_id="ICITeleMontreal.ca",
            title="Journal Multi v2",
            start_ts=now_ts - 600,
            stop_ts=now_ts + 1800,
          ),
          FakeProgram(
            channel_id="ESPN.us",
            title="SportsCenter Multi v2",
            start_ts=now_ts - 600,
            stop_ts=now_ts + 1800,
          ),
        ]
        res2 = await PipelineRunner(cfg, iptv_org_store=iptv_store).run(
          PipelineRunOptions(force_refresh={"epg"})
        )
        assert res2.ipc_reload_ack is not None
        assert set(res2.ipc_reload_ack.reloaded_lineups) == {"ca_mtl", "us_ny"}
        assert not (
          cfg.resolve_path(cfg.output.xtream_dir)
          / "bellhop_xtream_playlist.json"
        ).exists()

        mtl_r = (await client.get("/api/lineup?lineup=ca_mtl")).json()
        ny_r = (await client.get("/api/lineup?lineup=us_ny")).json()
        assert (
          mtl_r["channels"][0]["now_playing"]["title"] == "Journal Multi v2"
        )
        assert (
          ny_r["channels"][0]["now_playing"]["title"] == "SportsCenter Multi v2"
        )
    finally:
      await srv.stop()
  finally:
    await fake_xt.stop()


@pytest.mark.asyncio
async def test_staged_xtream_export_cleanup_leaves_old_bundle_untouched(
  tmp_path: Path,
) -> None:
  """Verify uncommitted `StagedXtreamExport.cleanup` preserves old bundle."""
  from bellhop.pipeline.lineup_loader import CableLineup
  from bellhop.pipeline.models import LineupChannel, MappedChannel

  creds_path = tmp_path / "credentials.yaml"
  _write_creds(creds_path)
  cfg = load_config(_write_basic_config(tmp_path, creds_path=creds_path))
  xt_dir = cfg.resolve_path(cfg.output.xtream_dir)
  bundle_path = xt_dir / "bellhop_xtream_playlist.json"
  write_private_json(bundle_path, {"marker": "old_bundle"})

  lu = CableLineup(
    lineup_id="CAN-0000001-X",
    provider="Sample",
    market="MTL",
    postal_prefix="",
    channels=[
      LineupChannel(chno=1101, channel_id="10101", name="SRC", group="News")
    ],
  )
  staged = await stage_xtream_playlist_and_guide(
    lu,
    [MappedChannel(channel=lu.channels[0])],
    cfg,
    verify_epg=False,
  )
  assert staged.staged_bundle_path.is_file()
  assert json.loads(bundle_path.read_text(encoding="utf-8")) == {
    "marker": "old_bundle"
  }
  staged.cleanup()
  assert not staged.staged_bundle_path.exists()
  assert json.loads(bundle_path.read_text(encoding="utf-8")) == {
    "marker": "old_bundle"
  }
  # Covering `stage_private_json` directly with cleanup as well:
  extra_staged = stage_private_json(xt_dir / "extra.json", {"ok": True})
  assert extra_staged.is_file()
  extra_staged.unlink()


@pytest.mark.asyncio
async def test_ipc_error_branches_and_sync_store_helpers(
  tmp_path: Path,
) -> None:
  """Cover IPC edge/error paths, stale socket cleanup, & EPG sync stores."""
  assert _format_lock_holder(b"") == ""
  assert _format_lock_holder(b"raw holder") == "raw holder"
  assert _format_lock_holder(b"[1, 2]") == ""
  assert (
    _format_lock_holder(
      json.dumps({"pid": 42, "started_at": "2026-01-01T00:00:00Z"}).encode()
    )
    == "pid=42, started=2026-01-01T00:00:00Z"
  )

  sock_path = tmp_path / "cache" / "serve.sock"
  # Offline request returns None
  assert await notify_serve_reload(sock_path) is None

  # Create stale non-listening file at socket path and verify cleanup on start()
  sock_path.parent.mkdir(parents=True, exist_ok=True)
  sock_path.write_text("stale", encoding="utf-8")

  async def _handler(payload: dict[str, Any]) -> dict[str, Any]:
    if payload.get("op") == "boom":
      raise RuntimeError("boom error")
    return {"ok": False, "error": f"unknown:{payload.get('op')}"}

  srv = ServeIpcServer(sock_path, _handler, timeout_sec=1.0)
  assert await srv.start() is True
  try:
    # Calling start() twice returns True idempotently; second server skips bind
    assert await srv.start() is True
    srv2 = ServeIpcServer(sock_path, _handler)
    assert await srv2.start() is False

    # Unknown op -> ok=False -> notify_serve_reload returns None
    assert await notify_serve_reload(sock_path) is None

    # Handler exception -> ok=False with error message
    boom_resp = await send_ipc_request(sock_path, {"op": "boom"})
    assert boom_resp is not None and boom_resp["ok"] is False

    # Raw wire edge cases: invalid JSON, non-dict JSON, oversized line
    async def _raw_send(raw_bytes: bytes) -> dict[str, Any]:
      with _unix_socket_path(sock_path) as eff:
        reader, writer = await asyncio.open_unix_connection(eff)
      try:
        writer.write(raw_bytes)
        await writer.drain()
        resp = await reader.readline()
        return dict(json.loads(resp.decode("utf-8")))
      finally:
        writer.close()
        await writer.wait_closed()

    bad_json = await _raw_send(b"{not-json}\n")
    assert bad_json["ok"] is False
    bad_type = await _raw_send(b"[1, 2, 3]\n")
    assert bad_type == {"ok": False, "error": "Expected JSON object."}
    oversized = await _raw_send(b"x" * (MAX_IPC_LINE_BYTES + 8) + b"\n")
    assert oversized["ok"] is False
  finally:
    await srv.stop()

  # EPG sync factory & StaticGuideStore direct branches
  creds_path = tmp_path / "credentials.yaml"
  _write_creds(creds_path)
  cfg = load_config(_write_basic_config(tmp_path, creds_path=creds_path))
  refresher = build_epg_refresher_from_config(cfg)
  assert refresher.config.cache_file == cfg.resolve_path(cfg.cache_dir) / (
    "epg.sqlite3"
  )

  static = StaticGuideStore(
    {"default": BundleGuideSnapshot(lineup_id="CAN-0000001-X")}
  )
  assert "default" in static.cached_snapshots()
  assert static.get_snapshot().lineup_id == "CAN-0000001-X"
  static.touch_epg_revision(xmltv_url="http://panel.example/xmltv.php")
  assert static.get_snapshot().xmltv_url == "http://panel.example/xmltv.php"
  empty_static = StaticGuideStore({})
  assert empty_static.get_snapshot().channels == []


def test_inspect_pipeline_lock_states(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  """Verify `inspect_pipeline_lock` detects missing, idle, held, & symlink."""
  import errno
  import fcntl

  lock_path = tmp_path / "state" / "pipeline.lock"
  assert inspect_pipeline_lock(lock_path).locked is False

  # Unlocked file reports unlocked.
  lock_path.parent.mkdir(parents=True, exist_ok=True)
  lock_path.write_text("{}", encoding="utf-8")
  assert inspect_pipeline_lock(lock_path).locked is False

  # Symlink is refused cleanly and treated as unlocked.
  target = tmp_path / "real.txt"
  target.write_text("x", encoding="utf-8")
  sym_lock = tmp_path / "sym.lock"
  sym_lock.symlink_to(target)
  assert inspect_pipeline_lock(sym_lock).locked is False

  # Held exclusive lock in a subprocess reports PID, started_at, & phases.
  holder_code = (
    "import sys, time\n"
    "from pathlib import Path\n"
    "from bellhop.common.ipc import PipelineLock\n"
    "with PipelineLock(Path(sys.argv[1]), metadata={'phases': ['lineup', 'export']}):\n"
    "  print('LOCKED', flush=True)\n"
    "  time.sleep(20)\n"
  )
  with subprocess.Popen(
    [sys.executable, "-c", holder_code, str(lock_path)],
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    text=True,
  ) as holder:
    try:
      assert holder.stdout is not None
      assert holder.stdout.readline().strip() == "LOCKED"
      held = inspect_pipeline_lock(lock_path)
      assert held.locked is True
      assert held.pid == holder.pid
      assert held.started_at is not None and len(held.started_at) > 0
      assert held.phases == ("lineup", "export")
    finally:
      holder.terminate()
      holder.wait(timeout=5)

  released = inspect_pipeline_lock(lock_path)
  assert released.locked is False

  # Non-regular FIFO lock path is refused cleanly without blocking.
  fifo_lock = tmp_path / "fifo.lock"
  os.mkfifo(fifo_lock)
  assert inspect_pipeline_lock(fifo_lock).locked is False

  # Edge cases in `_parse_lock_status_payload` (empty, invalid, list, bool pid).
  assert _parse_lock_status_payload(b"").locked is True
  assert _parse_lock_status_payload(b"not-json").pid is None
  assert _parse_lock_status_payload(b"[1, 2]").phases == ()
  bool_pid_st = _parse_lock_status_payload(
    b'{"pid": true, "started_at": "  ", "phases": ["validate", ""]}'
  )
  assert bool_pid_st.locked is True
  assert bool_pid_st.pid is None
  assert bool_pid_st.started_at is None
  assert bool_pid_st.phases == ("validate",)

  # Non-contention `flock` OSError -> unlocked; `pread` OSError -> locked
  # fallback.
  orig_flock = fcntl.flock

  def _bad_flock(_fd: int, _op: int) -> None:
    raise OSError(errno.EINVAL, "einval")

  monkeypatch.setattr(fcntl, "flock", _bad_flock)
  assert inspect_pipeline_lock(lock_path).locked is False

  def _busy_flock(_fd: int, op: int) -> None:
    if op & fcntl.LOCK_SH:
      raise OSError(errno.EAGAIN, "busy")

  def _bad_pread(_fd: int, _n: int, _off: int) -> bytes:
    raise OSError(errno.EIO, "read err")

  monkeypatch.setattr(fcntl, "flock", _busy_flock)
  monkeypatch.setattr(os, "pread", _bad_pread)
  busy_fallback = inspect_pipeline_lock(lock_path)
  assert busy_fallback.locked is True
  assert busy_fallback.pid is None
  monkeypatch.setattr(fcntl, "flock", orig_flock)


@pytest.mark.asyncio
async def test_serve_ipc_server_closes_writer_on_immediate_eof(
  tmp_path: Path,
) -> None:
  """Immediate client EOF still closes the server-side `StreamWriter`."""
  sock_path = tmp_path / "eof.sock"
  closed_events: list[bool] = []
  orig_close = asyncio.StreamWriter.close

  def _tracking_close(self: asyncio.StreamWriter) -> None:
    closed_events.append(True)
    orig_close(self)

  async def _handler(_payload: dict[str, Any]) -> dict[str, Any]:
    return {"ok": True}

  srv = ServeIpcServer(sock_path, _handler, timeout_sec=1.0)
  await srv.start()
  try:
    with pytest.MonkeyPatch.context() as mp:
      mp.setattr(asyncio.StreamWriter, "close", _tracking_close)
      _reader, client_writer = await asyncio.open_unix_connection(
        str(sock_path)
      )
      client_writer.close()
      await client_writer.wait_closed()
      for _ in range(20):
        if len(closed_events) >= 2:
          break
        await asyncio.sleep(0.02)
      assert len(closed_events) >= 2
  finally:
    await srv.stop()

"""Tests for the config-driven `PipelineRunner` and `bellhop` CLI."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from bellhop.cli import main as cli_main
from bellhop.config import load_config
from bellhop.pipeline.runner import (
  PipelineConfigError,
  PipelineRunner,
  PipelineRunOptions,
  parse_phase_tokens,
  parse_refresh_targets,
  resolve_active_phases,
)
from tests.conftest import (
  TEST_PASSWORD_HASH,
  make_mock_sd_lineup_payload,
  make_test_matcher,
  write_mock_sd_snapshot,
)


def test_phase_and_refresh_parsing() -> None:
  assert parse_phase_tokens(["export"]) == ["export"]
  assert parse_phase_tokens(["epg"]) == ["export"]
  assert parse_phase_tokens(["3,1", "5"]) == ["lineup", "match", "export"]
  assert parse_refresh_targets([]) == {"lineup", "catalog", "logos", "epg"}
  assert parse_refresh_targets(["logos"]) == {"logos"}
  assert parse_refresh_targets(["lineup,epg"]) == {"lineup", "epg"}

  with pytest.raises(PipelineConfigError):
    parse_phase_tokens(["nonexistent_phase"])


def test_dry_run_writes_nothing_and_selective_phases_compose(
  tmp_path: Path,
) -> None:
  import asyncio

  seed_catalog = tmp_path / "seed_streams.json"
  seed_catalog.write_text(
    json.dumps(
      [
        {
          "stream_id": 101,
          "name": "CA FR: RDS FHD",
          "category_name": "CA",
          "epg_channel_id": "RDS.ca",
        }
      ]
    ),
    encoding="utf-8",
  )
  state_dir = tmp_path / "state"
  out_report = tmp_path / "output" / "report.json"
  out_xtream = tmp_path / "output" / "xtream"
  write_mock_sd_snapshot(
    state_dir,
    make_mock_sd_lineup_payload(
      lineup_id="CAN-0000001-X",
      provider="Sample Fiber TV",
      market="Montréal, QC",
      postal_prefix="H3B",
      stations=[
        {
          "stationID": "10108",
          "name": "RDS",
          "callsign": "RDS",
          "affiliate": "RDS",
          "broadcastLanguage": ["fr"],
        }
      ],
      channel_map=[
        {"stationID": "10108", "channel": "108"},
        {"stationID": "10108", "channel": "1108"},
      ],
    ),
  )

  creds_path = tmp_path / "credentials.yaml"
  creds_path.write_text(
    f"""\
accounts:
  alice:
    email: "alice@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    xtream_username: "alicex01"
    xtream_password: "alicep01"
    upstream_username: "alice"
    upstream_password: "secret_password"
""",
    encoding="utf-8",
  )

  cache_dir = tmp_path / "cache"
  cfg_path = tmp_path / "config.yaml"
  cfg_path.write_text(
    f"""\
credentials_file: "{creds_path}"
paths:
  cache_dir: "{cache_dir}"
  state_dir: "{state_dir}"
  seed_json: "{seed_catalog}"
  report_path: "{out_report}"
  xtream_output_dir: "{out_xtream}"
upstream_xtream:
  server_url: "http://panel.example"
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
  validation:
    enabled: true
  logos:
    enabled: false
  epg:
    verify: false
""",
    encoding="utf-8",
  )

  cfg = load_config(cfg_path)
  redacted = cfg.to_dict(redact_secrets=True)
  assert redacted["accounts"]["alice"]["upstream_password"] == "***"
  assert redacted["accounts"]["alice"]["xtream_password"] == "***"
  active, skipped = resolve_active_phases(cfg, skip_phases=["validate"])
  assert active == ["lineup", "catalog", "match", "export"]
  assert skipped == ["validate"]

  # 1. Dry-run computes match & validation queue without creating state/ or
  #    output/ files
  runner = PipelineRunner(cfg)
  dry_res = asyncio.run(runner.run(PipelineRunOptions(dry_run=True)))
  assert dry_res.dry_run is True
  assert dry_res.mapping_saved is False
  assert dry_res.validation_would_probe_slots == 1
  assert dry_res.validation_probed_streams == 0
  assert not (state_dir / "channel_mapping.json").exists()
  assert not out_report.exists()
  assert not (out_xtream / "get_live_streams.json").exists()

  # 2. CLI `--phase lineup,catalog,match` persists mapping state only (no
  #    outputs yet)
  rc1 = cli_main(
    ["run", "-c", str(cfg_path), "--phase", "lineup,catalog,match", "--quiet"]
  )
  assert rc1 == 0
  assert (state_dir / "channel_mapping.json").is_file()
  assert not out_report.exists()
  assert not (out_xtream / "get_live_streams.json").exists()

  # 3. CLI `--phase export` hydrates state and emits report + Xtream JSON.
  rc2 = cli_main(["run", "-c", str(cfg_path), "--phase", "export", "--quiet"])
  assert rc2 == 0
  assert out_report.is_file()
  assert (out_xtream / "get_live_streams.json").is_file()

  # 3b. CLI `--phase epg` populates `cache/epg.sqlite3` directly
  xml_local = tmp_path / "local.xml"
  xml_local.write_text(
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    "<tv>\n"
    '  <programme start="20990101000000 +0000" stop="20990101010000 +0000" channel="RDS.ca">\n'
    "    <title>Hockey Canadiens</title>\n"
    "  </programme>\n"
    "</tv>\n",
    encoding="utf-8",
  )
  cfg_with_xml = cfg_path.read_text(encoding="utf-8").replace(
    "xmltv_file: null", f'xmltv_file: "{xml_local}"'
  )
  if "xmltv_file:" not in cfg_with_xml:
    cfg_with_xml = cfg_with_xml.replace(
      "paths:\n", f'paths:\n  xmltv_file: "{xml_local}"\n'
    )
  cfg_path.write_text(cfg_with_xml, encoding="utf-8")
  rc_epg = cli_main(["run", "-c", str(cfg_path), "--phase", "epg", "--quiet"])
  assert rc_epg == 0
  assert (tmp_path / "cache" / "epg.sqlite3").is_file()

  # 4. Bare `bellhop -c ... --dry-run` defaults to `run`; invalid phase /
  #    missing config return exit code 2
  assert cli_main(["-c", str(cfg_path), "--dry-run", "--quiet"]) == 0
  assert (
    cli_main(["run", "-c", str(cfg_path), "--phase", "bogus_phase", "--quiet"])
    == 2
  )
  assert cli_main(["run", "-c", str(tmp_path / "missing.yaml"), "--quiet"]) == 2


async def test_expired_account_auto_skips_validate_and_completes_matching_and_exports(
  tmp_path: Path,
) -> None:
  """Verify expired Xtream accounts skip `validate` and complete export."""
  from aiohttp import web

  status_box = {"status": "Active"}
  stream_probes: list[str] = []

  async def handle_api(request: web.Request) -> web.Response:
    action = request.query.get("action", "")
    if not action:
      return web.json_response(
        {
          "user_info": {
            "username": "alice",
            "status": status_box["status"],
            "auth": 1,
            "active_cons": "0",
            "max_connections": "1",
          },
          "server_info": {"server_protocol": "http"},
        }
      )
    if action == "get_live_categories":
      return web.json_response([{"category_id": "1", "category_name": "CA"}])
    return web.json_response(
      [
        {
          "stream_id": 501,
          "name": "CA: YTV",
          "category_id": "1",
          "epg_channel_id": "YTV.ca",
        }
      ]
    )

  async def handle_stream(request: web.Request) -> web.Response:
    stream_probes.append(request.path)
    return web.Response(status=503, text="Expired placeholder")

  app = web.Application()
  app.router.add_get("/player_api.php", handle_api)
  app.router.add_get("/live/{user}/{pw}/{sid}", handle_stream)
  runner_srv = web.AppRunner(app)
  await runner_srv.setup()
  site = web.TCPSite(runner_srv, "127.0.0.1", 0)
  await site.start()
  try:
    port = int(runner_srv.addresses[0][1])

    state_dir = tmp_path / "state"
    write_mock_sd_snapshot(
      state_dir,
      make_mock_sd_lineup_payload(
        lineup_id="CAN-0000001-X",
        provider="Sample Fiber TV",
        market="Montréal, QC",
        postal_prefix="H3B",
        stations=[
          {
            "stationID": "10552",
            "name": "YTV",
            "callsign": "YTV",
            "broadcastLanguage": ["en"],
          }
        ],
        channel_map=[{"stationID": "10552", "channel": "552"}],
      ),
    )
    creds_path = tmp_path / "credentials.yaml"
    creds_path.write_text(
      f"""\
accounts:
  alice:
    email: "alice@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    xtream_username: "alicex01"
    xtream_password: "alicep01"
    upstream_username: "alice"
    upstream_password: "secret"
""",
      encoding="utf-8",
    )
    out_report = tmp_path / "output" / "report.json"
    out_xtream = tmp_path / "output" / "xtream" / "get_live_streams.json"
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
      f"""\
credentials_file: "{creds_path}"
paths:
  state_dir: "{state_dir}"
  cache_dir: "{tmp_path / "cache"}"
  report_path: "{out_report}"
  xtream_output_dir: "{tmp_path / "output" / "xtream"}"
upstream_xtream:
  server_url: "http://127.0.0.1:{port}"
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
  validation:
    enabled: true
  logos:
    enabled: false
  epg:
    verify: false
""",
      encoding="utf-8",
    )
    cfg = load_config(cfg_path)
    # Run 1: fetch active catalog + match (explicitly skip validate)
    await PipelineRunner(cfg).run(PipelineRunOptions(skip_phases=["validate"]))

    # Account expires while daily catalog snapshot is still fresh (<24h TTL)
    status_box["status"] = "Expired"
    res_cached = await PipelineRunner(cfg).run()
    assert res_cached.validation_skipped_reason == (
      "Xtream account status is 'Expired'"
    )
    assert "validate" in res_cached.skipped_phases
    assert "validate" not in res_cached.executed_phases
    assert "export" in res_cached.executed_phases
    assert out_report.is_file()
    assert out_xtream.is_file() and "YTV" in out_xtream.read_text(
      encoding="utf-8"
    )

    # Even with `--force-refresh catalog` while Expired, matching + exports
    # succeed
    res_fresh = await PipelineRunner(cfg).run(
      PipelineRunOptions(force_refresh={"catalog"})
    )
    assert res_fresh.validation_skipped_reason == (
      "Xtream account status is 'Expired'"
    )
    assert stream_probes == []
    saved = json.loads((state_dir / "channel_mapping.json").read_text())
    assert saved["schema_version"] == 2
    assert (
      saved["channels"]["10552"]["candidates"][0]["validation_status"]
      == "unvalidated"
    )
    assert saved["channels"]["10552"]["preferred_stream_id"] == 501
  finally:
    await runner_srv.cleanup()


def test_cli_non_quiet_panels_dry_run_export_and_empty_phases(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  """Verify non-quiet Rich panels render for CLI execution modes.

  Covers `--dry-run`, `--phase export`, and empty phase sets.
  """
  import io

  from rich.console import Console

  from bellhop import cli

  buf = io.StringIO()
  monkeypatch.setattr(
    cli,
    "console",
    Console(file=buf, width=120, force_terminal=False, color_system=None),
  )

  seed_catalog = tmp_path / "seed_streams.json"
  seed_catalog.write_text(
    json.dumps(
      [
        {
          "stream_id": 101,
          "name": "CA FR: RDS FHD",
          "category_name": "CA",
          "epg_channel_id": "RDS.ca",
        }
      ]
    ),
    encoding="utf-8",
  )
  state_dir = tmp_path / "state"
  write_mock_sd_snapshot(
    state_dir,
    make_mock_sd_lineup_payload(
      lineup_id="CAN-0000001-X",
      provider="Sample Fiber TV",
      market="Montréal, QC",
      postal_prefix="H3B",
      stations=[
        {
          "stationID": "10108",
          "name": "RDS",
          "callsign": "RDS",
          "affiliate": "RDS",
          "broadcastLanguage": ["fr"],
        }
      ],
      channel_map=[
        {"stationID": "10108", "channel": "108"},
        {"stationID": "10108", "channel": "1108"},
      ],
    ),
  )
  xml_local = tmp_path / "guide.xml"
  xml_local.write_text(
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    "<tv>\n"
    '  <programme start="20990101000000 +0000" stop="20990101010000 +0000" channel="sd.10108">\n'
    "    <title>Hockey Canadiens</title>\n"
    "  </programme>\n"
    "</tv>\n",
    encoding="utf-8",
  )
  creds_path = tmp_path / "credentials.yaml"
  creds_path.write_text(
    f"""\
accounts:
  alice:
    email: "alice@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    xtream_username: "alicex01"
    xtream_password: "alicep01"
    upstream_username: "alice"
    upstream_password: "secret_password"
""",
    encoding="utf-8",
  )
  cfg_path = tmp_path / "config.yaml"
  cfg_path.write_text(
    f"""\
credentials_file: "{creds_path}"
paths:
  cache_dir: "{tmp_path / "cache"}"
  state_dir: "{state_dir}"
  seed_json: "{seed_catalog}"
  report_path: "{tmp_path / "output" / "report.json"}"
  xtream_output_dir: "{tmp_path / "output" / "xtream"}"
  xmltv_file: "{xml_local}"
upstream_xtream:
  server_url: "http://panel.example"
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
  validation:
    enabled: true
  logos:
    enabled: false
  epg:
    verify: false
""",
    encoding="utf-8",
  )

  # 1. Non-quiet `--dry-run` renders progress lines & Phase 1–5 panels without
  #    writing files
  assert cli_main(["run", "-c", str(cfg_path), "--dry-run"]) == 0
  dry_out = buf.getvalue()
  assert "lineup: Retrieving lineups" in dry_out
  assert "catalog: Fetching IPTV catalog" in dry_out
  assert "match: Matching SD lineups (Side A)" in dry_out
  assert "match: Matching provider catalog (Side B)" in dry_out
  assert "match: Joining SD & IPTV matches" in dry_out
  assert "Phase (1) — Lineup Retrieval" in dry_out
  assert "Phase (2) — IPTV Catalog Fetch" in dry_out
  assert "Phase (3) — Two-Sided Channel Matcher" in dry_out
  assert "Dry-Run Mode" in dry_out
  assert "Sample Fiber TV (Montréal, QC)" in dry_out

  # 1b. `--quiet` suppresses both progress output and summary panels
  buf.truncate(0)
  buf.seek(0)
  assert cli_main(["run", "-c", str(cfg_path), "--dry-run", "--quiet"]) == 0
  assert buf.getvalue() == ""

  # 2. Non-quiet `--skip validate --force-refresh epg` emits full SD+HD
  #    coverage, report, Xtream bundle & EPG sync panels
  buf.truncate(0)
  buf.seek(0)
  assert (
    cli_main(
      [
        "run",
        "-c",
        str(cfg_path),
        "--skip",
        "validate",
        "--force-refresh",
        "epg",
      ]
    )
    == 0
  )
  export_out = buf.getvalue()
  assert "export: Exporting bundles & EPG" in export_out
  assert "Phase (5) — Lineup Coverage & Diagnostics" in export_out
  assert "Full Lineup + deduplicated semantic groups" in export_out
  assert "Phase (5) — Official Xtream JSON & EPG Export" in export_out
  assert "EPG Cache Sync:" in export_out
  assert "OK" in export_out

  # 3. Non-quiet empty phase set prints warning and exits 0
  buf.truncate(0)
  buf.seek(0)
  assert (
    cli_main(
      ["run", "-c", str(cfg_path), "--phase", "lineup", "--skip", "lineup"]
    )
    == 0
  )
  assert "No active phases selected" in buf.getvalue()


@pytest.mark.asyncio
async def test_cli_serve_shared_and_split_banners_and_clean_cancellation(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  """Verify `_execute_cli_serve` renders shared & split banners cleanly."""
  import asyncio
  import io

  from rich.console import Console

  from bellhop import cli
  from tests.conftest import await_until, write_minimal_xtream_export

  buf = io.StringIO()
  monkeypatch.setattr(
    cli,
    "console",
    Console(file=buf, width=120, force_terminal=False, color_system=None),
  )

  xt_dir = write_minimal_xtream_export(tmp_path / "output" / "xtream")

  creds_serve = tmp_path / "credentials_serve.yaml"
  creds_serve.write_text(
    f"""\
accounts:
  web_admin:
    email: "web_admin@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    xtream_username: "xtuser01"
    xtream_password: "xtpass01"
    upstream_username: "up_user"
    upstream_password: "up_pass"
""",
    encoding="utf-8",
  )

  # Case A: Shared Web Guide + Xtream listener on ephemeral port 0
  cfg_shared = tmp_path / "config_shared.yaml"
  cfg_shared.write_text(
    f"""\
credentials_file: "{creds_serve}"
paths:
  cache_dir: "{tmp_path / "cache"}"
  state_dir: "{tmp_path / "state"}"
  xtream_output_dir: "{xt_dir}"
web_server:
  enabled: true
  host: "127.0.0.1"
  port: 0
xtream_server:
  enabled: true
pipeline:
  epg:
    verify: false
    refresh_hours: 6.0
""",
    encoding="utf-8",
  )

  args_shared = cli.build_parser().parse_args(
    ["serve", "-c", str(cfg_shared), "-v"]
  )
  serve_task = asyncio.create_task(cli._execute_cli_serve(args_shared))
  await await_until(
    lambda: "Unified Web Guide & Xtream API Server" in buf.getvalue(),
    description="shared bellhop serve banner",
  )
  serve_task.cancel()
  assert await serve_task == 0
  shared_banner = buf.getvalue()
  assert "shared Web Guide + Xtream API" in shared_banner
  assert "web_admin@example.com" in shared_banner
  assert "1 account(s)" in shared_banner

  # Case B: Split / Web-disabled Xtream-only listener (`web_server.enabled:
  # false`)
  buf.truncate(0)
  buf.seek(0)
  cfg_split = tmp_path / "config_split.yaml"
  cfg_split.write_text(
    f"""\
credentials_file: "{creds_serve}"
paths:
  cache_dir: "{tmp_path / "cache"}"
  state_dir: "{tmp_path / "state"}"
  xtream_output_dir: "{xt_dir}"
web_server:
  enabled: false
  host: "127.0.0.1"
  port: 0
xtream_server:
  enabled: true
  host: "127.0.0.1"
  port: 0
pipeline:
  epg:
    verify: false
""",
    encoding="utf-8",
  )
  args_split = cli.build_parser().parse_args(["serve", "-c", str(cfg_split)])
  split_task = asyncio.create_task(cli._execute_cli_serve(args_split))
  await await_until(
    lambda: "Xtream API URL:" in buf.getvalue(),
    description="split Xtream-only bellhop serve banner",
  )
  split_task.cancel()
  assert await split_task == 0
  split_banner = buf.getvalue()
  assert "Disabled (`web_server.enabled: false`)" in split_banner
  assert "1 account(s)" in split_banner


@pytest.mark.asyncio
async def test_pipeline_progress_events_for_grouping_matching_and_validation(
  tmp_path: Path,
) -> None:
  """Verify grouping, indexing/matching, & validation emit accurate progress."""
  import aiohttp

  from bellhop.pipeline.lineup_loader import RawSdLineup
  from bellhop.pipeline.mapping_state import (
    MappingDocument,
    reconcile_two_sided_mapping,
    validate_mapping_candidates,
  )
  from bellhop.pipeline.matching import (
    project_raw_sd_lineup,
    run_side_a_cached,
    run_side_b_cached,
  )
  from bellhop.pipeline.models import (
    LineupChannel,
    PipelineProgressEvent,
    ProbeResult,
    XtreamStream,
  )
  from bellhop.pipeline.semantic_grouping import assign_semantic_groups
  from bellhop.pipeline.validator import StreamValidator
  from bellhop.xtream.client import XtreamAccountInfo, XtreamCatalog

  # 1. Semantic grouping progress preserves exact output while emitting
  #    monotonic enrich milestones through completion.
  sample_specs = [
    (1108, "RDS", "fr"),
    (1110, "TSN", "en"),
    (1500, "CNN", "en"),
    (1502, "CP24", "en"),
    (1552, "YTV", "en"),
    (1555, "Télétoon", "fr"),
  ]
  chs_plain = [
    LineupChannel(chno=chno, name=name, group="General", language=lang)
    for chno, name, lang in sample_specs
  ]
  chs_prog = [
    LineupChannel(chno=chno, name=name, group="General", language=lang)
    for chno, name, lang in sample_specs
  ]
  assign_semantic_groups(chs_plain, country="CAN")
  group_events: list[PipelineProgressEvent] = []
  assign_semantic_groups(
    chs_prog,
    country="CAN",
    on_progress=group_events.append,
    label="Sample TV",
  )
  assert [c.group for c in chs_prog] == [c.group for c in chs_plain]
  assert group_events[0].stage == "group"
  assert group_events[0].completed == 0
  assert group_events[0].total == len(sample_specs)
  assert group_events[0].message == "Grouping Sample TV"
  assert any("enriching" in ev.detail for ev in group_events)
  assert any("groups" in ev.detail for ev in group_events)
  grp_completed = [
    ev.completed for ev in group_events if ev.completed is not None
  ]
  assert grp_completed == sorted(grp_completed)
  assert group_events[-1].finished is True
  assert group_events[-1].completed == len(sample_specs)

  # 2. Side A/B & two-sided join emit monotonic progress in single & multi modes
  matcher = make_test_matcher(
    raw_channels=[
      {
        "id": "RDS.ca",
        "name": "RDS",
        "country": "CA",
        "categories": ["sports"],
      },
      {
        "id": "CNN.us",
        "name": "CNN",
        "country": "US",
        "categories": ["news"],
      },
      {
        "id": "TSN1.ca",
        "name": "TSN1",
        "country": "CA",
        "categories": ["sports"],
      },
    ],
    raw_feeds=[
      {
        "channel": "RDS.ca",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "broadcast_area": ["c/CA"],
        "languages": ["fra"],
      },
      {
        "channel": "CNN.us",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "broadcast_area": ["c/US"],
        "languages": ["eng"],
      },
      {
        "channel": "TSN1.ca",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "broadcast_area": ["c/CA"],
        "languages": ["eng"],
      },
    ],
  )
  streams = [
    XtreamStream(stream_id=101, name="CA FR: RDS FHD", epg_channel_id="RDS.ca"),
    XtreamStream(
      stream_id=102, name="CA EN: TSN1 FHD", epg_channel_id="TSN1.ca"
    ),
    XtreamStream(stream_id=103, name="US: CNN FHD", epg_channel_id="CNN.us"),
  ]
  sb_events: list[PipelineProgressEvent] = []
  sb, sb_recomputed = run_side_b_cached(
    streams,
    matcher=matcher,
    cache_path=tmp_path / "cache" / "sb.json",
    on_progress=sb_events.append,
  )
  assert sb_recomputed is True
  assert sb_events[0].stage == "match"
  assert sb_events[0].completed == 0
  assert sb_events[-1].finished is True
  assert sb_events[-1].completed == sb_events[-1].total == 3

  creds = tmp_path / "creds.yaml"
  creds.write_text(
    f"""\
accounts:
  alice:
    email: "alice@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    xtream_username: "alicex01"
    xtream_password: "alicep01"
    upstream_username: "alice"
    upstream_password: "secret"
""",
    encoding="utf-8",
  )
  cfg_path = tmp_path / "cfg.yaml"
  cfg_path.write_text(
    f"""\
credentials_file: "{creds}"
paths:
  state_dir: "{tmp_path / "state"}"
  cache_dir: "{tmp_path / "cache"}"
  report_path: "{tmp_path / "output" / "report.json"}"
  xtream_output_dir: "{tmp_path / "output" / "xtream"}"
upstream_xtream:
  server_url: "http://panel.example"
""",
    encoding="utf-8",
  )
  cfg = load_config(cfg_path)
  catalog = XtreamCatalog(
    account=XtreamAccountInfo(username="alice", status="Active"),
    categories={},
    streams=streams,
  )

  raw_a = RawSdLineup.from_payload(
    "CAN-A-X",
    make_mock_sd_lineup_payload(
      lineup_id="CAN-A-X",
      provider="Lineup A",
      market="Montreal",
      postal_prefix="H3B",
      stations=[
        {"stationID": "58592", "name": "RDS", "broadcastLanguage": ["fr"]},
        {"stationID": "58646", "name": "CNN", "broadcastLanguage": ["en"]},
      ],
      channel_map=[
        {"stationID": "58592", "channel": "1108"},
        {"stationID": "58646", "channel": "1500"},
      ],
    ),
  )
  raw_b = RawSdLineup.from_payload(
    "CAN-B-X",
    make_mock_sd_lineup_payload(
      lineup_id="CAN-B-X",
      provider="Lineup B",
      market="Toronto",
      postal_prefix="M5V",
      stations=[
        {"stationID": "58646", "name": "CNN", "broadcastLanguage": ["en"]},
        {"stationID": "58600", "name": "TSN1", "broadcastLanguage": ["en"]},
      ],
      channel_map=[
        {"stationID": "58646", "channel": "500"},
        {"stationID": "58600", "channel": "401"},
      ],
    ),
  )
  sa_events: list[PipelineProgressEvent] = []
  sa, sa_recomputed = run_side_a_cached(
    [raw_a, raw_b],
    matcher=matcher,
    cache_path=tmp_path / "cache" / "sa.json",
    on_progress=sa_events.append,
  )
  assert sa_recomputed is True
  assert sa_events[0].stage == "match"
  assert sa_events[-1].finished is True
  assert sa_events[-1].completed == sa_events[-1].total == 3

  lu_a = project_raw_sd_lineup(raw_a, side_a=sa, matcher=matcher)
  lu_b = project_raw_sd_lineup(raw_b, side_a=sa, matcher=matcher)

  single_events: list[PipelineProgressEvent] = []
  reconcile_two_sided_mapping(
    None,
    lu_a,
    catalog,
    cfg,
    side_a=sa,
    side_b=sb,
    matcher=matcher,
    on_progress=single_events.append,
  )
  assert single_events[0].stage == "match"
  assert single_events[0].completed == 0
  assert single_events[-1].finished is True
  assert single_events[-1].completed == single_events[-1].total == 2

  multi_events: list[PipelineProgressEvent] = []
  doc = reconcile_two_sided_mapping(
    None,
    [lu_a, lu_b],
    catalog,
    cfg,
    side_a=sa,
    side_b=sb,
    matcher=matcher,
    on_progress=multi_events.append,
  )
  assert multi_events[0].completed == 0
  assert multi_events[0].total == 3
  m_vals = [ev.completed for ev in multi_events if ev.completed is not None]
  assert m_vals == sorted(m_vals)
  assert multi_events[-1].finished is True
  assert multi_events[-1].completed == 3
  assert "3/3 matched" in multi_events[-1].detail

  # 3. Validation emits start, probing, OK/OK(lang)/FAIL results, & finishes.
  class _StubValidator(StreamValidator):
    async def probe_stream(
      self,
      stream: XtreamStream,
      client: aiohttp.ClientSession,
      *,
      allow_audio_only: bool = False,
    ) -> ProbeResult:
      _ = client, allow_audio_only
      if stream.stream_id == 101:
        pr = ProbeResult(
          stream_id=101,
          url="http://panel.example/101.ts",
          ok=True,
          audio_languages=["en"],
        )
      elif stream.stream_id == 102:
        pr = ProbeResult(
          stream_id=102, url="http://panel.example/102.ts", ok=False
        )
      else:
        pr = ProbeResult(
          stream_id=103,
          url="http://panel.example/103.ts",
          ok=True,
          audio_languages=["en"],
        )
      self._probe_cache[stream.stream_id] = pr
      return pr

  stub_val = _StubValidator(cfg)
  val_events: list[PipelineProgressEvent] = []
  done_calls: list[tuple[str, int, int]] = []
  await validate_mapping_candidates(
    doc,
    [lu_a, lu_b],
    cfg,
    validator=stub_val,
    on_progress=val_events.append,
    on_channel_done=lambda m, d, t: done_calls.append((m.channel.name, d, t)),
  )
  assert val_events[0].stage == "validate"
  assert val_events[0].completed == 0
  assert val_events[0].total == 3
  assert any("probing [" in ev.detail for ev in val_events)
  assert any("OK(lang)" in ev.detail for ev in val_events)
  assert any("FAIL" in ev.detail for ev in val_events)
  assert val_events[-1].finished is True
  assert val_events[-1].completed == 3
  assert len(done_calls) == 3

  # Empty validation batch (when fresh unchanged streams skip live probes)
  doc_all_valid = MappingDocument(
    channels={
      cid: doc.channels[cid]
      for cid in ("58592", "58646")
      if cid in doc.channels
    }
  )
  empty_events: list[PipelineProgressEvent] = []
  assert (
    await validate_mapping_candidates(
      doc_all_valid,
      [lu_a, lu_b],
      cfg,
      validator=stub_val,
      on_progress=empty_events.append,
    )
    == 0
  )
  assert len(empty_events) == 1
  assert empty_events[0].finished is True
  assert empty_events[0].total == 0


def test_cli_pipeline_progress_tty_non_tty_throttling_and_quiet() -> None:
  """Verify `_CliPipelineProgress` across non-TTY, TTY, and quiet modes."""
  import io

  from rich.console import Console

  from bellhop.cli_ui import _CliPipelineProgress, _format_duration
  from bellhop.pipeline.models import PipelineProgressEvent

  assert _format_duration(3665.0) == "1:01:05"

  class _FlushTrackingBuffer(io.StringIO):
    def __init__(self) -> None:
      super().__init__()
      self.flush_count = 0

    def flush(self) -> None:
      self.flush_count += 1
      super().flush()

  now = [100.0]

  def _fake_clock() -> float:
    return now[0]

  # Case A: Non-TTY log stream throttling, ETA, heartbeat, & immediate flush
  non_tty_buf = _FlushTrackingBuffer()
  non_tty_console = Console(
    file=non_tty_buf, width=120, force_terminal=False, color_system=None
  )
  with _CliPipelineProgress(
    non_tty_console, enabled=True, log_interval_sec=15.0, clock=_fake_clock
  ) as ui:
    assert ui.callback is not None
    # Start event always prints and flushes immediately
    ui.callback(
      PipelineProgressEvent(
        stage="validate",
        message="Validating streams",
        completed=0,
        total=100,
        detail="concurrency=1",
      )
    )
    flushes_after_start = non_tty_buf.flush_count
    assert flushes_after_start >= 1
    assert "0/100 (0%)" in non_tty_buf.getvalue()

    # Rapid updates inside 1s & <15s are throttled
    now[0] += 0.3
    ui.callback(
      PipelineProgressEvent(
        stage="validate",
        message="Validating streams",
        completed=10,
        total=100,
        detail="fast spike",
      )
    )
    assert non_tty_buf.flush_count == flushes_after_start

    # Heartbeat after 15.0s prints slow channel progress + ETA
    now[0] = 115.0
    ui.callback(
      PipelineProgressEvent(
        stage="validate",
        message="Validating streams",
        completed=2,
        total=100,
        detail="[1108] RDS OK",
      )
    )
    flushes_after_hb = non_tty_buf.flush_count
    assert flushes_after_hb > flushes_after_start
    assert "2/100 (2%, ETA 12:15)" in non_tty_buf.getvalue()

    # Milestone step (+10 and >=1s elapsed) triggers another line with ETA
    now[0] = 116.5
    ui.callback(
      PipelineProgressEvent(
        stage="validate",
        message="Validating streams",
        completed=12,
        total=100,
        detail="milestone",
      )
    )
    flushes_after_ms = non_tty_buf.flush_count
    assert flushes_after_ms > flushes_after_hb
    assert "12/100 (12%, ETA" in non_tty_buf.getvalue()

    # Final completion event always prints without ETA
    now[0] = 200.0
    ui.callback(
      PipelineProgressEvent(
        stage="validate",
        message="Validating streams",
        completed=100,
        total=100,
        detail="done",
        finished=True,
      )
    )
    flushes_after_done = non_tty_buf.flush_count
    assert flushes_after_done > flushes_after_ms
    last_line = non_tty_buf.getvalue().strip().splitlines()[-1]
    assert "100/100 (100%)" in last_line
    assert "ETA" not in last_line

    # Indeterminate task logs initial, detail change, and final 1/1 completion
    ui.callback(
      PipelineProgressEvent(
        stage="catalog",
        message="Fetching IPTV catalog",
        detail="player_api.php",
      )
    )
    flushes_cat_1 = non_tty_buf.flush_count
    assert flushes_cat_1 > flushes_after_done
    ui.callback(
      PipelineProgressEvent(
        stage="catalog",
        message="Fetching IPTV catalog",
        detail="player_api.php",
      )
    )
    assert non_tty_buf.flush_count == flushes_cat_1
    ui.callback(
      PipelineProgressEvent(
        stage="catalog",
        message="Fetching IPTV catalog",
        detail="receiving JSON",
      )
    )
    flushes_cat_2 = non_tty_buf.flush_count
    assert flushes_cat_2 > flushes_cat_1
    ui.callback(
      PipelineProgressEvent(
        stage="catalog",
        message="Fetching IPTV catalog",
        completed=1,
        total=1,
        detail="100 streams (live)",
        finished=True,
      )
    )
    assert non_tty_buf.flush_count > flushes_cat_2

  # Case B: Interactive TTY Rich Progress (bracket escaping, indeterminate, 0/0)
  tty_buf = io.StringIO()
  tty_console = Console(
    file=tty_buf, width=100, force_terminal=True, color_system=None
  )
  with _CliPipelineProgress(tty_console, enabled=True, clock=_fake_clock) as ui:
    assert ui.callback is not None
    ui.callback(
      PipelineProgressEvent(
        stage="catalog",
        message="Fetching IPTV catalog",
        detail="[CHARTER] downloading",
      )
    )
    ui.callback(
      PipelineProgressEvent(
        stage="catalog",
        message="Fetching IPTV catalog",
        detail="done",
        finished=True,
      )
    )
    ui.callback(
      PipelineProgressEvent(
        stage="validate",
        message="Validating streams",
        completed=0,
        total=0,
        detail="all channels already validated",
        finished=True,
      )
    )
    ui.callback(
      PipelineProgressEvent(
        stage="match",
        message="Matching channels",
        completed=0,
        total=5,
        detail="[1108] RDS",
      )
    )
    ui.callback(
      PipelineProgressEvent(
        stage="match",
        message="Matching channels",
        completed=5,
        total=5,
        detail="5/5 matched",
        finished=True,
      )
    )
  tty_out = tty_buf.getvalue()
  assert "Catalog" in tty_out
  assert "Match" in tty_out

  # Case C: Quiet mode (`enabled=False`) is a complete no-op
  quiet_buf = _FlushTrackingBuffer()
  quiet_console = Console(
    file=quiet_buf, width=100, force_terminal=False, color_system=None
  )
  with _CliPipelineProgress(quiet_console, enabled=False) as quiet_ui:
    assert quiet_ui.callback is None
  assert quiet_buf.getvalue() == ""
  assert quiet_buf.flush_count == 0


def test_cli_version_flag(
  monkeypatch: pytest.MonkeyPatch,
  capsys: pytest.CaptureFixture[str],
) -> None:
  from bellhop import __version__

  monkeypatch.delenv("BELLHOP_BUILD_REVISION", raising=False)
  for flag in ("--version", "-V"):
    with pytest.raises(SystemExit) as exc_info:
      cli_main([flag])
    assert exc_info.value.code == 0
    assert capsys.readouterr().out.strip() == f"bellhop {__version__}"

  monkeypatch.setenv(
    "BELLHOP_BUILD_REVISION", "0123456789abcdef0123456789abcdef01234567"
  )
  with pytest.raises(SystemExit) as exc_info:
    cli_main(["--version"])
  assert exc_info.value.code == 0
  assert capsys.readouterr().out.strip() == f"bellhop {__version__} (0123456)"

  monkeypatch.setenv(
    "BELLHOP_BUILD_REVISION",
    "0123456789abcdef0123456789abcdef01234567-dirty",
  )
  with pytest.raises(SystemExit) as exc_info:
    cli_main(["-V"])
  assert exc_info.value.code == 0
  assert (
    capsys.readouterr().out.strip() == f"bellhop {__version__} (0123456-dirty)"
  )


def test_cli_exits_with_config_error_on_public_host_scheme(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  import io

  from rich.console import Console

  from bellhop import cli

  creds_path = tmp_path / "credentials.yaml"
  creds_path.write_text(
    f"""\
accounts:
  admin:
    email: "admin@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    upstream_username: "u"
    upstream_password: "p"
""",
    encoding="utf-8",
  )
  bad_cfg = tmp_path / "config.yaml"
  bad_cfg.write_text(
    """\
credentials_file: "credentials.yaml"
xtream_server:
  public_host: "https://tv.example.com"
  server_protocol: "https"
""",
    encoding="utf-8",
  )
  buf = io.StringIO()
  monkeypatch.setattr(
    cli, "console", Console(file=buf, width=200, force_terminal=False)
  )
  rc = cli_main(["serve", "-c", str(bad_cfg)])
  assert rc == 2
  out = buf.getvalue()
  assert "Configuration Error:" in out
  assert "public_host" in out
  assert "server_protocol" in out


def test_cli_multi_lineup_panels_include_logos_and_ipc_ack(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  """Verify multi-lineup CLI panels include logo stats and IPC reload ACK."""
  import io

  from rich.console import Console

  from bellhop import cli
  from bellhop.common.ipc import IpcReloadAck
  from bellhop.logos import LogoSyncStats
  from bellhop.pipeline.catalog_fetcher import CatalogDiff, CatalogFetchResult
  from bellhop.pipeline.lineup_loader import CableLineup, RawSdLineup
  from bellhop.pipeline.lineup_retriever import (
    GracenoteLineupId,
    LineupDiff,
    LineupRetrievalResult,
  )
  from bellhop.pipeline.mapping_state import MappingDocument
  from bellhop.pipeline.models import (
    LineupChannel,
    MappedChannel,
    MatchCandidate,
    XtreamStream,
  )
  from bellhop.pipeline.runner import LineupRunItem, PipelineRunResult
  from bellhop.pipeline.xtream_exporter import XtreamExportResult
  from bellhop.xtream.client import XtreamAccountInfo, XtreamCatalog

  creds_path = tmp_path / "credentials.yaml"
  creds_path.write_text(
    f"""\
accounts:
  admin:
    email: "admin@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    upstream_username: "u"
    upstream_password: "p"
""",
    encoding="utf-8",
  )
  cfg_path = tmp_path / "config.yaml"
  cfg_path.write_text(
    """\
credentials_file: "credentials.yaml"
pipeline:
  default_lineup: "lu_a"
  lineups:
    lu_a:
      label: "Lineup A"
      lineup_id: "CAN-0000001-X"
    lu_b:
      label: "Lineup B"
      lineup_id: "USA-NY10001-X"
""",
    encoding="utf-8",
  )
  cfg = load_config(cfg_path, persist_credential_updates=False)
  ch_a = LineupChannel(chno=1108, name="RDS", group="Sports", channel_id="101")
  ch_b = LineupChannel(chno=206, name="ESPN", group="Sports", channel_id="202")
  lu_a = CableLineup(
    lineup_id="CAN-0000001-X",
    provider="Cable A",
    market="MTL",
    postal_prefix="H3B",
    channels=[ch_a],
  )
  lu_b = CableLineup(
    lineup_id="USA-NY10001-X",
    provider="Cable B",
    market="NYC",
    postal_prefix="10001",
    channels=[ch_b],
  )
  cand = MatchCandidate(
    stream=XtreamStream(
      stream_id=10, name="RDS HD", direct_source="http://u/10.ts"
    ),
    score=95.0,
  )
  doc = MappingDocument(lineup_id="CAN-0000001-X")
  cat_res = CatalogFetchResult(
    catalog=XtreamCatalog(
      account=XtreamAccountInfo(username="u"),
      categories={"1": "Sports"},
      streams=[cand.stream],
    ),
    from_cache=True,
    age_hours=1.0,
    diff=CatalogDiff(),
    snapshot_path=tmp_path / "cat.json",
  )
  items = {
    "lu_a": LineupRunItem(
      key="lu_a",
      label="Lineup A",
      lineup_result=LineupRetrievalResult(
        lineup_id=GracenoteLineupId.parse("CAN-0000001-X"),
        raw_lineup=RawSdLineup(
          lineup_id="CAN-0000001-X",
          provider="Cable A",
          market="MTL",
          postal_prefix="H3B",
          retrieved_at="2026-01-01T00:00:00Z",
          raw_payload={},
        ),
        lineup=lu_a,
        snapshot_path=tmp_path / "a.json",
        from_cache=True,
        age_days=0.0,
        diff=LineupDiff(),
      ),
      lineup=lu_a,
      mapping_doc=doc,
      mappings=[MappedChannel(channel=ch_a, candidates=[cand], selected=cand)],
      report_path=tmp_path / "rep_a.json",
      xtream_result=XtreamExportResult(
        bundle_path=tmp_path / "xt_a" / "bellhop_xtream_playlist.json",
        live_streams_path=tmp_path / "xt_a" / "get_live_streams.json",
        live_categories_path=tmp_path / "xt_a" / "get_live_categories.json",
        emitted_streams=1,
        emitted_categories=1,
        channels_with_official_logo=1,
        channels_with_guide_id=1,
      ),
    ),
    "lu_b": LineupRunItem(
      key="lu_b",
      label="Lineup B",
      lineup_result=LineupRetrievalResult(
        lineup_id=GracenoteLineupId.parse("USA-NY10001-X"),
        raw_lineup=RawSdLineup(
          lineup_id="USA-NY10001-X",
          provider="Cable B",
          market="NYC",
          postal_prefix="10001",
          retrieved_at="2026-01-01T00:00:00Z",
          raw_payload={},
        ),
        lineup=lu_b,
        snapshot_path=tmp_path / "b.json",
        from_cache=True,
        age_days=0.0,
        diff=LineupDiff(),
      ),
      lineup=lu_b,
      mapping_doc=doc,
      mappings=[MappedChannel(channel=ch_b, candidates=[cand], selected=cand)],
      report_path=tmp_path / "rep_b.json",
      xtream_result=XtreamExportResult(
        bundle_path=tmp_path / "xt_b" / "bellhop_xtream_playlist.json",
        live_streams_path=tmp_path / "xt_b" / "get_live_streams.json",
        live_categories_path=tmp_path / "xt_b" / "get_live_categories.json",
        emitted_streams=1,
        emitted_categories=1,
        channels_with_official_logo=1,
        channels_with_guide_id=1,
      ),
    ),
  }
  run_res = PipelineRunResult(
    started_at="2026-01-01T00:00:00Z",
    finished_at="2026-01-01T00:00:01Z",
    duration_sec=1.0,
    dry_run=False,
    executed_phases=["lineup", "catalog", "match", "validate", "export"],
    skipped_phases=[],
    catalog_result=cat_res,
    mapping_doc=doc,
    mapping_path=tmp_path / "map.json",
    mapping_saved=True,
    logo_sync_stats=LogoSyncStats(
      stations_total=2, stations_with_local_logo=2, downloaded=2
    ),
    ipc_reload_ack=IpcReloadAck(
      reloaded_lineups=("lu_a", "lu_b"),
      epg_programs=10,
      epg_active_programs=5,
      lineup_updated_at=1.0,
    ),
    lineup_runs=items,
  )

  from bellhop.cli_ui import print_global_run_panels, print_lineup_run_panels

  buf = io.StringIO()
  out_console = Console(file=buf, width=140, force_terminal=False)
  monkeypatch.setattr(cli, "console", out_console)
  print_global_run_panels(out_console, run_res, cfg, reprobe_all=False)
  for idx, item in enumerate(items.values()):
    print_lineup_run_panels(
      out_console,
      item,
      cfg.for_lineup(item.key),
      run_res,
      is_last=(idx == 1),
    )
  rendered = buf.getvalue()
  assert "Catalog" in rendered
  assert "Cable A" in rendered
  assert "Cable B" in rendered
  assert "dl=2" in rendered
  assert "Acknowledged" in rendered


@pytest.mark.asyncio
async def test_phase_export_preserves_cached_catalog_account_and_cli_expiry(
  tmp_path: Path,
) -> None:
  """Verify `--phase export` preserves cached catalog account & CLI expiry."""
  import io

  from rich.console import Console

  from bellhop.cli_ui import print_catalog_panel
  from bellhop.pipeline.catalog_fetcher import (
    CatalogDiff,
    CatalogFetchResult,
    load_cached_catalog_account,
  )
  from bellhop.xtream.client import XtreamAccountInfo, XtreamCatalog
  from tests.fake_xtream_server import FakeStreamDef, FakeXtreamServer

  upstream = FakeXtreamServer(
    username="alice",
    password="secret",
    exp_date="1798066800",
    max_connections=3,
    categories=[{"category_id": "1", "category_name": "CA", "parent_id": 0}],
    streams=[FakeStreamDef(stream_id=101, name="YTV HD", category_id="1")],
  )
  await upstream.start()
  stopped = False
  try:
    state_dir = tmp_path / "state"
    xt_dir = tmp_path / "output" / "xtream"
    write_mock_sd_snapshot(
      state_dir,
      make_mock_sd_lineup_payload(
        lineup_id="CAN-0000001-X",
        provider="Sample Fiber TV",
        market="Montréal, QC",
        postal_prefix="H3B",
        stations=[
          {
            "stationID": "10552",
            "name": "YTV",
            "callsign": "YTV",
            "broadcastLanguage": ["en"],
          }
        ],
        channel_map=[{"stationID": "10552", "channel": "552"}],
      ),
    )
    creds_path = tmp_path / "credentials.yaml"
    creds_path.write_text(
      f"""\
accounts:
  alice:
    email: "alice@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    xtream_username: "alicex01"
    xtream_password: "alicep01"
    upstream_username: "alice"
    upstream_password: "secret"
""",
      encoding="utf-8",
    )
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
      f"""\
credentials_file: "{creds_path}"
paths:
  state_dir: "{state_dir}"
  cache_dir: "{tmp_path / "cache"}"
  report_path: "{tmp_path / "output" / "report.json"}"
  xtream_output_dir: "{xt_dir}"
upstream_xtream:
  server_url: "{upstream.base_url}"
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
  validation:
    enabled: false
  logos:
    enabled: false
  epg:
    verify: false
""",
      encoding="utf-8",
    )
    cfg = load_config(cfg_path)
    await PipelineRunner(cfg).run(PipelineRunOptions(skip_phases=["validate"]))

    await upstream.stop()
    stopped = True

    export_res = await PipelineRunner(cfg).run(
      PipelineRunOptions(phases=["export"])
    )
    assert export_res.executed_phases == ["export"]
    cached_acc = load_cached_catalog_account(cfg)
    assert cached_acc is not None
    assert cached_acc.exp_date == "1798066800"
    assert cached_acc.max_connections == 3

    bundle = json.loads(
      (xt_dir / "bellhop_xtream_playlist.json").read_text(encoding="utf-8")
    )
    assert bundle["user_info"]["exp_date"] == "1798066800"
    assert bundle["user_info"]["max_connections"] == "3"
    assert bundle["user_info"]["username"] == "alice"

    buf_exp = io.StringIO()
    con_exp = Console(file=buf_exp, width=140, force_terminal=False)
    print_catalog_panel(
      con_exp,
      CatalogFetchResult(
        catalog=XtreamCatalog(
          account=XtreamAccountInfo(username="alice", exp_date="1798066800"),
          categories={"1": "CA"},
          streams=[],
        ),
        from_cache=True,
        age_hours=1.0,
        diff=CatalogDiff(),
        snapshot_path=cfg.catalog_snapshot_path(),
      ),
      cfg,
      dry_run=False,
    )
    out_exp = buf_exp.getvalue()
    assert "Expires:" in out_exp
    assert "2026-12-23 23:00 UTC" in out_exp

    buf_none = io.StringIO()
    con_none = Console(file=buf_none, width=140, force_terminal=False)
    print_catalog_panel(
      con_none,
      CatalogFetchResult(
        catalog=XtreamCatalog(
          account=XtreamAccountInfo(username="alice", exp_date=None),
          categories={"1": "CA"},
          streams=[],
        ),
        from_cache=True,
        age_hours=1.0,
        diff=CatalogDiff(),
        snapshot_path=cfg.catalog_snapshot_path(),
      ),
      cfg,
      dry_run=False,
    )
    assert "Unlimited / None" in buf_none.getvalue()
  finally:
    if not stopped:
      await upstream.stop()


@pytest.mark.asyncio
async def test_targeted_failover_reprobe_and_cli_mutual_exclusion(
  tmp_path: Path,
) -> None:
  """Cover failover/reprobe modes, last_run preservation, and CLI flags."""
  import aiohttp

  from bellhop.cli import _execute_cli_run, build_parser
  from bellhop.pipeline.mapping_state import (
    CandidateRecord,
    ChannelMappingSlot,
    MappingDocument,
    load_mapping_document,
    load_stream_probe_cache,
    save_mapping_document,
    save_stream_probe_cache,
  )
  from bellhop.pipeline.models import ProbeResult, XtreamStream
  from bellhop.pipeline.validator import StreamValidator
  from tests.conftest import TEST_PASSWORD_HASH

  state_dir = tmp_path / "state"
  xt_dir = tmp_path / "output" / "xtream"
  state_dir.mkdir(parents=True)
  xt_dir.mkdir(parents=True)
  creds_path = tmp_path / "credentials.yaml"
  creds_path.write_text(
    f"""\
accounts:
  alice:
    email: "alice@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    upstream_username: "u"
    upstream_password: "p"
    pipeline: true
""",
    encoding="utf-8",
  )
  cfg_path = tmp_path / "config.yaml"
  cfg_path.write_text(
    f"""\
credentials_file: "{creds_path}"
paths:
  state_dir: "{state_dir}"
  cache_dir: "{tmp_path / "cache"}"
  report_path: "{tmp_path / "output" / "report.json"}"
  xtream_output_dir: "{xt_dir}"
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
  validation:
    enabled: false
  logos:
    enabled: false
  epg:
    verify: false
""",
    encoding="utf-8",
  )
  cfg = load_config(cfg_path)
  sentinel_last_run = {"status": "ok", "trigger": "scheduled", "marker": "keep"}
  cfg.last_run_path().write_text(
    json.dumps(sentinel_last_run), encoding="utf-8"
  )

  # Seed mapping with 1 station (100 primary valid, 101 backup invalid).
  cand100 = CandidateRecord(
    stream_id=100,
    name="EXCH Primary",
    category_name="CA",
    direct_source="http://panel.example/100.ts",
    url_fingerprint="http://panel.example/100.ts",
    quality_tier="hd",
    score=100.0,
    validation_status="valid",
  )
  cand101 = CandidateRecord(
    stream_id=101,
    name="EXCH Backup",
    category_name="CA",
    direct_source="http://panel.example/101.ts",
    url_fingerprint="http://panel.example/101.ts",
    quality_tier="hd",
    score=90.0,
    validation_status="invalid",
  )
  slot = ChannelMappingSlot(
    chno=501,
    name="Example Channel",
    group="General",
    language="en",
    gracenote_station_id="500001",
    preferred_stream_id=100,
    preferred_source="validated",
    change_status="unchanged",
    candidates=[cand100, cand101],
  )
  doc = MappingDocument(
    lineup_id="CAN-0000001-X",
    channels={slot.channel_id: slot},
  )
  doc.last_summary.unchanged_slots = 1
  save_mapping_document(doc, cfg.mapping_path_for())
  probes_path = cfg.resolve_path(cfg.stream_probes_path())
  save_stream_probe_cache(
    {
      100: ProbeResult(
        stream_id=100,
        url="http://panel.example/100.ts",
        ok=True,
        stream_fingerprint=cand100.stream_fingerprint(),
        checked_at="2026-12-18T00:00:00+00:00",
      ),
      101: ProbeResult(
        stream_id=101,
        url="http://panel.example/101.ts",
        ok=False,
        error="HTTP 503",
        stream_fingerprint=cand101.stream_fingerprint(),
        checked_at="2026-12-18T00:00:00+00:00",
      ),
    },
    probes_path,
  )

  # 1. Failover promotes live backup 101, clears stale ok=False on 101,
  #    marks 100 failed, and leaves state/last_run.json untouched.
  fo_json = tmp_path / "fo.json"
  await PipelineRunner(cfg).run(
    PipelineRunOptions(
      failover_channel_id=slot.channel_id,
      failover_failed_sids=(100,),
      failover_active_sid=101,
      result_json_path=fo_json,
      notify_serve=False,
    )
  )
  fo_data = json.loads(fo_json.read_text(encoding="utf-8"))
  assert fo_data["ok"] is True
  assert fo_data["previous_stream_id"] == 100
  assert fo_data["selected_stream_id"] == 101
  assert fo_data["channel_offline"] is False
  assert fo_data["changed"] is True
  updated_doc = load_mapping_document(cfg.mapping_path_for())
  updated_slot = updated_doc.channels[slot.channel_id]
  assert updated_slot.preferred_stream_id == 101
  assert updated_doc.last_summary.unchanged_slots == 1
  updated_probes = load_stream_probe_cache(probes_path)
  assert updated_probes[100].ok is False
  assert "offline placeholder" in (updated_probes[100].error or "").lower()
  assert 101 not in updated_probes
  assert (
    json.loads(cfg.last_run_path().read_text(encoding="utf-8"))
    == sentinel_last_run
  )

  # 2. All-offline failover demotes slot to None & reports channel_offline=True.
  fo_off_json = tmp_path / "fo_off.json"
  await PipelineRunner(cfg).run(
    PipelineRunOptions(
      failover_channel_id=slot.channel_id,
      failover_failed_sids=(101,),
      result_json_path=fo_off_json,
      notify_serve=False,
    )
  )
  fo_off = json.loads(fo_off_json.read_text(encoding="utf-8"))
  assert fo_off["channel_offline"] is True
  assert fo_off["selected_stream_id"] is None

  # 3. Single-channel rescan ignores min/max age and probes both 100 and 101.
  probed_seen: list[int] = []

  class _RescanValidator(StreamValidator):
    async def probe_stream(
      self,
      stream: XtreamStream,
      client: aiohttp.ClientSession,
      *,
      allow_audio_only: bool = False,
    ) -> ProbeResult:
      _ = client, allow_audio_only
      probed_seen.append(stream.stream_id)
      ok = stream.stream_id == 101
      pr = ProbeResult(
        stream_id=stream.stream_id,
        url=stream.direct_source,
        ok=ok,
        error=None if ok else "HTTP 503",
        audio_languages=["en"] if ok else [],
      )
      self._probe_cache[stream.stream_id] = pr
      return pr

  rescan_json = tmp_path / "rescan.json"
  await PipelineRunner(cfg, validator=_RescanValidator(cfg)).run(
    PipelineRunOptions(
      reprobe_channel_id=slot.channel_id,
      result_json_path=rescan_json,
      notify_serve=False,
    )
  )
  assert sorted(probed_seen) == [100, 101]
  rescan_data = json.loads(rescan_json.read_text(encoding="utf-8"))
  assert rescan_data["ok"] is True
  assert rescan_data["status"] == "active"
  assert rescan_data["probed_streams"] == 2
  assert rescan_data["probed_ok"] == 1
  assert rescan_data["probed_failed"] == 1
  assert rescan_data["selected_stream_id"] == 101
  assert (
    json.loads(cfg.last_run_path().read_text(encoding="utf-8"))
    == sentinel_last_run
  )

  # 4. CLI mutual exclusion rejects invalid flag combinations.
  parser = build_parser()
  for bad_argv in (
    [
      "run",
      "-c",
      str(cfg_path),
      "--reprobe-channel",
      "500001",
      "--reprobe-all",
    ],
    [
      "run",
      "-c",
      str(cfg_path),
      "--reprobe-channel",
      "500001",
      "--failover-channel",
      "500001",
    ],
    [
      "run",
      "-c",
      str(cfg_path),
      "--failover-channel",
      "500001",
      "--reset-mapping",
    ],
    [
      "run",
      "-c",
      str(cfg_path),
      "--failover-channel",
      "500001",
      "--failed-sids",
      "abc",
    ],
    [
      "run",
      "-c",
      str(cfg_path),
      "--reprobe-channel",
      "500001",
      "--phase",
      "export",
    ],
    [
      "run",
      "-c",
      str(cfg_path),
      "--reprobe-channel",
      "500001",
      "--skip",
      "validate",
    ],
    [
      "run",
      "-c",
      str(cfg_path),
      "--failover-channel",
      "500001",
      "--force-refresh",
    ],
    [
      "run",
      "-c",
      str(cfg_path),
      "--failover-channel",
      "500001",
      "--validate",
    ],
  ):
    with pytest.raises(PipelineConfigError):
      await _execute_cli_run(parser.parse_args(bad_argv))


@pytest.mark.asyncio
async def test_targeted_fast_export_logos_dry_run_preflight_and_edge_cases(
  tmp_path: Path,
) -> None:
  """Cover targeted fast-export logo preservation, dry-run, teardown & busy."""
  import io
  import time

  import aiohttp
  from PIL import Image

  from bellhop.common.tuner_usage import TunerUsageTracker, UpstreamTunerInfo
  from bellhop.logos import LogoCacheService, LogoCandidate, LogoSyncConfig
  from bellhop.logos.inspect import normalize_and_inspect_image
  from bellhop.logos.models import CachedAssetEntry
  from bellhop.pipeline.lineup_loader import CableLineup, RawSdLineup
  from bellhop.pipeline.lineup_retriever import (
    GracenoteLineupId,
    save_projected_lineup_to_snapshot,
    snapshot_path_for,
  )
  from bellhop.pipeline.mapping_state import (
    CandidateRecord,
    ChannelMappingSlot,
    MappingDocument,
    save_mapping_document,
    save_stream_probe_cache,
    sync_slots_for_streams,
  )
  from bellhop.pipeline.models import LineupChannel, ProbeResult, XtreamStream
  from bellhop.pipeline.validator import StreamValidator

  # 1. LogoCacheService with allow_network=False preserves synthesized variant
  #    while performing zero network fetches.
  logo_dir = tmp_path / "logo_unit"
  white_buf = io.BytesIO()
  white_img = Image.new("RGBA", (32, 32), (0, 0, 0, 0))
  for x in range(8, 24):
    for y in range(8, 24):
      white_img.putpixel((x, y), (255, 255, 255, 255))
  white_img.save(white_buf, format="PNG")
  white_png = white_buf.getvalue()
  norm_png, metrics = normalize_and_inspect_image(white_png, max_dim=512)
  logo_url = "https://logos.example/white.png"
  logo_svc = LogoCacheService(
    logo_dir,
    config=LogoSyncConfig(enabled=True, refresh_days=30.0),
  )
  entries = logo_svc._load_index()
  asset_hash = logo_svc._store_asset_bytes(norm_png)
  entries[logo_url] = CachedAssetEntry(
    url=logo_url,
    status="ok",
    asset_hash=asset_hash,
    metrics=metrics,
    fetched_at=time.time(),
  )
  logo_svc._save_index(entries)

  def _no_network(
    *,
    timeout: aiohttp.ClientTimeout,
    headers: object = None,
  ) -> aiohttp.ClientSession:
    _ = timeout, headers
    raise AssertionError(
      "network must not be accessed when allow_network=False"
    )

  offline_svc = LogoCacheService(
    logo_dir,
    config=LogoSyncConfig(enabled=True, refresh_days=30.0),
    session_factory=_no_network,
  )
  pairs, lstats = await offline_svc.sync_stations(
    {
      "500001": [
        LogoCandidate(
          url=logo_url,
          source="sd",
          sd_category="white",
          width_hint=32,
          height_hint=32,
        )
      ]
    },
    dry_run=False,
    allow_network=False,
    prune=False,
  )
  assert lstats.synthesized_variants == 1
  assert pairs["500001"].dark_url.startswith("/logos/")
  assert pairs["500001"].light_url.startswith("/logos/")
  assert pairs["500001"].dark_url != pairs["500001"].light_url

  # 2. Runner setup with cached v2 projected lineup snapshot for fast export.
  state_dir = tmp_path / "state"
  cache_dir = tmp_path / "cache"
  xt_dir = tmp_path / "output" / "xtream"
  state_dir.mkdir(parents=True)
  cache_dir.mkdir(parents=True)
  xt_dir.mkdir(parents=True)
  creds_path = tmp_path / "credentials.yaml"
  creds_path.write_text(
    f"""\
accounts:
  alice:
    email: "alice@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    upstream_username: "u"
    upstream_password: "p"
    pipeline: true
""",
    encoding="utf-8",
  )
  cfg_path = tmp_path / "config.yaml"
  cfg_path.write_text(
    f"""\
credentials_file: "{creds_path}"
paths:
  state_dir: "{state_dir}"
  cache_dir: "{cache_dir}"
  report_path: "{tmp_path / "output" / "report.json"}"
  xtream_output_dir: "{xt_dir}"
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
  validation:
    enabled: false
  logos:
    enabled: false
  epg:
    verify: false
""",
    encoding="utf-8",
  )
  cfg = load_config(cfg_path)
  runner = PipelineRunner(cfg)

  # Missing mapping file -> not_found JSON.
  missing_json = tmp_path / "missing.json"
  miss_res = await runner.run(
    PipelineRunOptions(
      reprobe_channel_id="500001",
      result_json_path=missing_json,
      notify_serve=False,
    )
  )
  assert miss_res.executed_phases == []
  assert (
    json.loads(missing_json.read_text(encoding="utf-8"))["status"]
    == "not_found"
  )

  # Seed v2 projected lineup snapshot.
  ch = LineupChannel(
    chno=501,
    name="Example Channel",
    group="General",
    language="en",
    gracenote_station_id="500001",
    callsign="EXCH",
  )
  proj = CableLineup(
    provider="Test",
    market="Test",
    postal_prefix="A1A",
    lineup_id="CAN-0000001-X",
    channels=[ch],
  )
  raw_sd = RawSdLineup(
    lineup_id="CAN-0000001-X",
    provider="Test",
    market="Test",
    postal_prefix="A1A",
    retrieved_at="2026-12-18T00:00:00+00:00",
    raw_payload={
      "metadata": {"lineup": "CAN-0000001-X"},
      "map": [{"stationID": "500001", "channel": "501"}],
      "stations": [
        {"stationID": "500001", "name": "Example Channel", "callsign": "EXCH"}
      ],
    },
  )
  save_projected_lineup_to_snapshot(
    snapshot_path_for(state_dir, GracenoteLineupId.parse("CAN-0000001-X")),
    raw_sd,
    proj,
    "digest-1",
    saved_timestamp=time.time(),
  )

  # Seed mapping with one station having candidates + one with zero candidates.
  c1 = CandidateRecord(
    stream_id=100,
    name="EXCH Primary",
    category_name="CA",
    direct_source="http://panel.example/100.ts",
    url_fingerprint="http://panel.example/100.ts",
    quality_tier="hd",
    score=100.0,
    validation_status="valid",
  )
  c2 = CandidateRecord(
    stream_id=101,
    name="EXCH Backup",
    category_name="CA",
    direct_source="http://panel.example/101.ts",
    url_fingerprint="http://panel.example/101.ts",
    quality_tier="hd",
    score=90.0,
    validation_status="valid",
  )
  slot = ChannelMappingSlot(
    chno=501,
    name="Example Channel",
    group="General",
    language="en",
    gracenote_station_id="500001",
    preferred_stream_id=100,
    preferred_source="validated",
    change_status="unchanged",
    candidates=[c1, c2],
  )
  empty_slot = ChannelMappingSlot(
    chno=502,
    name="Empty Channel",
    group="General",
    language="en",
    gracenote_station_id="500002",
    preferred_stream_id=None,
    preferred_source="unmatched",
    change_status="unmatched",
    candidates=[],
  )
  doc = MappingDocument(
    lineup_id="CAN-0000001-X",
    channels={slot.channel_id: slot, empty_slot.channel_id: empty_slot},
  )
  save_mapping_document(doc, cfg.mapping_path_for())
  save_stream_probe_cache({}, cfg.resolve_path(cfg.stream_probes_path()))

  # Unknown channel_id -> not_found.
  unk_json = tmp_path / "unk.json"
  await runner.run(
    PipelineRunOptions(
      reprobe_channel_id="999999",
      result_json_path=unk_json,
      notify_serve=False,
    )
  )
  assert (
    json.loads(unk_json.read_text(encoding="utf-8"))["status"] == "not_found"
  )

  # Empty candidates -> unchanged.
  empty_json = tmp_path / "empty.json"
  await runner.run(
    PipelineRunOptions(
      reprobe_channel_id="500002",
      result_json_path=empty_json,
      notify_serve=False,
    )
  )
  assert (
    json.loads(empty_json.read_text(encoding="utf-8"))["status"] == "unchanged"
  )

  # Fallback validity change detected by sync_slots_for_streams.
  changed_cids = sync_slots_for_streams(
    doc,
    [proj],
    {
      101: ProbeResult(
        stream_id=101,
        url=c2.direct_source,
        ok=False,
        error="HTTP 503",
        stream_fingerprint=c2.stream_fingerprint(),
      )
    },
    target_sids={101},
    newly_probed_sids={101},
  )
  assert slot.channel_id in changed_cids

  # Reprobe --dry-run executes zero probes and writes nothing.
  probed_dry: list[int] = []

  class _FailIfProbedValidator(StreamValidator):
    async def probe_stream(
      self,
      stream: XtreamStream,
      client: aiohttp.ClientSession,
      *,
      allow_audio_only: bool = False,
    ) -> ProbeResult:
      _ = client, allow_audio_only
      probed_dry.append(stream.stream_id)
      raise AssertionError("dry-run must not probe streams")

  dry_json = tmp_path / "dry.json"
  dry_res = await PipelineRunner(
    cfg, validator=_FailIfProbedValidator(cfg)
  ).run(
    PipelineRunOptions(
      reprobe_channel_id="500001",
      dry_run=True,
      result_json_path=dry_json,
      notify_serve=False,
    )
  )
  assert probed_dry == []
  assert dry_res.mapping_saved is False
  assert (
    json.loads(dry_json.read_text(encoding="utf-8"))["status"] == "unchanged"
  )

  # 3. _preflight_validation_tuner teardown-wait polling + N=2 baseline math.
  calls = 0

  async def _releasing_fetcher(_srv: str, _acct: object) -> UpstreamTunerInfo:
    nonlocal calls
    calls += 1
    # 1: baseline 0; 2: settled 1; 3: preflight still 1; 4: cleared 0.
    active = 1 if calls in {2, 3} else 0
    return UpstreamTunerInfo(
      status="Active",
      exp_date="4102444800",
      is_trial=False,
      active_connections=active,
      max_connections=1,
      fetched_at=time.time(),
    )

  tracker = TunerUsageTracker(
    tmp_path / "tuner_teardown.json", upstream_fetcher=_releasing_fetcher
  )
  try:
    pipe_acct = cfg.pipeline_account
    assert pipe_acct is not None
    # Transition 0 -> 1 -> release so claim settles & sets pending teardown.
    await tracker.get_usage(
      "http://panel.example", pipe_acct, purpose="status", force_refresh=True
    )
    tracker.record_web_relay(
      "http://panel.example", pipe_acct, session_token="c1"
    )
    await tracker.get_usage(
      "http://panel.example", pipe_acct, purpose="status", force_refresh=True
    )
    tracker.release_web_relay(
      "http://panel.example", pipe_acct, session_token="c1"
    )
    now_clock = [0.0]
    sleeps: list[float] = []

    async def _fake_sleep(sec: float) -> None:
      sleeps.append(sec)
      now_clock[0] += sec

    val_sess = await runner._preflight_validation_tuner(
      account=None,
      tuner_server_url="http://panel.example",
      live_xtream=True,
      active_tracker=tracker,
      wait_for_teardown=True,
      teardown_wait_sec=10.0,
      sleep_fn=_fake_sleep,
      clock_fn=lambda: now_clock[0],
    )
    assert val_sess.skip_reason is None
    assert val_sess.account_inactive is False
    assert val_sess.allowed_concurrency == 1
    assert len(sleeps) == 1
  finally:
    await tracker.close()

  # N=2 account with upstream_external_active=1 and pending_teardown_slots=1 ->
  # baseline_external must subtract pending_teardown_slots (0, not 1).
  n2_calls = 0

  async def _n2_fetcher(_srv: str, _acct: object) -> UpstreamTunerInfo:
    nonlocal n2_calls
    n2_calls += 1
    return UpstreamTunerInfo(
      status="Active",
      exp_date="4102444800",
      is_trial=False,
      active_connections=0 if n2_calls == 1 else 1,
      max_connections=2,
      fetched_at=time.time(),
    )

  n2_tracker = TunerUsageTracker(
    tmp_path / "tuner_n2.json", upstream_fetcher=_n2_fetcher
  )
  try:
    await n2_tracker.get_usage(
      "http://panel.example", pipe_acct, purpose="status", force_refresh=True
    )
    n2_tracker.record_web_relay(
      "http://panel.example", pipe_acct, session_token="c2"
    )
    await n2_tracker.get_usage(
      "http://panel.example", pipe_acct, purpose="status", force_refresh=True
    )
    n2_tracker.release_web_relay(
      "http://panel.example", pipe_acct, session_token="c2"
    )
    val_sess2 = await runner._preflight_validation_tuner(
      account=None,
      tuner_server_url="http://panel.example",
      live_xtream=True,
      active_tracker=n2_tracker,
      wait_for_teardown=False,
    )
    assert val_sess2.skip_reason is None
    assert val_sess2.allowed_concurrency == 1
    assert val_sess2.baseline_external == 0
  finally:
    await n2_tracker.close()

  # 4. Mid-run aborted_by_tuner_busy: 0 probes -> busy; partial -> early stop.
  class _BusyValidator(StreamValidator):
    def __init__(self, partial: bool) -> None:
      super().__init__(cfg)
      self._partial = partial

    async def validate_streams(
      self, tasks: object, **_kwargs: object
    ) -> dict[int, ProbeResult]:
      _ = tasks
      self.preempted_reason = "viewer took tuner"
      if not self._partial:
        return {}
      return {
        100: ProbeResult(
          stream_id=100,
          url="http://panel.example/100.ts",
          ok=False,
          error="HTTP 503",
          stream_fingerprint=c1.stream_fingerprint(),
        )
      }

  busy0_json = tmp_path / "busy0.json"
  busy0_res = await PipelineRunner(cfg, validator=_BusyValidator(False)).run(
    PipelineRunOptions(
      reprobe_channel_id="500001",
      result_json_path=busy0_json,
      notify_serve=False,
    )
  )
  assert busy0_res.mapping_saved is False
  assert busy0_res.executed_phases == []
  assert json.loads(busy0_json.read_text(encoding="utf-8"))["status"] == "busy"

  part_json = tmp_path / "partial.json"
  part_res = await PipelineRunner(cfg, validator=_BusyValidator(True)).run(
    PipelineRunOptions(
      reprobe_channel_id="500001",
      result_json_path=part_json,
      notify_serve=False,
    )
  )
  part_data = json.loads(part_json.read_text(encoding="utf-8"))
  assert part_res.mapping_saved is True
  assert "validate" in part_res.executed_phases
  assert "stopped early" in part_data["message"]
  assert (xt_dir / "bellhop_xtream_playlist.json").is_file()


@pytest.mark.asyncio
async def test_reprobe_failed_plan_runner_last_run_and_cli(
  tmp_path: Path,
) -> None:
  """Cover build_failed_channels_validation_plan, reprobe_failed & CLI."""
  import os
  import time

  import aiohttp

  from bellhop.cli import _execute_cli_run, build_parser
  from bellhop.common.ipc import BELLHOP_RUN_TRIGGER_ENV
  from bellhop.pipeline.lineup_loader import CableLineup, RawSdLineup
  from bellhop.pipeline.lineup_retriever import (
    GracenoteLineupId,
    save_projected_lineup_to_snapshot,
    snapshot_path_for,
  )
  from bellhop.pipeline.mapping_state import (
    CandidateRecord,
    ChannelMappingSlot,
    MappingDocument,
    build_failed_channels_validation_plan,
    load_mapping_document,
    save_mapping_document,
    save_stream_probe_cache,
  )
  from bellhop.pipeline.models import LineupChannel, ProbeResult, XtreamStream
  from bellhop.pipeline.validator import StreamValidator

  # 1. Pure plan builder: only failed stations, deduplicated SIDs, AND audio.
  shared_cand = CandidateRecord(
    stream_id=300,
    name="Shared Stream",
    category_name="CA",
    direct_source="http://panel.example/300.ts",
    url_fingerprint="http://panel.example/300.ts",
    quality_tier="hd",
    score=90.0,
    validation_status="invalid",
  )
  audio_only_cand = CandidateRecord(
    stream_id=301,
    name="Music Stream",
    category_name="Music",
    direct_source="http://panel.example/301.ts",
    url_fingerprint="http://panel.example/301.ts",
    quality_tier="sd",
    score=80.0,
    validation_status="invalid",
  )
  healthy_cand = CandidateRecord(
    stream_id=302,
    name="Active Stream",
    category_name="CA",
    direct_source="http://panel.example/302.ts",
    url_fingerprint="http://panel.example/302.ts",
    quality_tier="hd",
    score=100.0,
    validation_status="valid",
  )
  plan_doc = MappingDocument(
    lineup_id="CAN-0000001-X",
    channels={
      "600001": ChannelMappingSlot(
        chno=601,
        name="Active TV",
        group="General",
        language="en",
        gracenote_station_id="600001",
        preferred_stream_id=302,
        preferred_source="validated",
        change_status="unchanged",
        candidates=[healthy_cand, shared_cand],
      ),
      "600002": ChannelMappingSlot(
        chno=602,
        name="Failed TV",
        group="General",
        language="en",
        gracenote_station_id="600002",
        preferred_stream_id=None,
        preferred_source="unmatched",
        change_status="unmatched",
        candidates=[shared_cand],
      ),
      "600003": ChannelMappingSlot(
        chno=603,
        name="Failed Music",
        group="Audio - Music",
        language="en",
        gracenote_station_id="600003",
        preferred_stream_id=None,
        preferred_source="unmatched",
        change_status="unmatched",
        candidates=[audio_only_cand, shared_cand],
      ),
    },
  )
  plan = build_failed_channels_validation_plan(plan_doc)
  assert plan.due_failed_sids == {300, 301}
  assert plan.new_or_changed_sids == set()
  assert plan.due_unchanged_sids == set()
  task_by_sid = {t.stream.stream_id: t for t in plan.tasks}
  # 300 is shared with non-audio TV slot 600001 -> allow_audio_only is False.
  assert task_by_sid[300].allow_audio_only is False
  assert task_by_sid[301].allow_audio_only is True
  # Affected includes active slot 600001 because it shares stream 300.
  assert plan.affected_channel_ids == {"600001", "600002", "600003"}

  # 2. Setup runner config + credentials.
  state_dir = tmp_path / "state"
  cache_dir = tmp_path / "cache"
  xt_dir = tmp_path / "output" / "xtream"
  state_dir.mkdir(parents=True)
  cache_dir.mkdir(parents=True)
  xt_dir.mkdir(parents=True)
  creds_path = tmp_path / "credentials.yaml"
  creds_path.write_text(
    f"""\
accounts:
  alice:
    email: "alice@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    upstream_username: "u"
    upstream_password: "p"
    pipeline: true
""",
    encoding="utf-8",
  )
  cfg_path = tmp_path / "config.yaml"
  cfg_path.write_text(
    f"""\
credentials_file: "{creds_path}"
paths:
  state_dir: "{state_dir}"
  cache_dir: "{cache_dir}"
  report_path: "{tmp_path / "output" / "report.json"}"
  xtream_output_dir: "{xt_dir}"
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
  validation:
    enabled: false
  logos:
    enabled: false
  epg:
    verify: false
""",
    encoding="utf-8",
  )
  cfg = load_config(cfg_path)

  # Missing mapping file -> skipped_reason recorded, zero probes.
  miss_res = await PipelineRunner(cfg).run(
    PipelineRunOptions(reprobe_failed=True, notify_serve=False)
  )
  assert miss_res.executed_phases == []
  assert "not found" in (miss_res.validation_skipped_reason or "").lower()

  # Seed snapshot & mapping with 0 failed channels.
  ch_tv = LineupChannel(
    chno=602,
    name="Failed TV",
    group="General",
    language="en",
    gracenote_station_id="600002",
    callsign="FTV",
  )
  proj = CableLineup(
    provider="Test",
    market="Test",
    postal_prefix="A1A",
    lineup_id="CAN-0000001-X",
    channels=[ch_tv],
  )
  raw_sd = RawSdLineup(
    lineup_id="CAN-0000001-X",
    provider="Test",
    market="Test",
    postal_prefix="A1A",
    retrieved_at="2026-12-18T00:00:00+00:00",
    raw_payload={
      "metadata": {"lineup": "CAN-0000001-X"},
      "map": [{"stationID": "600002", "channel": "602"}],
      "stations": [
        {"stationID": "600002", "name": "Failed TV", "callsign": "FTV"}
      ],
    },
  )
  save_projected_lineup_to_snapshot(
    snapshot_path_for(state_dir, GracenoteLineupId.parse("CAN-0000001-X")),
    raw_sd,
    proj,
    "digest-rf",
    saved_timestamp=time.time(),
  )
  ok_doc = MappingDocument(
    lineup_id="CAN-0000001-X",
    channels={
      "600002": ChannelMappingSlot(
        chno=602,
        name="Failed TV",
        group="General",
        language="en",
        gracenote_station_id="600002",
        preferred_stream_id=302,
        preferred_source="validated",
        change_status="unchanged",
        candidates=[healthy_cand],
      )
    },
  )
  save_mapping_document(ok_doc, cfg.mapping_path_for())
  zero_res = await PipelineRunner(cfg).run(
    PipelineRunOptions(reprobe_failed=True, notify_serve=False)
  )
  assert zero_res.validation_due_streams == 0
  assert zero_res.executed_phases == []

  # Seed failed mapping with candidate 300.
  fail_doc = MappingDocument(
    lineup_id="CAN-0000001-X",
    channels={
      "600002": ChannelMappingSlot(
        chno=602,
        name="Failed TV",
        group="General",
        language="en",
        gracenote_station_id="600002",
        preferred_stream_id=None,
        preferred_source="unmatched",
        change_status="unmatched",
        candidates=[shared_cand],
      )
    },
  )
  save_mapping_document(fail_doc, cfg.mapping_path_for())
  save_stream_probe_cache({}, cfg.resolve_path(cfg.stream_probes_path()))

  # Dry-run executes zero probes.
  dry_res = await PipelineRunner(cfg).run(
    PipelineRunOptions(reprobe_failed=True, dry_run=True, notify_serve=False)
  )
  assert dry_res.validation_due_streams == 1
  assert dry_res.validation_probed_streams == 0
  assert dry_res.executed_phases == []

  # Live rescan recovers failed channel, fast-exports, & writes last_run.json.
  probed_sids: list[int] = []

  class _RecoverValidator(StreamValidator):
    async def probe_stream(
      self,
      stream: XtreamStream,
      client: aiohttp.ClientSession,
      *,
      allow_audio_only: bool = False,
    ) -> ProbeResult:
      _ = client, allow_audio_only
      probed_sids.append(stream.stream_id)
      pr = ProbeResult(
        stream_id=stream.stream_id,
        url=stream.direct_source,
        ok=True,
        audio_languages=["en"],
        stream_fingerprint=shared_cand.stream_fingerprint(),
      )
      self._probe_cache[stream.stream_id] = pr
      return pr

  prev_env = os.environ.get(BELLHOP_RUN_TRIGGER_ENV)
  os.environ[BELLHOP_RUN_TRIGGER_ENV] = "rescan_failed"
  try:
    rec_res = await PipelineRunner(cfg, validator=_RecoverValidator(cfg)).run(
      PipelineRunOptions(reprobe_failed=True, notify_serve=False)
    )
  finally:
    if prev_env is None:
      os.environ.pop(BELLHOP_RUN_TRIGGER_ENV, None)
    else:
      os.environ[BELLHOP_RUN_TRIGGER_ENV] = prev_env

  assert probed_sids == [300]
  assert rec_res.validation_probed_streams == 1
  assert rec_res.validation_probed_ok == 1
  assert rec_res.validation_probed_failed == 0
  assert rec_res.executed_phases == ["validate", "export"]
  assert (xt_dir / "bellhop_xtream_playlist.json").is_file()
  reloaded = load_mapping_document(cfg.mapping_path_for())
  assert reloaded.channels["600002"].preferred_stream_id == 300
  last_run = json.loads(cfg.last_run_path().read_text(encoding="utf-8"))
  assert last_run["trigger"] == "rescan_failed"
  assert last_run["status"] == "ok"
  assert last_run["probed_ok"] == 1
  assert last_run["new_channels"] == 0
  assert last_run["changed_channels"] == 0
  assert last_run["unchanged_channels"] == 0
  assert last_run["removed_channels"] == 0

  # No-op --reprobe-failed (0 failed channels) preserves prior last_run.json.
  prior_last_run = cfg.last_run_path().read_text(encoding="utf-8")
  noop_res = await PipelineRunner(cfg, validator=_RecoverValidator(cfg)).run(
    PipelineRunOptions(reprobe_failed=True, notify_serve=False)
  )
  assert noop_res.validation_would_probe_slots == 0
  assert cfg.last_run_path().read_text(encoding="utf-8") == prior_last_run

  # Mid-run preemption records validation_skipped_reason cleanly.
  save_mapping_document(fail_doc, cfg.mapping_path_for())

  class _PreemptValidator(StreamValidator):
    async def validate_streams(
      self, tasks: object, **_kwargs: object
    ) -> dict[int, ProbeResult]:
      _ = tasks
      self.preempted_reason = "viewer tuned"
      return {}

  pre_res = await PipelineRunner(cfg, validator=_PreemptValidator(cfg)).run(
    PipelineRunOptions(reprobe_failed=True, notify_serve=False)
  )
  assert pre_res.validation_probed_streams == 0
  assert pre_res.validation_skipped_reason == "viewer tuned"

  # Unhandled exception writes canonical executed_phases=[] in last_run.json.
  boom_runner = PipelineRunner(cfg)

  async def _boom(*_a: object, **_k: object) -> object:
    raise RuntimeError("rescan boom")

  with pytest.MonkeyPatch.context() as mp:
    mp.setattr(boom_runner, "_run_failed_channels_rescan", _boom)
    with pytest.raises(RuntimeError, match="rescan boom"):
      await boom_runner.run(
        PipelineRunOptions(reprobe_failed=True, notify_serve=False)
      )
  err_last = json.loads(cfg.last_run_path().read_text(encoding="utf-8"))
  assert err_last["status"] == "error"
  assert err_last["executed_phases"] == []

  # Lock contention exits 3 without clobbering last_run.json.
  from bellhop.common.ipc import PipelineLock

  before_lock_last = cfg.last_run_path().read_text(encoding="utf-8")
  with PipelineLock(cfg.pipeline_lock_path(), metadata={"phases": ["export"]}):
    assert (
      await asyncio.to_thread(
        cli_main, ["run", "-c", str(cfg_path), "--reprobe-failed"]
      )
      == 3
    )
  assert cfg.last_run_path().read_text(encoding="utf-8") == before_lock_last

  # CLI mutual exclusions, blank IDs, and orphaned flags for targeted modes.
  parser = build_parser()
  for bad_argv in (
    ["run", "-c", str(cfg_path), "--reprobe-failed", "--reprobe-all"],
    ["run", "-c", str(cfg_path), "--reprobe-failed", "--reprobe-channel", "1"],
    ["run", "-c", str(cfg_path), "--reprobe-failed", "--phase", "export"],
    ["run", "-c", str(cfg_path), "--reprobe-failed", "--force-refresh"],
    ["run", "-c", str(cfg_path), "--reprobe-failed", "--validate"],
    ["run", "-c", str(cfg_path), "--reprobe-channel", "   "],
    ["run", "-c", str(cfg_path), "--failover-channel", ""],
    ["run", "-c", str(cfg_path), "--failed-sids", "101"],
    ["run", "-c", str(cfg_path), "--active-sid", "101"],
    [
      "run",
      "-c",
      str(cfg_path),
      "--failover-channel",
      "1",
      "--active-sid",
      "0",
    ],
    ["run", "-c", str(cfg_path), "--reprobe-failed", "--result-json", "/tmp/x"],
  ):
    with pytest.raises(PipelineConfigError):
      await _execute_cli_run(parser.parse_args(bad_argv))

  # CLI --reprobe-failed --dry-run succeeds cleanly.
  rc = await _execute_cli_run(
    parser.parse_args(["run", "-c", str(cfg_path), "--reprobe-failed", "-n"])
  )
  assert rc == 0


@pytest.mark.asyncio
async def test_single_channel_rescan_audio_and_logic_retry_and_updated_at(
  tmp_path: Path,
) -> None:
  """Verify cross-slot audio-only AND, rolled-back retry, & updated_at bump."""
  from bellhop.pipeline.mapping_state import (
    CandidateRecord,
    ChannelMappingSlot,
    MappingDocument,
    build_single_channel_validation_plan,
    load_mapping_document,
    save_mapping_document,
  )
  from bellhop.pipeline.models import ProbeResult
  from bellhop.pipeline.validator import StreamValidator

  creds_path = tmp_path / "credentials.yaml"
  creds_path.write_text(
    "accounts:\n"
    "  primary:\n"
    "    email: 'admin@example.com'\n"
    "    web_password: 'pw_example_value'\n"
    "    upstream_username: 'u1'\n"
    "    upstream_password: 'p1'\n"
    "    pipeline: true\n",
    encoding="utf-8",
  )
  cfg_path = tmp_path / "config.yaml"
  cfg_path.write_text(
    f'credentials_file: "{creds_path}"\n'
    f'paths:\n  state_dir: "{tmp_path / "state"}"\n'
    f'  cache_dir: "{tmp_path / "cache"}"\n'
    "pipeline:\n"
    "  lineup:\n"
    "    lineup_id: 'CAN-0000001-X'\n"
    "upstream_xtream:\n"
    "  server_url: 'http://up.example'\n",
    encoding="utf-8",
  )
  cfg = load_config(cfg_path, persist_credential_updates=False)
  shared_cand = CandidateRecord(
    stream_id=701,
    name="Shared Stream",
    category_name="English - Music",
    direct_source="http://up.example/live/u1/p1/701.ts",
    score=100.0,
    reasons=["exact"],
  )
  doc = MappingDocument(
    lineup_id="CAN-0000001-X",
    updated_at="2020-01-01T00:00:00+00:00",
    channels={
      "1": ChannelMappingSlot(
        channel_id="1",
        channel_number="1",
        name="Audio Slot",
        group="English - Music",
        candidates=[shared_cand],
      ),
      "2": ChannelMappingSlot(
        channel_id="2",
        channel_number="2",
        name="Video Slot",
        group="English - Entertainment",
        candidates=[shared_cand],
      ),
    },
  )
  plan = build_single_channel_validation_plan(doc, doc.channels["1"])
  assert len(plan.tasks) == 1
  assert plan.tasks[0].allow_audio_only is False

  save_mapping_document(doc, cfg.mapping_path_for())
  attempts = 0

  class _RetryOnceValidator(StreamValidator):
    async def validate_streams(
      self, tasks: object, **_kwargs: object
    ) -> dict[int, ProbeResult]:
      nonlocal attempts
      _ = tasks
      attempts += 1
      if attempts == 1:
        self.rolled_back_sids.add(701)
        return {
          701: ProbeResult(
            stream_id=701,
            url="http://up.example/live/u1/p1/701.ts",
            ok=False,
            error="transient",
          )
        }
      return {
        701: ProbeResult(
          stream_id=701,
          url="http://up.example/live/u1/p1/701.ts",
          ok=True,
          audio_languages=["en"],
          stream_fingerprint=shared_cand.stream_fingerprint(),
        )
      }

  result_path = tmp_path / "cache" / "rescan_result.json"
  await PipelineRunner(cfg, validator=_RetryOnceValidator(cfg)).run(
    PipelineRunOptions(
      reprobe_channel_id="1",
      result_json_path=result_path,
      notify_serve=False,
    )
  )
  assert attempts == 2
  payload = json.loads(result_path.read_text(encoding="utf-8"))
  assert payload["ok"] is True
  assert payload["probed_ok"] == 1
  updated_doc = load_mapping_document(cfg.mapping_path_for())
  assert updated_doc.updated_at != "2020-01-01T00:00:00+00:00"
  # Plaintext upstream password is redacted inside probe.url on save
  # (direct_source intentionally stays unmasked in state/channel_mapping.json).
  saved_probe = updated_doc.channels["1"].candidates[0].probe
  assert saved_probe is not None
  assert "/live/u1/p1/" not in saved_probe.url
  assert "***" in saved_probe.url


def test_pipeline_runner_module_split_is_acyclic() -> None:
  """Verify acyclic imports and re-exports across split runner modules."""
  import ast

  import bellhop.pipeline.runner as runner_mod

  pipeline_dir = (
    Path(__file__).resolve().parents[1] / "src" / "bellhop" / "pipeline"
  )

  def _imported_pipeline_siblings(module_stem: str) -> set[str]:
    path = pipeline_dir / f"{module_stem}.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    siblings: set[str] = set()
    for node in ast.walk(tree):
      mod: str | None = None
      if isinstance(node, ast.ImportFrom):
        mod = node.module
      elif isinstance(node, ast.Import):
        for alias in node.names:
          if alias.name.startswith("bellhop.pipeline."):
            siblings.add(alias.name.split(".")[2])
        continue
      if mod and mod.startswith("bellhop.pipeline."):
        siblings.add(mod.split(".")[2])
    return siblings

  assert not (
    _imported_pipeline_siblings("runner_types")
    & {"runner", "export_stage", "targeted"}
  )
  assert not (
    _imported_pipeline_siblings("export_stage") & {"runner", "targeted"}
  )
  assert "runner" not in _imported_pipeline_siblings("targeted")

  for sym in (
    "ALL_PHASES",
    "PHASE_ALIASES",
    "PipelineConfigError",
    "PipelineRunner",
    "PipelineRunOptions",
    "PipelineRunResult",
    "LineupRunItem",
    "parse_phase_tokens",
    "parse_refresh_targets",
    "resolve_active_phases",
  ):
    assert hasattr(runner_mod, sym), f"Missing re-export {sym}"

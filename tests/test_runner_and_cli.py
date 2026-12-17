"""Tests for the config-driven `PipelineRunner` and `bellhop` CLI."""

from __future__ import annotations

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

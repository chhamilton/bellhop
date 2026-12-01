"""CLI (`bellhop run`, `serve`, & `test-email`) configured via `config.yaml`."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import html
import os
import signal
import sys
from dataclasses import replace
from pathlib import Path

from rich.console import Console
from rich.panel import Panel
from rich.progress import (
  BarColumn,
  MofNCompleteColumn,
  Progress,
  SpinnerColumn,
  TaskID,
  TextColumn,
  TimeElapsedColumn,
)
from rich.table import Table

from bellhop.common.api_contracts import EpgStatusDict
from bellhop.common.http_utils import build_access_urls, redact_url_secrets
from bellhop.common.logging_utils import (
  VALID_LOG_LEVELS,
  BellhopLogManager,
  LoggingConfig,
  LogStreamName,
  setup_logging,
)
from bellhop.common.mailer import MailerConfigError, MailerError, SmtpMailer
from bellhop.config import AppConfig, ConfigManager, load_config
from bellhop.pipeline.catalog_fetcher import CatalogFetchResult
from bellhop.pipeline.lineup_loader import CableLineup
from bellhop.pipeline.lineup_retriever import (
  LineupRetrievalResult,
  LineupRetrieverError,
)
from bellhop.pipeline.mapping_state import MappingDocument
from bellhop.pipeline.models import MappedChannel
from bellhop.pipeline.playlist import resolve_group_display_map
from bellhop.pipeline.runner import (
  PipelineConfigError,
  PipelineRunner,
  PipelineRunOptions,
  PipelineRunResult,
  parse_phase_tokens,
  parse_refresh_targets,
  resolve_active_phases,
)
from bellhop.pipeline.xtream_exporter import XtreamExportResult
from bellhop.serve import UnifiedServeServer
from bellhop.xtream.client import XtreamError

console = Console()


def _print_lineup_panel(
  res: LineupRetrievalResult, cfg: AppConfig, *, dry_run: bool
) -> None:
  lu = res.lineup
  src = (
    f"monthly cache (age: {res.age_days:.1f}d / {cfg.lineup.refresh_days:.0f}d TTL)"
    if res.from_cache
    else "fresh retrieval"
  )
  snap_note = (
    f"{res.snapshot_path} (dry-run, not written)"
    if (dry_run and not res.from_cache)
    else str(res.snapshot_path)
  )
  diff = res.diff
  console.print(
    Panel.fit(
      f"[bold]Lineup ID:[/bold]           {res.lineup_id.raw_id} "
      f"(backend=[cyan]{res.backend}[/cyan], country={res.lineup_id.country}, headend={res.lineup_id.headend})\n"
      f"[bold]Provider / Market:[/bold]   {lu.provider} — {lu.market} (Postal: {lu.postal_prefix})\n"
      f"[bold]Guide Slots:[/bold]         {lu.total_dial_positions} total dial numbers "
      f"({len(lu.channels)} unique networks; collapse_sd_dupes={cfg.lineup.collapse_sd_dupes})\n"
      f"[bold]Lineup Diff:[/bold]         +{len(diff.added_chnos)} added, "
      f"-{len(diff.removed_chnos)} removed, ~{len(diff.modified_chnos)} modified\n"
      f"[bold]Source:[/bold]              {src}\n"
      f"[bold]State Snapshot:[/bold]      {snap_note}",
      title="Phase (1) — Lineup Retrieval (`lineup`)",
      border_style="cyan",
    )
  )


def _print_catalog_panel(
  res: CatalogFetchResult, cfg: AppConfig, *, dry_run: bool
) -> None:
  acc = res.catalog.account
  src = (
    f"daily snapshot / seed (age: {res.age_hours:.1f}h / {cfg.xtream.cache_ttl_hours:.0f}h TTL)"
    if res.from_cache
    else "live player_api.php"
  )
  snap_note = (
    f"{res.snapshot_path} (dry-run, not written)"
    if (dry_run and not res.from_cache)
    else str(res.snapshot_path)
  )
  d = res.diff
  console.print(
    Panel.fit(
      f"[bold]Account:[/bold]          {acc.username}  |  [bold]Status:[/bold] {acc.status}\n"
      f"[bold]Connections:[/bold]      {acc.active_connections} active / {acc.max_connections} max\n"
      f"[bold]Categories:[/bold]       {len(res.catalog.categories)}  |  "
      f"[bold]Live Streams:[/bold] {len(res.catalog.streams):,}\n"
      f"[bold]Native Guide IDs:[/bold] {res.streams_with_native_epg:,} streams carry native epg_channel_id\n"
      f"[bold]Daily Diff:[/bold]       +{len(d.added_stream_ids):,} added, "
      f"-{len(d.removed_stream_ids):,} removed, ~{len(d.renamed_stream_ids):,} renamed\n"
      f"[bold]Source:[/bold]           {src}\n"
      f"[bold]State Snapshot:[/bold]   {snap_note}",
      title="Phase (2) — IPTV Catalog Fetch (`catalog`)",
      border_style="cyan",
    )
  )


def _print_mapping_panel(
  doc: MappingDocument, mapping_path: Path, *, saved: bool
) -> None:
  s = doc.last_summary
  reduction = (
    (1.0 - s.unique_candidate_streams / s.raw_catalog_streams) * 100.0
    if s.raw_catalog_streams > 0
    else 0.0
  )
  run_mode = (
    "Initial seed (started from empty mapping)"
    if s.was_empty_initial_run
    else "Incremental reconciliation"
  )
  persisted_label = (
    str(mapping_path) if saved else f"{mapping_path} (dry-run, not written)"
  )

  console.print(
    Panel.fit(
      f"[bold]Mode:[/bold]                {run_mode}\n"
      f"[bold]Lineup ID:[/bold]           {doc.lineup_id} ({doc.provider} — {doc.market})\n"
      f"[bold]Matched Slots:[/bold]       [green]{s.matched_slots}[/green] / {s.total_lineup_slots} "
      f"([cyan]{s.slots_with_native_epg}[/cyan] with native provider EPG)\n"
      f"[bold]Slot Changes:[/bold]        +{s.new_slots} new, ={s.unchanged_slots} unchanged, "
      f"↑{s.upgraded_slots} upgraded, ↻{s.replaced_missing_slots + s.replaced_invalid_slots} replaced, "
      f"~{s.candidates_updated_slots} alts updated, -{len(s.removed_lineup_chnos)} pruned\n"
      f"[bold]Candidate Pool:[/bold]      [bold yellow]{s.unique_candidate_streams:,}[/bold yellow] unique streams "
      f"selected from {s.raw_catalog_streams:,} raw channels ([green]{reduction:.1f}% reduction[/green])\n"
      f"[bold]Mapping State File:[/bold]  {persisted_label}",
      title="Phase (3) — Rough Channel Matcher (`match`)",
      border_style="cyan",
    )
  )


def _print_validation_panel(
  doc: MappingDocument,
  probed_unique: int,
  would_probe_slots: int,
  *,
  dry_run: bool,
  only_changed: bool,
  skipped_reason: str | None = None,
) -> None:
  valid_channels = sum(
    1
    for sl in doc.channels.values()
    if sl.preferred_source in {"validated", "pinned"}
  )
  total_channels = len(doc.channels)
  if skipped_reason:
    console.print(
      Panel.fit(
        f"[bold yellow]Auto-Skipped:[/bold yellow]       {skipped_reason} (implicit `--skip validate`)\n"
        f"[bold]Channels Deferred:[/bold]  {would_probe_slots} channels preserved unprobed (only_changed={only_changed})\n"
        f"[bold]Currently Verified:[/bold] {valid_channels} / {total_channels} channels",
        title="Phase (4) — Candidate Stream Validation (`validate`)",
        border_style="yellow",
      )
    )
  elif dry_run:
    console.print(
      Panel.fit(
        f"[bold yellow]Dry-Run Mode:[/bold yellow]       No live stream connections opened\n"
        f"[bold]Channels Queued:[/bold]    {would_probe_slots} channels eligible for probing (only_changed={only_changed})\n"
        f"[bold]Currently Verified:[/bold] {valid_channels} / {total_channels} channels",
        title="Phase (4) — Candidate Stream Validation (`validate`)",
        border_style="yellow",
      )
    )
  else:
    console.print(
      Panel.fit(
        f"[bold]Channels Checked:[/bold]                {would_probe_slots} (only_changed={only_changed})\n"
        f"[bold]Unique Candidate Streams Probed:[/bold] {probed_unique}\n"
        f"[bold green]Validated Active Channels:[/bold green]       {valid_channels} / {total_channels}",
        title="Phase (4) — Candidate Stream Validation (`validate`)",
        border_style="green",
      )
    )


def _print_coverage_summary(
  lineup: CableLineup,
  mappings: list[MappedChannel],
  report_path: Path | None,
  cfg: AppConfig,
  *,
  dry_run: bool,
) -> None:
  group_labels = resolve_group_display_map(
    mappings,
    cfg.lineup.numbering_mode,
    collapse_sd_dupes=cfg.lineup.collapse_sd_dupes,
  )
  groups: dict[str, list[MappedChannel]] = {}
  for m in mappings:
    groups.setdefault(m.channel.group, []).append(m)

  table = Table(
    title=f"{lineup.provider} ({lineup.market}) [{lineup.lineup_id}] — Lineup Coverage"
  )
  table.add_column("Channel Group", style="bold")
  table.add_column("Active", style="green", justify="right")
  table.add_column("Native EPG", style="cyan", justify="right")
  table.add_column("Unmatched", style="red", justify="right")
  table.add_column("Total", justify="right")

  for grp_name, items in groups.items():
    display_grp = group_labels.get(grp_name, grp_name)
    active = sum(1 for m in items if m.selected is not None)
    epg = sum(
      1 for m in items if m.selected is not None and m.selected.has_native_epg
    )
    unmatched = sum(1 for m in items if m.selected is None)
    table.add_row(
      display_grp, str(active), str(epg), str(unmatched), str(len(items))
    )

  total_slots = len(mappings)
  total_active = sum(1 for m in mappings if m.selected is not None)
  total_epg = sum(
    1 for m in mappings if m.selected is not None and m.selected.has_native_epg
  )
  total_unmatched = sum(1 for m in mappings if m.selected is None)
  pct = (total_active / total_slots * 100.0) if total_slots else 0.0
  epg_pct = (total_epg / total_active * 100.0) if total_active else 0.0

  table.add_section()
  table.add_row(
    f"[bold]TOTAL ({pct:.1f}%)[/bold]",
    f"[bold green]{total_active}[/bold green]",
    f"[bold cyan]{total_epg} ({epg_pct:.0f}%)[/bold cyan]",
    f"[bold red]{total_unmatched}[/bold red]",
    f"[bold]{total_slots}[/bold]",
  )
  console.print(table)

  if dry_run:
    return

  if cfg.lineup.collapse_sd_dupes or cfg.lineup.numbering_mode == "hd":
    dial_count, dial_total = total_active, total_slots
    sd_note = "SD dupes collapsed"
  elif cfg.lineup.numbering_mode == "sd":
    dial_count, dial_total = total_active, total_slots
    sd_note = "SD numbering"
  else:
    dial_count = sum(
      (
        2
        if (
          m.channel.sd_chno is not None and m.channel.sd_chno != m.channel.chno
        )
        else 1
      )
      for m in mappings
      if m.selected is not None
    )
    dial_total = lineup.total_dial_positions
    sd_note = "full SD + HD dial"

  console.print(
    Panel.fit(
      f"[bold cyan]JSON Report:[/bold cyan]     {report_path}\n"
      f"[bold]Unique Networks:[/bold] {total_active}/{total_slots} ({pct:.1f}%), "
      f"{total_epg} with native provider EPG\n"
      f"[bold]Lineup Dial Slots:[/bold] {dial_count}/{dial_total} active slots ({sd_note}); "
      f"playlists served dynamically via `bellhop serve`",
      title="Phase (5) — Lineup Coverage & Diagnostics (`export`)",
      border_style="green",
    )
  )


def _print_xtream_panel(
  res: XtreamExportResult,
  epg_sync_status: EpgStatusDict | None = None,
) -> None:
  ver = res.epg_verification
  if ver is None or ver.skipped:
    epg_status = "[yellow]Skipped[/yellow]"
  elif ver.verified:
    epg_status = (
      f"[bold green]Verified[/bold green] "
      f"(HTTP {ver.status_code or 'OK'}, {ver.format_detected}, {ver.latency_ms:.0f}ms)"
    )
  else:
    safe_ver_err = (
      redact_url_secrets(ver.error) if ver.error else "check failed"
    )
    epg_status = f"[bold red]Unverified[/bold red] ({safe_ver_err})"

  epg_url_line = res.xmltv_url_redacted or "(not configured)"
  sync_line = ""
  if epg_sync_status is not None:
    if epg_sync_status["state"] == "ok":
      sync_line = (
        f"[bold cyan]EPG Cache Sync:[/bold cyan]          [bold green]OK[/bold green] "
        f"({epg_sync_status['channels_with_epg']} channels, "
        f"{epg_sync_status['program_count']:,} listings cached)\n"
      )
    else:
      err_note = epg_sync_status["last_error"] or epg_sync_status["state"]
      sync_line = f"[bold cyan]EPG Cache Sync:[/bold cyan]          [yellow]{err_note}[/yellow]\n"

  console.print(
    Panel.fit(
      f"[bold green]Unified Xtream Bundle:[/bold green]   {res.bundle_path}\n"
      f"[bold cyan]player_api Live Streams:[/bold cyan] {res.live_streams_path} "
      f"([bold]{res.emitted_streams}[/bold] dial entries)\n"
      f"[bold cyan]player_api Categories:[/bold cyan]   {res.live_categories_path} "
      f"([bold]{res.emitted_categories}[/bold] groups)\n"
      f"[bold cyan]EPG Passthrough:[/bold cyan]         {epg_status} "
      f"({res.channels_with_guide_id} guide-bound slots)\n"
      f"{sync_line}"
      f"[bold]Upstream XMLTV URL:[/bold]      {epg_url_line}\n"
      f"[bold]Official Network Logos:[/bold]  {res.channels_with_official_logo} networks enriched with official logos",
      title="Phase (5) — Official Xtream JSON & EPG Export (`export` / `epg`)",
      border_style="green",
    )
  )


def _add_verbosity_args(
  parser: argparse.ArgumentParser, *, quiet_help: str
) -> None:
  verbosity = parser.add_mutually_exclusive_group()
  verbosity.add_argument(
    "-q",
    "--quiet",
    action="store_true",
    help=quiet_help,
  )
  verbosity.add_argument(
    "-v",
    "--verbose",
    action="count",
    default=0,
    help=(
      "Increase logging verbosity (`-v` debug + full access/audit; "
      "`-vv` includes third-party internals)."
    ),
  )
  parser.add_argument(
    "--log-level",
    choices=VALID_LOG_LEVELS,
    type=str.lower,
    default=None,
    help="Override `logging.level` from config.yaml for this invocation.",
  )


def _resolve_effective_logging(
  cfg: AppConfig, args: argparse.Namespace
) -> tuple[LoggingConfig, bool]:
  quiet = bool(getattr(args, "quiet", False))
  verbose_count = 0 if quiet else int(getattr(args, "verbose", 0) or 0)
  explicit_level = getattr(args, "log_level", None)
  level = (
    str(explicit_level).lower()
    if explicit_level
    else (
      "error" if quiet else ("debug" if verbose_count else cfg.logging.level)
    )
  )
  eff = replace(
    cfg.logging,
    level=level,
    access_verbosity=(
      "verbose" if verbose_count else cfg.logging.access_verbosity
    ),
    audit_verbosity="all" if verbose_count else cfg.logging.audit_verbosity,
  )
  return eff, (verbose_count >= 2)


def _configure_cli_logging(
  cfg: AppConfig, args: argparse.Namespace
) -> BellhopLogManager:
  eff_cfg, third_party_debug = _resolve_effective_logging(cfg, args)
  return setup_logging(
    eff_cfg,
    log_dir=cfg.log_dir,
    project_root=cfg.project_root,
    third_party_debug=third_party_debug,
  )


def _format_logging_summary(cfg: AppConfig, eff_log: LoggingConfig) -> str:
  streams: tuple[LogStreamName, ...] = ("error", "access", "audit")
  parts = [
    f"{name}={eff_log.resolve_destination(name, log_dir=cfg.log_dir, project_root=cfg.project_root)}"
    for name in streams
  ]
  return f"level={eff_log.level} ({', '.join(parts)})"


def _add_run_execution_args(parser: argparse.ArgumentParser) -> None:
  parser.add_argument(
    "-c",
    "--config",
    type=Path,
    default=None,
    help="Path to declarative YAML config file (defaults to ./config.yaml).",
  )
  parser.add_argument(
    "-p",
    "--phase",
    action="append",
    dest="phases",
    default=None,
    metavar="PHASES",
    help=(
      "Comma-separated or repeatable phase(s) to run: "
      "lineup, catalog, match, validate, export (or shorthand `epg`). "
      "Defaults to all enabled phases in config.yaml."
    ),
  )
  parser.add_argument(
    "-s",
    "--skip",
    action="append",
    dest="skip_phases",
    default=None,
    metavar="PHASES",
    help="Comma-separated or repeatable phase(s) to skip on this run (e.g. `--skip validate`).",
  )
  parser.add_argument(
    "-n",
    "--dry-run",
    action="store_true",
    help="Preview lineup, catalog, and mapping changes without writing state/output or probing streams.",
  )
  parser.add_argument(
    "--force-refresh",
    nargs="*",
    default=None,
    metavar="TARGET",
    help="Bypass cache TTLs on this run (`all` if omitted, or `lineup`, `catalog`, `epg`).",
  )
  parser.add_argument(
    "--reprobe-all",
    action="store_true",
    help="In `validate` phase, probe all matched slots instead of only changed/unvalidated slots.",
  )
  parser.add_argument(
    "--reset-mapping",
    action="store_true",
    help="In `match` phase, ignore existing channel_mapping.json and rebuild from scratch.",
  )
  _add_verbosity_args(
    parser,
    quiet_help="Quiet output (suppress summary panels; ideal for unattended scheduled runs).",
  )


def build_parser() -> argparse.ArgumentParser:
  """Build the `bellhop` (`run` / `serve` / `test-email`) CLI parser."""
  parser = argparse.ArgumentParser(
    prog="bellhop",
    description=(
      "Bellhop — Declarative 5-phase IPTV lineup & EPG pipeline and unified server. "
      "All settings live in `config.yaml` and `credentials.yaml`; "
      "CLI flags control execution mode and phase selection."
    ),
  )
  subparsers = parser.add_subparsers(dest="command", required=False)

  p_run = subparsers.add_parser(
    "run",
    help="Execute the configured pipeline (or selected phases).",
  )
  _add_run_execution_args(p_run)

  p_serve = subparsers.add_parser(
    "serve",
    help="Run the unified Web Guide and passthrough Xtream Codes API server.",
  )
  p_serve.add_argument(
    "-c",
    "--config",
    type=Path,
    default=None,
    help="Path to declarative YAML config file (defaults to ./config.yaml).",
  )
  _add_verbosity_args(
    p_serve,
    quiet_help="Quiet output (suppress startup banner and non-error console logs).",
  )

  p_email = subparsers.add_parser(
    "test-email",
    help="Verify SMTP TLS/App Password auth or send a test email.",
  )
  p_email.add_argument(
    "recipient",
    nargs="?",
    default=None,
    help=(
      "Recipient email address (defaults to primary account email in "
      "credentials.yaml)."
    ),
  )
  p_email.add_argument(
    "-c",
    "--config",
    type=Path,
    default=None,
    help="Path to declarative YAML config file (defaults to ./config.yaml).",
  )
  p_email.add_argument(
    "--dry-run",
    action="store_true",
    help=(
      "Verify SMTP connection, TLS, and App Password auth (NOOP) without "
      "sending an email."
    ),
  )
  _add_verbosity_args(
    p_email,
    quiet_help="Quiet output (exit code only).",
  )

  return parser


async def _execute_cli_serve(args: argparse.Namespace) -> int:
  cfg_mgr = ConfigManager(args.config)
  cfg = cfg_mgr.get()
  with _configure_cli_logging(cfg, args) as log_mgr:
    loop = asyncio.get_running_loop()
    log_mgr.install_sighup_handler(loop)
    server = UnifiedServeServer.from_config(cfg, config_manager=cfg_mgr)

    # Validate pipeline outputs & hydrate persistent disk EPG cache
    if (
      server.web_enabled or server.xtream_enabled
    ) and server.epg_refresher is not None:
      await asyncio.to_thread(server.epg_refresher.hydrate_from_cache)
    xt_snap = server.xtream_app.store.get_snapshot()

    if not args.quiet:
      url_lines = ""
      if server.shared_listener:
        urls = build_access_urls(
          server.web_bind_host,
          server.web_port,
          protocol=server.server_protocol,
        )
        url_lines += f"[bold green]Server URL:[/bold green]         [underline]{urls[0]}[/underline]\n"
        for extra_url in urls[1:]:
          url_lines += f"[bold]Local URL:[/bold]          [underline]{extra_url}[/underline]\n"
        url_lines += (
          f"[bold]Bind Address:[/bold]       {server.web_bind_host}:{server.web_port} "
          f"(shared Web Guide + Xtream API)\n"
        )
      else:
        if server.web_enabled:
          web_urls = build_access_urls(
            server.web_bind_host,
            server.web_port,
            protocol=server.server_protocol,
          )
          url_lines += (
            f"[bold green]Web Guide URL:[/bold green]      [underline]{web_urls[0]}[/underline] "
            f"(bind {server.web_bind_host}:{server.web_port})\n"
          )
        if server.xtream_enabled:
          xt_urls = build_access_urls(
            server.xtream_bind_host,
            server.xtream_port,
            protocol=server.server_protocol,
          )
          url_lines += (
            f"[bold green]Xtream API URL:[/bold green]     [underline]{xt_urls[0]}[/underline] "
            f"(bind {server.xtream_bind_host}:{server.xtream_port})\n"
          )

      cfg_label = str(cfg.config_file) if cfg.config_file else "(defaults)"

      acct_count = len(cfg.accounts)
      acct_preview = ", ".join(acct.email for acct in cfg.accounts[:3])
      if acct_count > 3:
        acct_preview = f"{acct_preview}, +{acct_count - 3} more"

      if not server.web_enabled:
        web_label = "[yellow]Disabled[/yellow] (`web_server.enabled: false`)"
      else:
        web_label = (
          f"[bold green]Enabled[/bold green] "
          f"({acct_count} account(s): [cyan]{acct_preview}[/cyan]; "
          f"session TTL={cfg.serve.web.session_ttl_hours:g}h; "
          f"settle={cfg.serve.web.settle_ms}ms)"
        )

      if not server.xtream_enabled:
        xtream_label = (
          "[yellow]Disabled[/yellow] (`xtream_server.enabled: false`)"
        )
      elif server.xtream_auth_configured:
        xtream_label = (
          f"[bold green]Enabled[/bold green] "
          f"({acct_count} account(s); /player_api.php, /get.php, /xmltv.php, /live/*)"
        )
      else:
        xtream_label = (
          "[yellow]Auth Disabled[/yellow] "
          "(configure accounts in credentials.yaml)"
        )

      epg_lines = ""
      if server.web_enabled or server.xtream_enabled:
        epg_ref = server.epg_refresher
        if epg_ref is not None and epg_ref.is_configured:
          epg_st = epg_ref.status_dict()
          total_progs = epg_st["program_count"]
          active_progs = epg_st["active_program_count"]
          will_refresh, reason = epg_ref.needs_refresh()
          src_mode = (
            "Schedules Direct + XMLTV"
            if epg_ref.sd_enabled
            else "Dynamic passthrough"
          )
          epg_label = (
            f"{src_mode} (TTL {cfg.epg.refresh_hours:g}h; fetching: {reason})"
            if will_refresh
            else f"{src_mode} (TTL {cfg.epg.refresh_hours:g}h; cache fresh)"
          )
          epg_cache_label = str(epg_ref.db.db_path)
        else:
          total_progs, active_progs = 0, 0
          epg_label = "Not configured"
          epg_cache_label = "(none)"
        epg_lines = (
          f"[bold]EPG Guide Items:[/bold]    [cyan]{active_progs:,}[/cyan] active / "
          f"[cyan]{total_progs:,}[/cyan] cached ({epg_label})\n"
          f"[bold]EPG Database:[/bold]       {epg_cache_label}\n"
        )

      if cfg.email.enabled:
        email_label = (
          f"[bold green]Enabled[/bold green] "
          f"({cfg.email.smtp_host}:{cfg.email.smtp_port} [{cfg.email.tls_mode}], "
          f"from {cfg.email.effective_from_address})"
        )
      else:
        email_label = "[yellow]Disabled[/yellow] (`email.enabled: false`)"

      lineup_summary_line = (
        f"{xt_snap.provider} — {xt_snap.market} [{xt_snap.lineup_id}]"
      )
      if len(cfg.lineups) > 1:
        names = ", ".join(
          f"{k} ({lu.lineup_id}{' *' if k == cfg.default_lineup else ''})"
          for k, lu in cfg.lineups.items()
        )
        lineup_summary_line = f"{len(cfg.lineups)} lineups configured: {names}"

      console.print(
        Panel.fit(
          f"{url_lines}"
          f"[bold]Config File:[/bold]        {cfg_label}\n"
          f"[bold]Lineup:[/bold]             {lineup_summary_line}\n"
          f"[bold]Channels Loaded:[/bold]    [cyan]{len(xt_snap.streams)}[/cyan] channels across "
          f"[cyan]{len(xt_snap.categories)}[/cyan] lineup categories\n"
          f"[bold]Web Guide UI:[/bold]       {web_label}\n"
          f"[bold]Xtream Codes API:[/bold]   {xtream_label}\n"
          f"[bold]Outbound Email:[/bold]     {email_label}\n"
          f"[bold]Logging:[/bold]            {_format_logging_summary(cfg, log_mgr.config)}\n"
          f"{epg_lines}"
          f"[bold]Playlist Source:[/bold]    {server.xtream_app.store.xtream_dir} (auto hot-reloads)",
          title="Bellhop — Unified Web Guide & Xtream API Server (`bellhop serve`)",
          border_style="cyan",
        )
      )

    # Handle SIGTERM gracefully (`docker stop`); SIGHUP stays armed above.
    serve_task = asyncio.create_task(server.serve_forever())

    def _on_sigterm() -> None:
      if not serve_task.done():
        serve_task.cancel()

    with contextlib.suppress(NotImplementedError):
      loop.add_signal_handler(signal.SIGTERM, _on_sigterm)

    try:
      await serve_task
    except asyncio.CancelledError:
      pass
    finally:
      with contextlib.suppress(NotImplementedError):
        loop.remove_signal_handler(signal.SIGTERM)
    return 0


async def _execute_cli_run(args: argparse.Namespace) -> int:
  cfg = load_config(args.config)
  with _configure_cli_logging(cfg, args):
    phases = parse_phase_tokens(args.phases)
    skip_phases = parse_phase_tokens(args.skip_phases)
    refresh_targets = parse_refresh_targets(args.force_refresh)
    if args.phases and any(
      tok.strip().lower() == "epg"
      for item in args.phases
      for tok in item.split(",")
    ):
      refresh_targets.add("epg")

    opts = PipelineRunOptions(
      phases=phases,
      skip_phases=skip_phases,
      dry_run=bool(args.dry_run),
      force_refresh=refresh_targets,
      reprobe_all=bool(args.reprobe_all),
      reset_mapping=bool(args.reset_mapping),
    )

    active_phases, _skipped = resolve_active_phases(
      cfg,
      include_phases=opts.phases or None,
      skip_phases=opts.skip_phases or None,
    )
    if not active_phases:
      if not args.quiet:
        console.print(
          "[yellow]No active phases selected after applying --phase / --skip.[/yellow]"
        )
      return 0

    runner = PipelineRunner(cfg)

    if not args.quiet and "validate" in active_phases and not opts.dry_run:
      with Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        console=console,
      ) as progress:
        val_task_id: TaskID | None = None

        def _on_val_done(mapped: MappedChannel, _done: int, total: int) -> None:
          nonlocal val_task_id
          if val_task_id is None:
            val_task_id = progress.add_task(
              "Validating candidate slots", total=total
            )
          status_icon = (
            "[green]OK[/green]" if mapped.selected else "[red]FAIL[/red]"
          )
          progress.update(
            val_task_id,
            total=total,
            advance=1,
            description=f"[{mapped.channel.chno}] {mapped.channel.name[:28]} {status_icon}",
          )

        result: PipelineRunResult = await runner.run(
          opts, on_validation_progress=_on_val_done
        )
    else:
      result = await runner.run(opts)

    if args.quiet:
      return 0

    if len(result.lineup_runs) > 1:
      run_items = list(result.lineup_runs.values())
      if (
        result.catalog_result is not None
        and "catalog" in result.executed_phases
      ):
        _print_catalog_panel(result.catalog_result, cfg, dry_run=result.dry_run)
      if (
        result.mapping_doc is not None
        and result.mapping_path is not None
        and "match" in result.executed_phases
      ):
        _print_mapping_panel(
          result.mapping_doc, result.mapping_path, saved=result.mapping_saved
        )
      if result.mapping_doc is not None and (
        "validate" in result.executed_phases
        or result.validation_skipped_reason is not None
      ):
        only_changed = (
          False if opts.reprobe_all else cfg.validation.only_changed
        )
        _print_validation_panel(
          result.mapping_doc,
          result.validation_probed_streams,
          result.validation_would_probe_slots,
          dry_run=result.dry_run,
          only_changed=only_changed,
          skipped_reason=result.validation_skipped_reason,
        )

      for idx, item in enumerate(run_items):
        lu_cfg = cfg.for_lineup(item.key)
        console.rule(
          f"[bold cyan]Lineup: {item.label or item.key} [{item.key}][/bold cyan]"
        )
        if (
          item.lineup_result is not None and "lineup" in result.executed_phases
        ):
          _print_lineup_panel(
            item.lineup_result, lu_cfg, dry_run=result.dry_run
          )
        if item.lineup is not None and (
          "export" in result.executed_phases
          or (result.dry_run and "match" in result.executed_phases)
        ):
          _print_coverage_summary(
            item.lineup,
            item.mappings,
            item.report_path,
            lu_cfg,
            dry_run=result.dry_run,
          )
        if (
          item.xtream_result is not None and "export" in result.executed_phases
        ):
          is_last = idx == len(run_items) - 1
          _print_xtream_panel(
            item.xtream_result,
            epg_sync_status=result.epg_sync_status if is_last else None,
          )
      return 0

    if result.lineup_result is not None and "lineup" in result.executed_phases:
      _print_lineup_panel(result.lineup_result, cfg, dry_run=result.dry_run)

    if (
      result.catalog_result is not None and "catalog" in result.executed_phases
    ):
      _print_catalog_panel(result.catalog_result, cfg, dry_run=result.dry_run)

    if (
      result.mapping_doc is not None
      and result.mapping_path is not None
      and "match" in result.executed_phases
    ):
      _print_mapping_panel(
        result.mapping_doc,
        result.mapping_path,
        saved=result.mapping_saved,
      )

    if result.mapping_doc is not None and (
      "validate" in result.executed_phases
      or result.validation_skipped_reason is not None
    ):
      only_changed = False if opts.reprobe_all else cfg.validation.only_changed
      _print_validation_panel(
        result.mapping_doc,
        result.validation_probed_streams,
        result.validation_would_probe_slots,
        dry_run=result.dry_run,
        only_changed=only_changed,
        skipped_reason=result.validation_skipped_reason,
      )

    if result.lineup is not None and (
      "export" in result.executed_phases
      or (result.dry_run and "match" in result.executed_phases)
    ):
      _print_coverage_summary(
        result.lineup,
        result.mappings,
        result.report_path,
        cfg,
        dry_run=result.dry_run,
      )

    if result.xtream_result is not None and "export" in result.executed_phases:
      _print_xtream_panel(
        result.xtream_result, epg_sync_status=result.epg_sync_status
      )

    return 0


async def _execute_cli_test_email(args: argparse.Namespace) -> int:
  cfg = load_config(args.config)
  with _configure_cli_logging(cfg, args):
    mailer = SmtpMailer(cfg.email)

    if args.dry_run:
      verified = await mailer.verify()
      if not args.quiet:
        auth_label = verified.authenticated_user or "(unauthenticated)"
        env_line = (
          f"[bold]Envelope From:[/bold] {verified.envelope_from}\n"
          if verified.envelope_from
          and verified.envelope_from != verified.from_address
          else ""
        )
        console.print(
          Panel.fit(
            f"[bold]SMTP Server:[/bold]   {verified.smtp_host}:{verified.smtp_port}\n"
            f"[bold]TLS Mode:[/bold]      {verified.tls_mode}\n"
            f"[bold]Auth Username:[/bold] {auth_label}\n"
            f"{env_line}"
            f"[bold]Sender (From):[/bold] {verified.from_address}\n"
            f"[bold green]Result:[/bold green]        TLS + SMTP AUTH + NOOP ({verified.noop_code}) succeeded (no email sent)",
            title="Bellhop — Outbound Email Verification (`bellhop test-email --dry-run`)",
            border_style="green",
          )
        )
      return 0

    recipient = (args.recipient or "").strip() or (
      cfg.accounts[0].email if cfg.accounts else ""
    )
    if not recipient:
      raise MailerConfigError(
        "No recipient email specified and no accounts configured."
      )

    envelope_addr, from_addr = cfg.email.resolve_senders()
    env_differs = envelope_addr != from_addr
    env_text_line = f"Envelope From: {envelope_addr}\n" if env_differs else ""
    env_html_line = (
      f"<strong>Envelope From:</strong> {html.escape(envelope_addr)}<br>"
      if env_differs
      else ""
    )

    subject = "Bellhop — Outbound Email Test"
    text_body = (
      "This is a test message from your Bellhop server confirming that "
      "outbound SMTP email delivery is working.\n\n"
      f"SMTP Host: {cfg.email.smtp_host}:{cfg.email.smtp_port} ({cfg.email.tls_mode})\n"
      f"{env_text_line}"
      f"From: {from_addr}\n"
    )
    html_body = (
      "<p>This is a test message from your <strong>Bellhop</strong> server "
      "confirming that outbound SMTP email delivery is working.</p>"
      f"<p><strong>SMTP Host:</strong> {html.escape(cfg.email.smtp_host)}:"
      f"{cfg.email.smtp_port} ({html.escape(cfg.email.tls_mode)})<br>"
      f"{env_html_line}"
      f"<strong>From:</strong> {html.escape(from_addr)}</p>"
    )
    sent = await mailer.send(
      to_address=recipient,
      subject=subject,
      text_body=text_body,
      html_body=html_body,
    )
    if not args.quiet:
      sent_env_line = (
        f"[bold]Envelope From:[/bold] {sent.envelope_from}\n"
        if env_differs
        else ""
      )
      console.print(
        Panel.fit(
          f"[bold]Recipient:[/bold]     {sent.to_address}\n"
          f"[bold]From:[/bold]          {sent.from_header}\n"
          f"{sent_env_line}"
          f"[bold]SMTP Server:[/bold]   {sent.smtp_host}:{sent.smtp_port}\n"
          f"[bold]TLS Mode:[/bold]      {sent.tls_mode}\n"
          f"[bold]Message-ID:[/bold]    {sent.message_id}",
          title="Bellhop — Outbound Test Email Sent (`bellhop test-email`)",
          border_style="green",
        )
      )
    return 0


def main(argv: list[str] | None = None) -> int:
  """Execute the `bellhop` CLI entry point and return an OS exit status code."""
  os.umask(0o077)
  raw_argv = list(sys.argv[1:] if argv is None else argv)
  # Default to `run` subcommand when invoked as bare `bellhop` or `bellhop
  # --skip validate`
  if not raw_argv or raw_argv[0] not in {
    "run",
    "serve",
    "test-email",
    "-h",
    "--help",
  }:
    raw_argv = ["run", *raw_argv]

  parser = build_parser()
  args = parser.parse_args(raw_argv)

  try:
    if args.command == "serve":
      return asyncio.run(_execute_cli_serve(args))
    if args.command == "test-email":
      return asyncio.run(_execute_cli_test_email(args))
    return asyncio.run(_execute_cli_run(args))
  except (
    XtreamError,
    LineupRetrieverError,
    PipelineConfigError,
    MailerError,
  ) as exc:
    console.print(f"[bold red]Error:[/bold red] {exc}")
    return 2
  except FileNotFoundError as exc:
    console.print(f"[bold red]File Not Found:[/bold red] {exc}")
    return 2
  except KeyboardInterrupt:
    console.print("\n[yellow]Interrupted by user.[/yellow]")
    return 130


if __name__ == "__main__":
  sys.exit(main())

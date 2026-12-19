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

from bellhop import __version__
from bellhop.cli_ui import (
  _CliPipelineProgress,
  print_global_run_panels,
  print_lineup_panel,
  print_lineup_run_panels,
  print_rule_diagnostics_panel,
  print_warning_panel,
  render_serve_banner,
)
from bellhop.common.ipc import PipelineLockBusyError
from bellhop.common.logging_utils import (
  VALID_LOG_LEVELS,
  BellhopLogManager,
  LoggingConfig,
  setup_logging,
)
from bellhop.common.mailer import MailerConfigError, MailerError, SmtpMailer
from bellhop.config import AppConfig, ConfigManager, load_config
from bellhop.pipeline.lineup_retriever import LineupRetrieverError
from bellhop.pipeline.matching import MatcherStrictError
from bellhop.pipeline.runner import (
  LineupRunItem,
  PipelineConfigError,
  PipelineRunner,
  PipelineRunOptions,
  PipelineRunResult,
  parse_phase_tokens,
  parse_refresh_targets,
  resolve_active_phases,
)
from bellhop.serve import UnifiedServeServer, check_startup_data_freshness
from bellhop.xtream.client import XtreamError

console = Console()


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
    help=(
      "Bypass cache TTLs on this run (`all` if omitted, or "
      "`lineup`, `catalog`, `logos`, `epg`)."
    ),
  )
  parser.add_argument(
    "--validate",
    action="store_true",
    help=(
      "Force-enable Phase (4) `validate` on this run even when "
      "`pipeline.validation.enabled: false` in config.yaml."
    ),
  )
  parser.add_argument(
    "--reprobe-all",
    action="store_true",
    help=(
      "In `validate` phase, ignore probe age policies and reprobe all "
      "matched streams."
    ),
  )
  parser.add_argument(
    "--reset-mapping",
    action="store_true",
    help="In `match` phase, ignore existing channel_mapping.json and rebuild from scratch.",
  )
  parser.add_argument(
    "--reprobe-channel",
    default=None,
    metavar="CHANNEL_ID",
    help=(
      "Probe all candidate streams for one channel (ignoring age caps) and "
      "refresh exports without overwriting last_run.json."
    ),
  )
  parser.add_argument(
    "--reprobe-failed",
    action="store_true",
    help=(
      "Probe all candidate streams for currently failed channels (ignoring "
      "age caps) and fast-export updated bundles."
    ),
  )
  parser.add_argument(
    "--failover-channel",
    default=None,
    help=argparse.SUPPRESS,
  )
  parser.add_argument(
    "--failed-sids",
    default="",
    help=argparse.SUPPRESS,
  )
  parser.add_argument(
    "--active-sid",
    type=int,
    default=None,
    help=argparse.SUPPRESS,
  )
  parser.add_argument(
    "--result-json",
    type=Path,
    default=None,
    help=argparse.SUPPRESS,
  )
  _add_verbosity_args(
    parser,
    quiet_help="Quiet output (suppress summary panels; ideal for unattended scheduled runs).",
  )


def _format_version_string() -> str:
  rev = os.environ.get("BELLHOP_BUILD_REVISION", "").strip()
  if rev and rev.lower() != "unknown":
    dirty = rev.endswith("-dirty")
    base = rev[: -len("-dirty")] if dirty else rev
    short_rev = f"{base[:7]}-dirty" if dirty else base[:7]
    return f"%(prog)s {__version__} ({short_rev})"
  return f"%(prog)s {__version__}"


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
  parser.add_argument(
    "-V",
    "--version",
    action="version",
    version=_format_version_string(),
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
      startup_warnings = check_startup_data_freshness(cfg)
      if startup_warnings:
        print_warning_panel(
          console, "Startup Data Freshness Warnings", startup_warnings
        )
      console.print(render_serve_banner(server, cfg, xt_snap, log_mgr))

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


def _parse_sid_csv(raw: str) -> tuple[int, ...]:
  sids: list[int] = []
  for tok in str(raw or "").split(","):
    cleaned = tok.strip()
    if not cleaned:
      continue
    if not cleaned.isdigit():
      raise PipelineConfigError(f"Invalid stream ID in --failed-sids: {tok!r}.")
    sid = int(cleaned)
    if sid > 0 and sid not in sids:
      sids.append(sid)
  return tuple(sids)


def _parse_targeted_cli_args(
  args: argparse.Namespace,
) -> tuple[
  str | None, str | None, bool, tuple[int, ...], int | None, Path | None
]:
  """Validate targeted CLI flags and reject blank or orphaned arguments."""
  reprobe_cid: str | None = None
  if args.reprobe_channel is not None:
    cleaned = args.reprobe_channel.strip()
    if not cleaned:
      raise PipelineConfigError(
        "`--reprobe-channel` requires a non-empty channel ID."
      )
    reprobe_cid = cleaned

  failover_cid: str | None = None
  if args.failover_channel is not None:
    cleaned = args.failover_channel.strip()
    if not cleaned:
      raise PipelineConfigError(
        "`--failover-channel` requires a non-empty channel ID."
      )
    failover_cid = cleaned

  reprobe_failed = bool(args.reprobe_failed)
  if (args.failed_sids or args.active_sid is not None) and not failover_cid:
    raise PipelineConfigError(
      "`--failed-sids` and `--active-sid` require `--failover-channel`."
    )
  if args.active_sid is not None and args.active_sid <= 0:
    raise PipelineConfigError("`--active-sid` must be a positive integer.")
  if args.result_json is not None and not (reprobe_cid or failover_cid):
    raise PipelineConfigError(
      "`--result-json` requires `--reprobe-channel` or `--failover-channel`."
    )

  exclusive_flags = sum(
    bool(flag)
    for flag in (
      reprobe_cid,
      failover_cid,
      reprobe_failed,
      args.reset_mapping,
      args.reprobe_all,
    )
  )
  if (reprobe_cid or failover_cid or reprobe_failed) and exclusive_flags > 1:
    raise PipelineConfigError(
      "Cannot combine --reprobe-channel, --reprobe-failed, or "
      "--failover-channel with --reset-mapping, --reprobe-all, or each other."
    )
  if (reprobe_cid or failover_cid or reprobe_failed) and (
    args.phases
    or args.skip_phases
    or args.force_refresh is not None
    or args.validate
  ):
    raise PipelineConfigError(
      "Cannot combine --reprobe-channel, --reprobe-failed, or "
      "--failover-channel with --phase, --skip, --force-refresh, or "
      "--validate."
    )

  failed_sids = _parse_sid_csv(args.failed_sids) if failover_cid else ()
  return (
    reprobe_cid,
    failover_cid,
    reprobe_failed,
    failed_sids,
    args.active_sid,
    args.result_json,
  )


async def _execute_cli_run(args: argparse.Namespace) -> int:
  cfg = load_config(args.config)
  with _configure_cli_logging(cfg, args):
    (
      reprobe_cid,
      failover_cid,
      reprobe_failed,
      failed_sids,
      active_sid,
      result_json_path,
    ) = _parse_targeted_cli_args(args)

    if reprobe_failed:
      opts = PipelineRunOptions(
        dry_run=bool(args.dry_run),
        reprobe_failed=True,
      )
      runner = PipelineRunner(cfg)
      with _CliPipelineProgress(console, enabled=not args.quiet) as progress:
        res = await runner.run(opts, on_progress=progress.callback)
      if not args.quiet:
        suffix = (
          f" [{res.validation_skipped_reason}]"
          if res.validation_skipped_reason
          else ""
        )
        console.print(
          f"Rescanned failed channels in {res.duration_sec:.2f}s "
          f"(probed={res.validation_probed_streams}/{res.validation_due_streams}, "
          f"ok={res.validation_probed_ok}, "
          f"failed={res.validation_probed_failed}){suffix}."
        )
      return 0

    if reprobe_cid or failover_cid:
      opts = PipelineRunOptions(
        dry_run=bool(args.dry_run),
        failover_channel_id=failover_cid,
        failover_failed_sids=failed_sids,
        failover_active_sid=active_sid,
        reprobe_channel_id=reprobe_cid,
        result_json_path=result_json_path,
      )
      runner = PipelineRunner(cfg)
      res = await runner.run(opts)
      if not args.quiet:
        label = (
          f"Rescanned channel {reprobe_cid}"
          if reprobe_cid
          else f"Applied failover for {failover_cid}"
        )
        suffix = (
          f" [{res.validation_skipped_reason}]"
          if res.validation_skipped_reason
          else ""
        )
        console.print(
          f"{label} in {res.duration_sec:.2f}s "
          f"(probed={res.validation_probed_streams}, "
          f"ok={res.validation_probed_ok}, "
          f"failed={res.validation_probed_failed}){suffix}."
        )
      return 0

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
      validate=bool(args.validate),
    )

    active_phases, _skipped = resolve_active_phases(
      cfg,
      include_phases=opts.phases or None,
      skip_phases=opts.skip_phases or None,
      force_validate=opts.validate,
    )
    if not active_phases:
      if not args.quiet:
        console.print(
          "[yellow]No active phases selected after applying --phase / --skip.[/yellow]"
        )
      return 0

    runner = PipelineRunner(cfg)

    with _CliPipelineProgress(console, enabled=not args.quiet) as progress_ui:
      result: PipelineRunResult = await runner.run(
        opts, on_progress=progress_ui.callback
      )

    if args.quiet:
      return 0

    if cfg.config_warnings:
      print_warning_panel(
        console, "Configuration Warnings", list(cfg.config_warnings)
      )
    if result.rule_diagnostics:
      print_rule_diagnostics_panel(console, result.rule_diagnostics)

    if len(result.lineup_runs) > 1:
      run_items = list(result.lineup_runs.values())
      print_global_run_panels(
        console, result, cfg, reprobe_all=opts.reprobe_all
      )
      for idx, item in enumerate(run_items):
        lu_cfg = cfg.for_lineup(item.key)
        console.rule(
          f"[bold cyan]Lineup: {item.label or item.key} [{item.key}][/bold cyan]"
        )
        print_lineup_run_panels(
          console,
          item,
          lu_cfg,
          result,
          is_last=(idx == len(run_items) - 1),
          show_lineup_panel=True,
        )
      return 0

    primary_item = (
      next(iter(result.lineup_runs.values()))
      if result.lineup_runs
      else LineupRunItem(
        key=cfg.default_lineup,
        label=cfg.lineup.label,
        lineup_result=result.lineup_result,
        lineup=result.lineup,
        mapping_doc=result.mapping_doc,
        mapping_path=result.mapping_path,
        mapping_saved=result.mapping_saved,
        mappings=result.mappings,
        report_path=result.report_path,
        xtream_result=result.xtream_result,
      )
    )
    if (
      primary_item.lineup_result is not None
      and "lineup" in result.executed_phases
    ):
      print_lineup_panel(
        console, primary_item.lineup_result, cfg, dry_run=result.dry_run
      )
    print_global_run_panels(console, result, cfg, reprobe_all=opts.reprobe_all)
    print_lineup_run_panels(
      console,
      primary_item,
      cfg,
      result,
      is_last=True,
      show_lineup_panel=False,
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
    "-V",
    "--version",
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
  except PipelineLockBusyError as exc:
    console.print(f"[bold red]Pipeline Busy:[/bold red] {exc}")
    return 3
  except (
    XtreamError,
    LineupRetrieverError,
    PipelineConfigError,
    MailerError,
  ) as exc:
    console.print(f"[bold red]Error:[/bold red] {exc}")
    return 2
  except MatcherStrictError as exc:
    console.print(f"[bold red]Strict Matcher Error:[/bold red] {exc}")
    return 1
  except FileNotFoundError as exc:
    console.print(f"[bold red]File Not Found:[/bold red] {exc}")
    return 2
  except ValueError as exc:
    console.print(f"[bold red]Configuration Error:[/bold red] {exc}")
    return 2
  except KeyboardInterrupt:
    console.print("\n[yellow]Interrupted by user.[/yellow]")
    return 130


if __name__ == "__main__":
  sys.exit(main())

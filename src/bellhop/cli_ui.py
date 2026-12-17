"""Rich console panels, banners, and live progress UI for `bellhop` CLI."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import TracebackType

from rich.console import Console
from rich.markup import escape as escape_markup
from rich.panel import Panel
from rich.progress import (
  BarColumn,
  MofNCompleteColumn,
  Progress,
  SpinnerColumn,
  TaskID,
  TextColumn,
  TimeElapsedColumn,
  TimeRemainingColumn,
)
from rich.table import Column, Table

from bellhop.common.api_contracts import EpgStatusDict
from bellhop.common.http_utils import build_access_urls, redact_url_secrets
from bellhop.common.ipc import IpcReloadAck
from bellhop.common.logging_utils import (
  BellhopLogManager,
  LoggingConfig,
  LogStreamName,
)
from bellhop.config import AppConfig, ValidationAgePolicy
from bellhop.logos import LogoSyncStats
from bellhop.pipeline.catalog_fetcher import CatalogFetchResult
from bellhop.pipeline.lineup_loader import CableLineup
from bellhop.pipeline.lineup_retriever import LineupRetrievalResult
from bellhop.pipeline.mapping_state import MappingDocument
from bellhop.pipeline.matching import RuleDiagnostic
from bellhop.pipeline.models import (
  MappedChannel,
  PipelineProgressCallback,
  PipelineProgressEvent,
)
from bellhop.pipeline.runner import (
  LineupRunItem,
  PipelineRunResult,
)
from bellhop.pipeline.semantic_grouping import resolve_emitted_groups_and_dedup
from bellhop.pipeline.xtream_exporter import XtreamExportResult
from bellhop.serve import UnifiedServeServer
from bellhop.xtream.server import XtreamExportSnapshot

_STAGE_LABELS: dict[str, str] = {
  "lineup": "Lineup",
  "group": "Group",
  "catalog": "Catalog",
  "match": "Match",
  "validate": "Validate",
  "logos": "Logos",
  "export": "Export",
}


def _format_duration(seconds: float) -> str:
  total_sec = max(0, int(seconds))
  hours, rem = divmod(total_sec, 3600)
  mins, secs = divmod(rem, 60)
  if hours > 0:
    return f"{hours}:{mins:02d}:{secs:02d}"
  return f"{mins:02d}:{secs:02d}"


@dataclass(slots=True)
class _NonTtyTaskState:
  started_at: float
  last_log_at: float
  last_log_completed: int
  last_detail: str


class _CliPipelineProgress:
  """Render live pipeline progress for both interactive TTY & log streams."""

  def __init__(
    self,
    target_console: Console,
    *,
    enabled: bool = True,
    log_interval_sec: float = 15.0,
    clock: Callable[[], float] = time.monotonic,
  ) -> None:
    self._console = target_console
    self._enabled = enabled
    self._log_interval_sec = max(0.0, log_interval_sec)
    self._clock = clock
    self._run_started_at = clock()
    self._progress: Progress | None = None
    self._tty_tasks: dict[tuple[str, str], TaskID] = {}
    self._non_tty_tasks: dict[tuple[str, str], _NonTtyTaskState] = {}

  @property
  def callback(self) -> PipelineProgressCallback | None:
    return self._handle_event if self._enabled else None

  def __enter__(self) -> _CliPipelineProgress:
    self._run_started_at = self._clock()
    if self._enabled and self._console.is_terminal:
      self._progress = Progress(
        SpinnerColumn(),
        TextColumn("[bold cyan]{task.fields[stage]:<8}[/bold cyan]"),
        TextColumn(
          "[progress.description]{task.description}",
          table_column=Column(ratio=1, no_wrap=True, overflow="ellipsis"),
        ),
        BarColumn(bar_width=16),
        MofNCompleteColumn(),
        TimeElapsedColumn(),
        TimeRemainingColumn(),
        console=self._console,
        transient=False,
        expand=True,
      )
      self._progress.__enter__()
    return self

  def __exit__(
    self,
    exc_type: type[BaseException] | None,
    exc_val: BaseException | None,
    exc_tb: TracebackType | None,
  ) -> None:
    if self._progress is not None:
      self._progress.__exit__(exc_type, exc_val, exc_tb)
      self._progress = None

  def _handle_event(self, event: PipelineProgressEvent) -> None:
    if not self._enabled:
      return
    if self._progress is not None:
      self._update_tty(event)
    else:
      self._emit_non_tty(event)

  def _update_tty(self, event: PipelineProgressEvent) -> None:
    assert self._progress is not None
    key = (event.stage, event.message)
    msg_esc = escape_markup(event.message)
    desc = (
      f"{msg_esc} — {escape_markup(event.detail)}" if event.detail else msg_esc
    )
    task_id = self._tty_tasks.get(key)
    if task_id is None:
      init_total = (
        1 if (event.finished and event.total is None) else event.total
      )
      init_completed = (
        1
        if (event.finished and event.total is None)
        else (event.completed or 0)
      )
      stage_lbl = _STAGE_LABELS.get(event.stage, event.stage.title())
      task_id = self._progress.add_task(
        desc,
        total=init_total,
        completed=init_completed,
        stage=stage_lbl,
      )
      self._tty_tasks[key] = task_id
      if event.finished and init_total == 0:
        self._progress.stop_task(task_id)
      return

    if event.finished and event.total is None:
      self._progress.update(task_id, description=desc, total=1, completed=1)
    elif event.total is not None:
      done_val = (
        event.completed
        if event.completed is not None
        else (event.total if event.finished else None)
      )
      self._progress.update(
        task_id,
        description=desc,
        total=event.total,
        completed=done_val,
      )
      if event.finished and event.total == 0:
        self._progress.stop_task(task_id)
    else:
      self._progress.update(task_id, description=desc)

  def _emit_non_tty(self, event: PipelineProgressEvent) -> None:
    now = self._clock()
    key = (event.stage, event.message)
    state = self._non_tty_tasks.get(key)
    if state is None:
      state = _NonTtyTaskState(
        started_at=now,
        last_log_at=now,
        last_log_completed=event.completed or 0,
        last_detail=event.detail,
      )
      self._non_tty_tasks[key] = state
      should_emit = True
    elif event.finished:
      should_emit = True
    elif (
      event.completed is not None
      and event.total is not None
      and event.total > 0
    ):
      step = (
        min(20, max(1, event.total // 10))
        if event.stage == "validate"
        else max(1, event.total // 10)
      )
      interval_due = (now - state.last_log_at) >= self._log_interval_sec
      milestone_due = (
        event.completed > state.last_log_completed
        and (event.completed - state.last_log_completed) >= step
        and (now - state.last_log_at) >= 1.0
      )
      should_emit = interval_due or milestone_due
    elif event.completed is None:
      should_emit = event.detail != state.last_detail
    else:
      should_emit = False

    if not should_emit:
      return

    state.last_log_at = now
    if event.completed is not None:
      state.last_log_completed = event.completed
    state.last_detail = event.detail

    run_elapsed = max(0.0, now - self._run_started_at)
    task_elapsed = max(0.0, now - state.started_at)
    count_part = ""
    if event.completed is not None and event.total is not None:
      if event.total > 0:
        pct = int((event.completed * 100) // event.total)
        eta_str = ""
        if 0 < event.completed < event.total and task_elapsed >= 2.0:
          eta_sec = (
            task_elapsed * (event.total - event.completed) / event.completed
          )
          eta_str = f", ETA {_format_duration(eta_sec)}"
        count_part = f" {event.completed}/{event.total} ({pct}%{eta_str})"
      else:
        count_part = " 0/0"

    detail_part = f" — {event.detail}" if event.detail else ""
    line = (
      f"[{_format_duration(run_elapsed)}] {event.stage}: "
      f"{event.message}{count_part}{detail_part}"
    )
    self._console.print(line, markup=False, highlight=False)
    flush_fn = getattr(self._console.file, "flush", None)
    if callable(flush_fn):
      flush_fn()


def print_lineup_panel(
  out: Console, res: LineupRetrievalResult, cfg: AppConfig, *, dry_run: bool
) -> None:
  """Render Phase (1) Schedules Direct lineup summary panel."""
  lu = res.lineup
  raw_lu = res.raw_lineup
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
  if lu is not None:
    provider = lu.provider
    market = lu.market
    postal = lu.postal_prefix
    slots_line = (
      f"{lu.total_dial_positions} total dial numbers "
      f"({len(lu.channels)} lineup slots)"
    )
  else:
    provider = raw_lu.provider
    market = raw_lu.market
    postal = raw_lu.postal_prefix
    map_cnt = len(raw_lu.raw_payload.get("map") or ())
    st_cnt = len(raw_lu.raw_payload.get("stations") or ())
    slots_line = f"{map_cnt} raw dial map entries ({st_cnt} SD stations)"
  out.print(
    Panel.fit(
      f"[bold]Lineup ID:[/bold]           {res.lineup_id.raw_id} "
      f"(country={res.lineup_id.country}, headend={res.lineup_id.headend})\n"
      f"[bold]Provider / Market:[/bold]   {provider} — {market} (Postal: {postal})\n"
      f"[bold]Guide Slots:[/bold]         {slots_line}\n"
      f"[bold]Lineup Diff:[/bold]         +{len(diff.added_chnos)} added, "
      f"-{len(diff.removed_chnos)} removed, ~{len(diff.modified_chnos)} modified\n"
      f"[bold]Source:[/bold]              {src}\n"
      f"[bold]State Snapshot:[/bold]      {snap_note}",
      title="Phase (1) — Lineup Retrieval (`lineup`)",
      border_style="cyan",
    )
  )


def _format_exp_date(exp_date: str | None) -> str:
  cleaned = (exp_date or "").strip()
  if not cleaned:
    return "Unlimited / None"
  if cleaned.isdigit() and int(cleaned) > 0:
    try:
      dt = datetime.fromtimestamp(int(cleaned), tz=timezone.utc)
      return dt.strftime("%Y-%m-%d %H:%M UTC")
    except (OverflowError, OSError, ValueError):
      return cleaned
  return cleaned


def print_catalog_panel(
  out: Console, res: CatalogFetchResult, cfg: AppConfig, *, dry_run: bool
) -> None:
  """Render Phase (2) IPTV catalog summary panel."""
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
  out.print(
    Panel.fit(
      f"[bold]Account:[/bold]          {escape_markup(acc.username)}  |  "
      f"[bold]Status:[/bold] {escape_markup(acc.status)}  |  "
      f"[bold]Expires:[/bold] {escape_markup(_format_exp_date(acc.exp_date))}\n"
      f"[bold]Connections:[/bold]      {acc.active_connections} active / {acc.max_connections} max\n"
      f"[bold]Categories:[/bold]       {len(res.catalog.categories)}  |  "
      f"[bold]Live Streams:[/bold] {len(res.catalog.streams):,}\n"
      f"[bold]Daily Diff:[/bold]       +{len(d.added_stream_ids):,} added, "
      f"-{len(d.removed_stream_ids):,} removed, ~{len(d.renamed_stream_ids):,} renamed\n"
      f"[bold]Source:[/bold]           {src}\n"
      f"[bold]State Snapshot:[/bold]   {snap_note}",
      title="Phase (2) — IPTV Catalog Fetch (`catalog`)",
      border_style="cyan",
    )
  )


def print_warning_panel(out: Console, title: str, lines: list[str]) -> None:
  """Render a yellow warning bullet panel when `lines` is non-empty."""
  if not lines:
    return
  body = "\n".join(f"[yellow]•[/yellow] {escape_markup(msg)}" for msg in lines)
  out.print(Panel.fit(body, title=title, border_style="yellow"))


def print_rule_diagnostics_panel(
  out: Console, diagnostics: tuple[RuleDiagnostic, ...]
) -> None:
  """Render matcher rule diagnostic warnings."""
  if not diagnostics:
    return
  lines = [
    f"[{d.source}:{d.kind}] {d.message or d.rule_id}" for d in diagnostics
  ]
  print_warning_panel(out, "Matcher Rule Diagnostics", lines)


def print_mapping_panel(
  out: Console, doc: MappingDocument, mapping_path: Path, *, saved: bool
) -> None:
  """Render Phase (3) two-sided channel matcher summary panel."""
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
  sa_state = "cached" if s.side_a_cache_hit else "recomputed"
  sb_state = "cached" if s.side_b_cache_hit else "recomputed"
  fp_note = f", path={s.fast_path}" if s.fast_path else ""
  url_note = (
    f"\n[bold]URL Invalidated:[/bold]    {s.url_invalidated_streams} probe(s)"
    if s.url_invalidated_streams > 0
    else ""
  )

  out.print(
    Panel.fit(
      f"[bold]Mode:[/bold]                {run_mode}\n"
      f"[bold]Two-Sided Cache:[/bold]     Side A={sa_state}, Side B={sb_state}{fp_note}\n"
      f"[bold]Lineup ID:[/bold]           {doc.lineup_id} ({doc.provider} — {doc.market})\n"
      f"[bold]Matched Slots:[/bold]       [green]{s.matched_slots}[/green] / {s.total_lineup_slots}\n"
      f"[bold]Slot Changes:[/bold]        +{s.new_slots} new, ={s.unchanged_slots} unchanged, "
      f"↑{s.upgraded_slots} upgraded, ↻{s.replaced_missing_slots + s.replaced_invalid_slots} replaced, "
      f"~{s.candidates_updated_slots} alts updated, -{len(s.removed_lineup_chnos)} pruned\n"
      f"[bold]Candidate Pool:[/bold]      [bold yellow]{s.unique_candidate_streams:,}[/bold yellow] unique streams "
      f"selected from {s.raw_catalog_streams:,} raw channels ([green]{reduction:.1f}% reduction[/green])"
      f"{url_note}\n"
      f"[bold]Mapping State File:[/bold]  {persisted_label}",
      title="Phase (3) — Two-Sided Channel Matcher (`match`)",
      border_style="cyan",
    )
  )


def _format_age_policy(policy: ValidationAgePolicy) -> str:
  max_label = (
    "inf" if policy.max_age_hours is None else f"{policy.max_age_hours:g}h"
  )
  return f"{policy.min_age_hours:g}h / {max_label}"


def print_validation_panel(
  out: Console,
  doc: MappingDocument,
  probed_unique: int,
  would_probe_slots: int,
  *,
  dry_run: bool,
  due_streams: int = 0,
  policy_summary: str = "",
  skipped_reason: str | None = None,
) -> None:
  """Render Phase (4) candidate stream validation summary panel."""
  valid_channels = sum(
    1 for sl in doc.channels.values() if sl.preferred_source == "validated"
  )
  total_channels = len(doc.channels)
  policy_line = (
    f"\n[bold]Age Policy:[/bold]        {policy_summary}"
    if policy_summary
    else ""
  )
  if skipped_reason and probed_unique == 0:
    out.print(
      Panel.fit(
        f"[bold yellow]Auto-Skipped:[/bold yellow]       {skipped_reason} (implicit `--skip validate`)\n"
        f"[bold]Streams Deferred:[/bold]   {due_streams} due streams across {would_probe_slots} channels\n"
        f"[bold]Currently Verified:[/bold] {valid_channels} / {total_channels} channels"
        f"{policy_line}",
        title="Phase (4) — Candidate Stream Validation (`validate`)",
        border_style="yellow",
      )
    )
  elif skipped_reason:
    out.print(
      Panel.fit(
        f"[bold yellow]Paused Mid-Run:[/bold yellow]     {skipped_reason}\n"
        f"[bold]Unique Candidate Streams Probed:[/bold] {probed_unique} / {due_streams} due\n"
        f"[bold green]Currently Verified:[/bold green] {valid_channels} / {total_channels} channels"
        f"{policy_line}",
        title="Phase (4) — Candidate Stream Validation (`validate`)",
        border_style="yellow",
      )
    )
  elif dry_run:
    out.print(
      Panel.fit(
        f"[bold yellow]Dry-Run Mode:[/bold yellow]       No live stream connections opened\n"
        f"[bold]Streams Queued:[/bold]     {due_streams} due streams across {would_probe_slots} channels\n"
        f"[bold]Currently Verified:[/bold] {valid_channels} / {total_channels} channels"
        f"{policy_line}",
        title="Phase (4) — Candidate Stream Validation (`validate`)",
        border_style="yellow",
      )
    )
  else:
    out.print(
      Panel.fit(
        f"[bold]Streams Due:[/bold]                     {due_streams} across {would_probe_slots} channels\n"
        f"[bold]Unique Candidate Streams Probed:[/bold] {probed_unique}\n"
        f"[bold green]Validated Active Channels:[/bold green]       {valid_channels} / {total_channels}"
        f"{policy_line}",
        title="Phase (4) — Candidate Stream Validation (`validate`)",
        border_style="green",
      )
    )


def print_coverage_summary(
  out: Console,
  lineup: CableLineup,
  mappings: list[MappedChannel],
  report_path: Path | None,
  cfg: AppConfig,
  *,
  dry_run: bool,
) -> None:
  """Render per-category coverage table and Phase (5) diagnostics panel."""
  _ = cfg
  plan = resolve_emitted_groups_and_dedup(mappings)
  groups: dict[str, list[MappedChannel]] = {}
  for m in mappings:
    grp = m.channel.group.strip() or "Broadcast & Networks"
    groups.setdefault(grp, []).append(m)

  table = Table(
    title=f"{lineup.provider} ({lineup.market}) [{lineup.lineup_id}] — Lineup Coverage"
  )
  table.add_column("Channel Group", style="bold")
  table.add_column("Active", style="green", justify="right")
  table.add_column("Unmatched", style="red", justify="right")
  table.add_column("Total", justify="right")

  ordered_group_names = [g for g in plan.semantic_categories if g in groups]
  for g in groups:
    if g not in ordered_group_names:
      ordered_group_names.append(g)

  for grp_name in ordered_group_names:
    items = groups[grp_name]
    active = sum(1 for m in items if m.selected is not None)
    unmatched = sum(1 for m in items if m.selected is None)
    table.add_row(grp_name, str(active), str(unmatched), str(len(items)))

  total_slots = len(mappings)
  total_active = sum(1 for m in mappings if m.selected is not None)
  total_distinct = sum(
    1
    for m in mappings
    if m.selected is not None
    and not plan.is_duplicate_by_chno.get(m.channel.chno)
  )
  total_unmatched = sum(1 for m in mappings if m.selected is None)
  pct = (total_active / total_slots * 100.0) if total_slots else 0.0

  table.add_section()
  table.add_row(
    f"[bold]TOTAL ({pct:.1f}%)[/bold]",
    f"[bold green]{total_active}[/bold green]",
    f"[bold red]{total_unmatched}[/bold red]",
    f"[bold]{total_slots}[/bold]",
  )
  out.print(table)

  if dry_run:
    return

  out.print(
    Panel.fit(
      f"[bold cyan]JSON Report:[/bold cyan]     {report_path}\n"
      f"[bold]Matched Slots:[/bold]   {total_active}/{total_slots} ({pct:.1f}%), "
      f"{total_distinct} distinct networks\n"
      f"[bold]Delivery Mode:[/bold]   Full Lineup + deduplicated semantic groups "
      f"served dynamically via `bellhop serve`",
      title="Phase (5) — Lineup Coverage & Diagnostics (`export`)",
      border_style="green",
    )
  )


def print_xtream_panel(
  out: Console,
  res: XtreamExportResult,
  epg_sync_status: EpgStatusDict | None = None,
  logo_stats: LogoSyncStats | None = None,
  ipc_reload_ack: IpcReloadAck | None = None,
) -> None:
  """Render Phase (5) Xtream JSON, EPG, logo cache, and IPC summary panel."""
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

  logo_line = f"[bold]Official Network Logos:[/bold]  {res.channels_with_official_logo} networks enriched with official logos"
  if logo_stats is not None and logo_stats.stations_total > 0:
    logo_line = (
      f"[bold]Official Network Logos:[/bold]  {res.channels_with_official_logo} networks "
      f"(cached={logo_stats.stations_with_local_logo}/{logo_stats.stations_total}, "
      f"dl={logo_stats.downloaded}, reuse={logo_stats.cache_hits}, "
      f"svg={logo_stats.svg_rasterized}, synth={logo_stats.synthesized_variants})"
    )

  ipc_line = ""
  if ipc_reload_ack is not None:
    ipc_line = (
      f"\n[bold cyan]Live Server Reload:[/bold cyan]      "
      f"[bold green]Acknowledged[/bold green] "
      f"({len(ipc_reload_ack.reloaded_lineups)} lineup(s), "
      f"{ipc_reload_ack.epg_programs:,} EPG listings)"
    )

  out.print(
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
      f"{logo_line}"
      f"{ipc_line}",
      title="Phase (5) — Official Xtream JSON & EPG Export (`export` / `epg`)",
      border_style="green",
    )
  )


def print_global_run_panels(
  out: Console,
  result: PipelineRunResult,
  cfg: AppConfig,
  *,
  reprobe_all: bool,
) -> None:
  """Render global (catalog/match/validate) panels for a pipeline run."""
  if result.catalog_result is not None and "catalog" in result.executed_phases:
    print_catalog_panel(out, result.catalog_result, cfg, dry_run=result.dry_run)
  if (
    result.mapping_doc is not None
    and result.mapping_path is not None
    and "match" in result.executed_phases
  ):
    print_mapping_panel(
      out,
      result.mapping_doc,
      result.mapping_path,
      saved=result.mapping_saved,
    )
  if result.mapping_doc is not None and (
    "validate" in result.executed_phases
    or result.validation_skipped_reason is not None
  ):
    policy_summary = (
      "reprobe-all (age policies bypassed)"
      if reprobe_all
      else (
        f"unchanged={_format_age_policy(cfg.validation.unchanged)}, "
        f"failed={_format_age_policy(cfg.validation.failed)}"
      )
    )
    print_validation_panel(
      out,
      result.mapping_doc,
      result.validation_probed_streams,
      result.validation_would_probe_slots,
      dry_run=result.dry_run,
      due_streams=result.validation_due_streams,
      policy_summary=policy_summary,
      skipped_reason=result.validation_skipped_reason,
    )


def print_lineup_run_panels(
  out: Console,
  item: LineupRunItem,
  lu_cfg: AppConfig,
  result: PipelineRunResult,
  *,
  is_last: bool,
  show_lineup_panel: bool = True,
) -> None:
  """Render per-lineup (lineup/coverage/export) panels for a lineup item."""
  if (
    show_lineup_panel
    and item.lineup_result is not None
    and "lineup" in result.executed_phases
  ):
    print_lineup_panel(out, item.lineup_result, lu_cfg, dry_run=result.dry_run)
  if item.lineup is not None and (
    "export" in result.executed_phases
    or (result.dry_run and "match" in result.executed_phases)
  ):
    print_coverage_summary(
      out,
      item.lineup,
      item.mappings,
      item.report_path,
      lu_cfg,
      dry_run=result.dry_run,
    )
  if item.xtream_result is not None and "export" in result.executed_phases:
    print_xtream_panel(
      out,
      item.xtream_result,
      epg_sync_status=result.epg_sync_status if is_last else None,
      logo_stats=result.logo_sync_stats if is_last else None,
      ipc_reload_ack=result.ipc_reload_ack if is_last else None,
    )


def format_logging_summary(cfg: AppConfig, eff_log: LoggingConfig) -> str:
  """Format the active log destinations and level for the startup banner."""
  streams: tuple[LogStreamName, ...] = ("error", "access", "audit")
  parts = [
    f"{name}={eff_log.resolve_destination(name, log_dir=cfg.log_dir, project_root=cfg.project_root)}"
    for name in streams
  ]
  return f"level={eff_log.level} ({', '.join(parts)})"


def render_serve_banner(
  server: UnifiedServeServer,
  cfg: AppConfig,
  xt_snap: XtreamExportSnapshot,
  log_mgr: BellhopLogManager,
) -> Panel:
  """Render the `bellhop serve` startup configuration summary panel."""
  url_lines = ""
  if server.shared_listener:
    urls = build_access_urls(
      server.web_bind_host,
      server.web_port,
      protocol=server.server_protocol,
    )
    url_lines += f"[bold green]Server URL:[/bold green]         [underline]{urls[0]}[/underline]\n"
    for extra_url in urls[1:]:
      url_lines += (
        f"[bold]Local URL:[/bold]          [underline]{extra_url}[/underline]\n"
      )
    url_lines += (
      f"[bold]Bind Address:[/bold]       {server.web_bind_host}:{server.web_port} "
      "(shared Web Guide + Xtream API)\n"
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
    xtream_label = "[yellow]Disabled[/yellow] (`xtream_server.enabled: false`)"
  elif server.xtream_auth_configured:
    xtream_label = (
      f"[bold green]Enabled[/bold green] "
      f"({acct_count} account(s); /player_api.php, /get.php, /xmltv.php, /live/*)"
    )
  else:
    xtream_label = (
      "[yellow]Auth Disabled[/yellow] (configure accounts in credentials.yaml)"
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

  sched_win = cfg.schedule_window()
  if sched_win is not None:
    sched_tz = cfg.schedule.timezone or "local"
    next_str = sched_win.next_run_local.strftime("%Y-%m-%d %H:%M %Z")
    sched_label = (
      f"[bold green]Enabled[/bold green] "
      f"(daily at {cfg.schedule.time} {sched_tz}; next check {next_str})"
    )
  else:
    sched_label = "[yellow]Disabled[/yellow] (`schedule.enabled: false`)"

  return Panel.fit(
    f"{url_lines}"
    f"[bold]Config File:[/bold]        {cfg_label}\n"
    f"[bold]Lineup:[/bold]             {lineup_summary_line}\n"
    f"[bold]Channels Loaded:[/bold]    [cyan]{len(xt_snap.streams)}[/cyan] channels across "
    f"[cyan]{len(xt_snap.categories)}[/cyan] lineup categories\n"
    f"[bold]Web Guide UI:[/bold]       {web_label}\n"
    f"[bold]Xtream Codes API:[/bold]   {xtream_label}\n"
    f"[bold]Auto-Refresh:[/bold]       {sched_label}\n"
    f"[bold]Outbound Email:[/bold]     {email_label}\n"
    f"[bold]Logging:[/bold]            {format_logging_summary(cfg, log_mgr.config)}\n"
    f"{epg_lines}"
    f"[bold]Playlist Source:[/bold]    {server.xtream_app.store.xtream_dir} (auto hot-reloads)",
    title="Bellhop — Unified Web Guide & Xtream API Server (`bellhop serve`)",
    border_style="cyan",
  )

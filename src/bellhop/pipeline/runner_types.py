"""Shared runner constants, phase parsers, dataclasses, and helpers."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from bellhop.common.api_contracts import EpgStatusDict
from bellhop.common.ipc import IpcReloadAck
from bellhop.common.tuner_usage import TunerUsageTracker
from bellhop.config import AppConfig
from bellhop.logos import LogoSyncStats
from bellhop.pipeline.catalog_fetcher import CatalogFetchResult
from bellhop.pipeline.lineup_loader import CableLineup
from bellhop.pipeline.lineup_retriever import LineupRetrievalResult
from bellhop.pipeline.mapping_state import MappingDocument
from bellhop.pipeline.matching import RuleDiagnostic
from bellhop.pipeline.models import (
  LineupChannel,
  MappedChannel,
  PipelineProgressCallback,
  PipelineProgressEvent,
  ProbeResult,
)
from bellhop.pipeline.validator import StreamValidator
from bellhop.pipeline.xtream_exporter import XtreamExportResult
from bellhop.xtream.client import XtreamAccountInfo

ALL_PHASES: tuple[str, ...] = (
  "lineup",
  "catalog",
  "match",
  "validate",
  "export",
)

PHASE_ALIASES: dict[str, tuple[str, ...]] = {
  "1": ("lineup",),
  "lineup": ("lineup",),
  "2": ("catalog",),
  "catalog": ("catalog",),
  "fetch": ("catalog",),
  "3": ("match",),
  "match": ("match",),
  "4": ("validate",),
  "validate": ("validate",),
  "validation": ("validate",),
  "5": ("export",),
  "export": ("export",),
  "xtream": ("export",),
  "epg": ("export",),
  "all": ALL_PHASES,
}

REFRESH_TARGETS = frozenset({"lineup", "catalog", "logos", "epg", "all"})
_DEFAULT_REFRESH_SET = frozenset({"lineup", "catalog", "logos", "epg"})


class PipelineConfigError(ValueError):
  """Raised when invalid phase names or run options are requested."""


def parse_phase_tokens(
  raw_values: list[str] | tuple[str, ...] | None,
) -> list[str]:
  """Expand comma-separated phase names/aliases into canonical order."""
  if not raw_values:
    return []

  expanded: set[str] = set()
  for raw_item in raw_values:
    for token in raw_item.split(","):
      cleaned = token.strip().lower()
      if not cleaned:
        continue
      mapped = PHASE_ALIASES.get(cleaned)
      if mapped is None:
        valid = ", ".join(ALL_PHASES)
        raise PipelineConfigError(
          f"Unknown pipeline phase {token!r}. Valid phases: {valid} (or 1..5)."
        )
      expanded.update(mapped)

  return [p for p in ALL_PHASES if p in expanded]


def parse_refresh_targets(
  raw_values: list[str] | tuple[str, ...] | None,
) -> set[str]:
  """Parse `--force-refresh` targets into valid refresh stage names."""
  if raw_values is None:
    return set()
  if len(raw_values) == 0:
    return set(_DEFAULT_REFRESH_SET)

  targets: set[str] = set()
  for item in raw_values:
    for tok in item.split(","):
      cleaned = tok.strip().lower()
      if not cleaned or cleaned == "all":
        return set(_DEFAULT_REFRESH_SET)
      if cleaned not in REFRESH_TARGETS:
        raise PipelineConfigError(
          f"Unknown refresh target {tok!r}. "
          "Expected: lineup, catalog, logos, epg, or all."
        )
      targets.add(cleaned)
  return targets or set(_DEFAULT_REFRESH_SET)


def resolve_active_phases(
  config: AppConfig,
  *,
  include_phases: list[str] | None = None,
  skip_phases: list[str] | None = None,
  force_validate: bool = False,
) -> tuple[list[str], list[str]]:
  """Return `(active_phases, skipped_phases)` in canonical pipeline order."""
  skipped_req = set(parse_phase_tokens(skip_phases))
  if force_validate and "validate" in skipped_req:
    raise PipelineConfigError(
      "Cannot combine `--validate` with `--skip validate`."
    )

  if include_phases:
    base = parse_phase_tokens(include_phases)
    if force_validate and "validate" not in base:
      base = [p for p in ALL_PHASES if p in {*base, "validate"}]
  else:
    base = ["lineup", "catalog", "match"]
    if config.validation.enabled or force_validate:
      base.append("validate")
    base.append("export")

  active = [p for p in base if p not in skipped_req]
  skipped = [p for p in ALL_PHASES if p not in active]
  return active, skipped


@dataclass(slots=True)
class PipelineRunOptions:
  """Ephemeral execution controls for a single pipeline run."""

  phases: list[str] = field(default_factory=list)
  skip_phases: list[str] = field(default_factory=list)
  dry_run: bool = False
  force_refresh: set[str] = field(default_factory=set)
  reprobe_all: bool = False
  reset_mapping: bool = False
  validate: bool = False
  acquire_lock: bool = True
  notify_serve: bool = True
  failover_channel_id: str | None = None
  failover_failed_sids: tuple[int, ...] = ()
  failover_active_sid: int | None = None
  reprobe_channel_id: str | None = None
  reprobe_failed: bool = False
  result_json_path: Path | None = None


@dataclass(slots=True)
class LineupRunItem:
  """Per-lineup execution artifacts produced during a `PipelineRunner` run."""

  key: str
  label: str = ""
  lineup_result: LineupRetrievalResult | None = None
  lineup: CableLineup | None = None
  mapping_doc: MappingDocument | None = None
  mapping_path: Path | None = None
  mapping_saved: bool = False
  mappings: list[MappedChannel] = field(default_factory=list)
  excluded_channels: list[tuple[LineupChannel, str]] = field(
    default_factory=list
  )
  report_path: Path | None = None
  xtream_result: XtreamExportResult | None = None


@dataclass(slots=True)
class PipelineRunResult:
  """Structured telemetry and artifacts produced by a pipeline run."""

  started_at: str
  finished_at: str
  duration_sec: float
  dry_run: bool
  executed_phases: list[str]
  skipped_phases: list[str]
  lineup_result: LineupRetrievalResult | None = None
  catalog_result: CatalogFetchResult | None = None
  lineup: CableLineup | None = None
  mapping_doc: MappingDocument | None = None
  mapping_path: Path | None = None
  mapping_saved: bool = False
  mappings: list[MappedChannel] = field(default_factory=list)
  validation_probed_streams: int = 0
  validation_probed_ok: int = 0
  validation_probed_failed: int = 0
  validation_would_probe_slots: int = 0
  validation_due_streams: int = 0
  validation_skipped_reason: str | None = None
  report_path: Path | None = None
  xtream_result: XtreamExportResult | None = None
  logo_sync_stats: LogoSyncStats | None = None
  epg_sync_status: EpgStatusDict | None = None
  lineup_runs: dict[str, LineupRunItem] = field(default_factory=dict)
  config_warnings: tuple[str, ...] = ()
  rule_diagnostics: tuple[RuleDiagnostic, ...] = ()
  ipc_reload_ack: IpcReloadAck | None = None


@dataclass(slots=True)
class ValidationSession:
  """Resolved tuner preflight state for live validation and rescan runs."""

  account: XtreamAccountInfo | None
  allowed_concurrency: int | None
  baseline_external: int
  redirect_keys: set[tuple[str, float]]
  skip_reason: str | None
  account_inactive: bool
  active_tracker: TunerUsageTracker | None
  live_xtream: bool
  tuner_url: str

  def build_validator(
    self,
    config: AppConfig,
    custom_validator: StreamValidator | None = None,
  ) -> StreamValidator:
    if custom_validator is not None:
      return custom_validator
    return StreamValidator(
      config,
      self.account,
      tuner_usage=self.active_tracker if self.live_xtream else None,
      tuner_server_url=self.tuner_url,
      initial_concurrency=self.allowed_concurrency,
      baseline_external=self.baseline_external,
      initial_redirect_keys=self.redirect_keys,
    )


def count_probe_deltas(
  due_sids: Iterable[int],
  prev_probes: Mapping[int, ProbeResult],
  shared_probes: Mapping[int, ProbeResult],
) -> tuple[int, int]:
  """Count newly written `(ok, failed)` probe results across `due_sids`."""
  probed_ok = 0
  probed_failed = 0
  for sid in due_sids:
    probe_res = shared_probes.get(sid)
    if probe_res is not None and prev_probes.get(sid) is not probe_res:
      if probe_res.ok:
        probed_ok += 1
      else:
        probed_failed += 1
  return probed_ok, probed_failed


def probe_redact_secret(config: AppConfig) -> str:
  """Return the upstream password secret to redact in persisted probe URLs."""
  pipe_acct = config.pipeline_account
  if config.xtream.server_url and pipe_acct is not None:
    return pipe_acct.upstream_password
  return ""


def emit_progress(
  on_progress: PipelineProgressCallback | None,
  *,
  stage: str,
  message: str,
  completed: int | None = None,
  total: int | None = None,
  detail: str = "",
  finished: bool = False,
) -> None:
  """Emit a structured pipeline progress event when a callback is provided."""
  if on_progress is not None:
    on_progress(
      PipelineProgressEvent(
        stage=stage,
        message=message,
        completed=completed,
        total=total,
        detail=detail,
        finished=finished,
      )
    )

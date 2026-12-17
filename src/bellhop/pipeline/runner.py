"""Reusable 5-phase pipeline runner for CLI and scheduling."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bellhop.common.api_contracts import EpgStatusDict
from bellhop.common.file_utils import write_private_json
from bellhop.common.http_utils import (
  ClientSessionFactory,
  extract_explicit_private_origins,
  redact_url_secrets,
)
from bellhop.common.ipc import (
  BELLHOP_RUN_TRIGGER_ENV,
  IpcReloadAck,
  PipelineLock,
  build_last_run_record,
  notify_serve_reload,
)
from bellhop.common.tuner_usage import TunerUsageTracker
from bellhop.config import AppConfig
from bellhop.epg.sync import (
  build_epg_refresher_from_config,
  build_static_guide_store_from_bundles,
)
from bellhop.epg.xmltv import build_passthrough_xmltv_url
from bellhop.logos import (
  LogoCacheService,
  LogoCandidate,
  LogoSyncConfig,
  LogoSyncStats,
  collect_station_logo_candidates,
  filter_iptv_org_logos,
  merge_logo_candidates,
)
from bellhop.pipeline.catalog_fetcher import (
  CatalogFetchResult,
  fetch_daily_iptv_catalog,
  load_cached_catalog_account,
)
from bellhop.pipeline.iptv_org import IptvOrgStore
from bellhop.pipeline.lineup_loader import CableLineup
from bellhop.pipeline.lineup_retriever import (
  LineupRetrievalResult,
  build_default_provider,
  retrieve_raw_lineup,
  save_projected_lineup_to_snapshot,
)
from bellhop.pipeline.mapping_state import (
  MappingDocument,
  build_validation_plan,
  collect_slot_validation_history,
  extract_probes_from_mapping,
  load_mapping_document,
  load_stream_probe_cache,
  mapping_document_to_mapped_channels,
  reconcile_two_sided_mapping,
  save_mapping_document,
  save_stream_probe_cache,
  sync_mapping_from_probes,
  validate_mapping_candidates,
)
from bellhop.pipeline.matching import (
  LogoInfo,
  MatcherStrictError,
  RuleDiagnostic,
  SideACacheDocument,
  SideACacheEntry,
  ThreeBandMatcher,
  compute_projection_digest,
  load_side_a_cache,
  partition_lineup_filters,
  project_raw_sd_lineup,
  run_side_a_cached,
  run_side_b_cached,
)
from bellhop.pipeline.models import (
  LineupChannel,
  MappedChannel,
  PipelineProgressCallback,
  PipelineProgressEvent,
  ProbeResult,
)
from bellhop.pipeline.playlist import write_report
from bellhop.pipeline.providers import LineupProvider
from bellhop.pipeline.validator import (
  ProgressCallback,
  StreamValidator,
  effective_concurrency,
)
from bellhop.pipeline.xtream_exporter import (
  StagedXtreamExport,
  XtreamExportResult,
  stage_xtream_playlist_and_guide,
)
from bellhop.xtream.client import (
  XtreamAccountInfo,
  make_upstream_tuner_fetcher,
  upstream_tuner_to_account_info,
)

logger = logging.getLogger(__name__)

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


def _lineup_mapping_summary(
  lineup: CableLineup,
  mappings: list[MappedChannel],
  global_doc: MappingDocument,
  *,
  raw_catalog_streams: int,
) -> dict[str, Any]:
  matched_slots = sum(1 for m in mappings if m.selected is not None)
  unique_cand_ids = {c.stream.stream_id for m in mappings for c in m.candidates}
  status_counts = {
    "new": 0,
    "unchanged": 0,
    "upgraded": 0,
    "replaced_missing": 0,
    "replaced_invalid": 0,
    "candidates_updated": 0,
  }
  for ch in lineup.channels:
    slot = global_doc.channels.get(ch.channel_id)
    if slot is not None and slot.change_status in status_counts:
      status_counts[slot.change_status] += 1
  reduction_pct = (
    round((1.0 - len(unique_cand_ids) / raw_catalog_streams) * 100.0, 2)
    if raw_catalog_streams > 0
    else 0.0
  )
  return {
    "was_empty_initial_run": global_doc.last_summary.was_empty_initial_run,
    "total_lineup_slots": len(lineup.channels),
    "matched_slots": matched_slots,
    "unmatched_slots": len(lineup.channels) - matched_slots,
    "new_slots": status_counts["new"],
    "unchanged_slots": status_counts["unchanged"],
    "upgraded_slots": status_counts["upgraded"],
    "replaced_missing_slots": status_counts["replaced_missing"],
    "replaced_invalid_slots": status_counts["replaced_invalid"],
    "candidates_updated_slots": status_counts["candidates_updated"],
    "removed_lineup_chnos": list(global_doc.last_summary.removed_lineup_chnos),
    "removed_channel_ids": list(global_doc.last_summary.removed_channel_ids),
    "unique_candidate_streams": len(unique_cand_ids),
    "raw_catalog_streams": raw_catalog_streams,
    "candidate_reduction_percent": reduction_pct,
  }


def _collect_sd_override_paths(
  config: AppConfig,
  lineup_keys: Sequence[str],
) -> list[Path]:
  paths: list[Path] = []
  seen: set[Path] = set()
  for key in lineup_keys:
    lu_cfg = config.for_lineup(key)
    ov = lu_cfg.lineup.schedules_direct.overrides_file
    if ov is not None:
      resolved = lu_cfg.resolve_path(ov)
      if resolved not in seen:
        seen.add(resolved)
        paths.append(resolved)
  return paths


def _project_and_filter_lineup(
  lu_res: LineupRetrievalResult,
  lu_cfg: AppConfig,
  *,
  side_a: SideACacheDocument,
  matcher: ThreeBandMatcher,
  reset_mapping: bool,
  dry_run: bool,
  on_progress: PipelineProgressCallback | None = None,
) -> tuple[CableLineup, list[tuple[LineupChannel, str]]]:
  proj_digest = compute_projection_digest(lu_res.raw_lineup, side_a)
  if (
    not reset_mapping
    and lu_res.lineup is not None
    and lu_res.projection_digest == proj_digest
    and lu_res.lineup.metadata.get("iptv_org_revision")
    == side_a.iptv_org_revision
  ):
    projected = lu_res.lineup
  else:
    projected = project_raw_sd_lineup(
      lu_res.raw_lineup,
      side_a=side_a,
      matcher=matcher,
      on_progress=on_progress,
    )
    if not dry_run:
      save_projected_lineup_to_snapshot(
        lu_res.snapshot_path,
        lu_res.raw_lineup,
        projected,
        proj_digest,
        diff=lu_res.diff,
        saved_timestamp=lu_res.saved_timestamp or None,
      )
  return partition_lineup_filters(
    projected,
    excluded_channels=lu_cfg.lineup.excluded_channels,
    exclude_audio=lu_cfg.lineup.exclude_audio,
  )


def _format_probe_failure(probe: ProbeResult) -> str:
  """Return a fixed, secret-free failure label safe for Web Guide display."""
  if probe.black_screen:
    return "Black screen detected"
  if probe.audio_language_mismatch:
    return "Audio language mismatch"
  if probe.http_status is not None and probe.http_status >= 400:
    return f"HTTP {probe.http_status}"
  err = (probe.error or "").lower()
  if "offline placeholder" in err:
    return "Offline placeholder stream"
  if "blocked upstream" in err:
    return "Blocked by upstream network policy"
  if "timed out" in err:
    return "Stream read timed out"
  if "hls manifest" in err or (probe.is_hls and not probe.ffprobe_checked):
    return "Invalid HLS manifest"
  if "no decodable video stream" in err:
    return "No decodable video stream"
  if "empty stream response" in err:
    return "Empty stream response (0 bytes)"
  if "insufficient stream bytes" in err:
    return "Insufficient stream data"
  if "non-media payload" in err:
    return "Non-media response returned"
  if "mpeg-ts" in err:
    return "Invalid MPEG-TS stream"
  if "ffprobe" in err or probe.ffprobe_checked:
    return "Media decode check failed"
  if "http error" in err or "unexpected probe error" in err:
    return "Upstream connection failed"
  return "Stream probe failed"


def _inactive_account_reason(status: str) -> str | None:
  cleaned = status.strip().lower()
  if cleaned not in {"active", "unknown", ""}:
    return f"Xtream account status is {status!r}"
  return None


@dataclass(slots=True)
class _ValidatePhaseOutcome:
  probed_unique: int
  would_probe_slots: int
  due_streams: int
  skipped_reason: str | None
  account_inactive: bool
  active_phases: list[str]
  skipped_phases: list[str]
  probed_ok: int = 0
  probed_failed: int = 0


def _write_last_run_summary(
  config: AppConfig, payload: Mapping[str, Any]
) -> None:
  """Persist bounded summary metadata for the most recent non-dry-run run."""
  with contextlib.suppress(OSError):
    write_private_json(config.last_run_path(), dict(payload))


def _extract_channel_deltas(
  mapping_doc: MappingDocument | None,
) -> tuple[int, int, int, int]:
  """Return `(new, changed, unchanged, removed)` channel counts from mapping."""
  ls = mapping_doc.last_summary if mapping_doc is not None else None
  if ls is None:
    return 0, 0, 0, 0
  changed = (
    ls.upgraded_slots
    + ls.replaced_missing_slots
    + ls.replaced_invalid_slots
    + ls.candidates_updated_slots
  )
  return (
    ls.new_slots,
    changed,
    ls.unchanged_slots,
    len(ls.removed_channel_ids),
  )


def _collect_config_secrets(config: AppConfig) -> tuple[str, ...]:
  """Collect non-empty upstream & SD secrets for error/log scrubbing."""
  return config.pipeline_secrets()


def _build_last_run_payload(
  config: AppConfig,
  *,
  result: PipelineRunResult | None = None,
  started_at: str = "",
  finished_at: str = "",
  duration_sec: float = 0.0,
  executed_phases: Sequence[str] = (),
  skipped_phases: Sequence[str] = (),
  error: str | None = None,
) -> dict[str, Any]:
  trigger = os.environ.get(BELLHOP_RUN_TRIGGER_ENV, "").strip().lower() or "cli"
  if result is not None:
    new_ch, changed_ch, unchanged_ch, removed_ch = _extract_channel_deltas(
      result.mapping_doc
    )
    return build_last_run_record(
      status="ok",
      trigger=trigger,
      started_at=result.started_at,
      finished_at=result.finished_at,
      duration_sec=result.duration_sec,
      executed_phases=result.executed_phases,
      skipped_phases=result.skipped_phases,
      new_channels=new_ch,
      changed_channels=changed_ch,
      unchanged_channels=unchanged_ch,
      removed_channels=removed_ch,
      probed_streams=result.validation_probed_streams,
      probed_ok=result.validation_probed_ok,
      probed_failed=result.validation_probed_failed,
      validation_due=result.validation_due_streams,
      validation_skipped_reason=result.validation_skipped_reason,
    )
  safe_err = (
    redact_url_secrets(error, secrets=_collect_config_secrets(config))[:300]
    if error
    else None
  )
  return build_last_run_record(
    status="error",
    trigger=trigger,
    started_at=started_at,
    finished_at=finished_at,
    duration_sec=duration_sec,
    executed_phases=executed_phases,
    skipped_phases=skipped_phases,
    error=safe_err,
  )


def _log_pipeline_run_summary(res: PipelineRunResult) -> None:
  """Emit a structured pipeline completion line with change & probe counts."""
  new_ch, changed_ch, unchanged_ch, removed_ch = _extract_channel_deltas(
    res.mapping_doc
  )
  epg_part = ""
  if res.epg_sync_status is not None:
    epg_part = f", epg={res.epg_sync_status['program_count']}"
  msg_fmt = (
    "Pipeline run completed in %.1fs (phases=%s, "
    "channels=+%d/~%d/=%d/-%d, probed=%d/%d ok=%d failed=%d%s%s)."
  )
  defer_part = (
    f", validation_deferred={res.validation_skipped_reason}"
    if res.validation_skipped_reason
    else ""
  )
  log_fn = logger.warning if res.validation_skipped_reason else logger.info
  log_fn(
    msg_fmt,
    res.duration_sec,
    ",".join(res.executed_phases) or "none",
    new_ch,
    changed_ch,
    unchanged_ch,
    removed_ch,
    res.validation_probed_streams,
    res.validation_due_streams,
    res.validation_probed_ok,
    res.validation_probed_failed,
    epg_part,
    defer_part,
  )


def _collect_failed_validation_reasons(item: LineupRunItem) -> dict[str, str]:
  reasons: dict[str, str] = {}
  if item.mapping_doc is None:
    return reasons
  slots = item.mapping_doc.channels
  for mapped in item.mappings:
    if mapped.selected is not None or not mapped.candidates:
      continue
    cid = mapped.channel.channel_id
    slot = slots.get(cid)
    if slot is None:
      continue
    for cand in slot.candidates:
      if cand.probe is not None and not cand.probe.ok:
        reasons[cid] = _format_probe_failure(cand.probe)
        break
  return reasons


def _probe_redact_secret(config: AppConfig) -> str:
  pipe_acct = config.pipeline_account
  if config.xtream.server_url and pipe_acct is not None:
    return pipe_acct.upstream_password
  return ""


def _emit_progress(
  on_progress: PipelineProgressCallback | None,
  *,
  stage: str,
  message: str,
  completed: int | None = None,
  total: int | None = None,
  detail: str = "",
  finished: bool = False,
) -> None:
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


def _load_iptv_logos_by_channel(
  store: IptvOrgStore | None,
) -> dict[str, tuple[LogoInfo, ...]]:
  active_store = store or IptvOrgStore()
  if not active_store.has_dataset("logos"):
    return {}
  manifest_path = active_store.data_dir / "manifest.json"
  manifest = active_store.load_manifest() if manifest_path.is_file() else None
  by_cid: dict[str, list[LogoInfo]] = {}
  for row in active_store.load_dataset("logos", manifest=manifest):
    cid = str(row.get("channel") or "").strip()
    url = str(row.get("url") or "").strip()
    if not cid or not url:
      continue
    by_cid.setdefault(cid, []).append(
      LogoInfo(
        channel=cid,
        feed=str(row.get("feed") or "").strip() or None,
        in_use=bool(row.get("in_use", True)),
        tags=tuple(str(t) for t in (row.get("tags") or ())),
        width=int(row.get("width") or 0),
        height=int(row.get("height") or 0),
        fmt=str(row.get("format") or row.get("fmt") or "").strip().upper(),
        url=url,
      )
    )
  return {cid: tuple(items) for cid, items in by_cid.items()}


def _collect_logo_candidates_for_lineups(
  lineup_keys: Sequence[str],
  raw_results: Mapping[str, LineupRetrievalResult],
  items: Mapping[str, LineupRunItem],
  *,
  matcher: ThreeBandMatcher | None,
  sa_entries: Mapping[str, SideACacheEntry],
  iptv_store: IptvOrgStore | None,
) -> dict[str, tuple[LogoCandidate, ...]]:
  logos_by_cid = (
    {} if matcher is not None else _load_iptv_logos_by_channel(iptv_store)
  )
  station_candidates: dict[str, tuple[LogoCandidate, ...]] = {}
  for key in lineup_keys:
    raw_stations = raw_results[key].raw_lineup.raw_payload.get("stations")
    raw_st_by_sid: dict[str, Mapping[str, Any]] = {
      str(st.get("stationID") or "").strip(): st
      for st in (raw_stations if isinstance(raw_stations, list) else ())
      if isinstance(st, Mapping)
    }
    for mapped in items[key].mappings:
      if mapped.selected is None:
        continue
      ch = mapped.channel
      st_key = ch.gracenote_station_id or ch.channel_id
      if not st_key:
        continue
      st_dict = raw_st_by_sid.get(ch.gracenote_station_id or "")
      sa_entry = (
        sa_entries.get(ch.gracenote_station_id)
        if ch.gracenote_station_id
        else None
      )
      matched_fid = (
        sa_entry.feed_id
        if (sa_entry is not None and sa_entry.status == "matched")
        else None
      )
      if ch.tvg_id:
        iptv_logos: Sequence[LogoInfo] = (
          matcher.logos_for_channel(ch.tvg_id, matched_fid)
          if matcher is not None
          else filter_iptv_org_logos(
            logos_by_cid.get(ch.tvg_id, ()), matched_fid
          )
        )
      else:
        iptv_logos = ()
      cands = collect_station_logo_candidates(
        st_dict,
        iptv_logos,
        matched_fid,
        fallback_stream_icon=mapped.selected.stream.stream_icon or "",
      )
      existing = station_candidates.get(st_key)
      station_candidates[st_key] = (
        cands if existing is None else merge_logo_candidates(existing, cands)
      )
  return station_candidates


class PipelineRunner:
  """Executes selected pipeline phases against an `AppConfig`."""

  def __init__(
    self,
    config: AppConfig,
    *,
    validator: StreamValidator | None = None,
    sd_provider: LineupProvider | None = None,
    iptv_org_store: IptvOrgStore | None = None,
    logo_session_factory: ClientSessionFactory | None = None,
    logo_service: LogoCacheService | None = None,
    tuner_usage: TunerUsageTracker | None = None,
  ) -> None:
    self.config = config
    self._custom_validator = validator
    self._sd_provider = sd_provider
    self._iptv_org_store = iptv_org_store
    self._logo_session_factory = logo_session_factory
    self._logo_service = logo_service
    self._tuner_usage = tuner_usage

  def _run_side_a_and_project(
    self,
    lineup_keys: Sequence[str],
    raw_results: dict[str, LineupRetrievalResult],
    items: dict[str, LineupRunItem],
    *,
    reset_mapping: bool,
    dry_run: bool,
    strict_check: bool = False,
    on_progress: PipelineProgressCallback | None = None,
  ) -> tuple[
    ThreeBandMatcher,
    SideACacheDocument,
    bool,
    list[CableLineup],
    tuple[RuleDiagnostic, ...],
  ]:
    matcher = ThreeBandMatcher.from_store(self._iptv_org_store)
    sd_ov_paths = _collect_sd_override_paths(self.config, lineup_keys)
    side_a_doc, side_a_recomputed = run_side_a_cached(
      [raw_results[k].raw_lineup for k in lineup_keys],
      matcher=matcher,
      cache_path=self.config.resolve_path(self.config.side_a_cache_path()),
      sd_override_paths=sd_ov_paths,
      force_recompute=reset_mapping,
      dry_run=dry_run,
      on_progress=on_progress,
    )
    warnings = tuple(side_a_doc.diagnostics.warnings)
    for diag in warnings:
      logger.warning(
        "%s rule diagnostic [%s]: %s", diag.source, diag.kind, diag.message
      )
    if strict_check and self.config.strict and warnings:
      raise MatcherStrictError(warnings)

    all_lineups: list[CableLineup] = []
    for key in lineup_keys:
      lu_res = raw_results[key]
      filtered, excluded_items = _project_and_filter_lineup(
        lu_res,
        self.config.for_lineup(key),
        side_a=side_a_doc,
        matcher=matcher,
        reset_mapping=reset_mapping,
        dry_run=dry_run,
        on_progress=on_progress,
      )
      items[key].lineup = filtered
      items[key].excluded_channels = excluded_items
      lu_res.lineup = filtered
      all_lineups.append(filtered)
    return matcher, side_a_doc, side_a_recomputed, all_lineups, warnings

  async def _sync_and_apply_logos(
    self,
    lineup_keys: Sequence[str],
    raw_results: Mapping[str, LineupRetrievalResult],
    items: Mapping[str, LineupRunItem],
    *,
    matcher: ThreeBandMatcher | None,
    side_a_doc: SideACacheDocument | None,
    force_refresh: bool,
    dry_run: bool,
    prune: bool = False,
    on_progress: PipelineProgressCallback | None = None,
  ) -> tuple[LogoSyncStats | None, LogoCacheService | None]:
    if side_a_doc is not None:
      sa_entries: Mapping[str, SideACacheEntry] = side_a_doc.entries
    else:
      sa_cache = load_side_a_cache(
        self.config.resolve_path(self.config.side_a_cache_path())
      )
      sa_entries = sa_cache.entries if sa_cache is not None else {}

    station_candidates = _collect_logo_candidates_for_lineups(
      lineup_keys,
      raw_results,
      items,
      matcher=matcher,
      sa_entries=sa_entries,
      iptv_store=self._iptv_org_store,
    )

    if not station_candidates:
      return None, None

    logo_cfg = self.config.logos
    active_svc = self._logo_service or LogoCacheService(
      self.config.logos_dir(),
      config=LogoSyncConfig(
        enabled=logo_cfg.enabled,
        refresh_days=logo_cfg.refresh_days,
        retry_failed_hours=logo_cfg.retry_failed_hours,
        concurrency=logo_cfg.concurrency,
        per_host_concurrency=logo_cfg.per_host_concurrency,
        timeout_sec=logo_cfg.timeout_sec,
        max_dimension=logo_cfg.max_dimension,
        svg_rasterize=logo_cfg.svg_rasterize,
      ),
      session_factory=self._logo_session_factory,
    )

    if logo_cfg.enabled:
      _emit_progress(
        on_progress,
        stage="logos",
        message="Syncing station logos",
        completed=0,
        total=len(station_candidates),
        detail=f"{len(station_candidates)} stations",
      )

    def _on_logo_progress(done: int, total: int, _url: str) -> None:
      _emit_progress(
        on_progress,
        stage="logos",
        message="Syncing station logos",
        completed=done,
        total=total,
        detail=f"{done}/{total} logo assets",
      )

    pairs, stats = await active_svc.sync_stations(
      station_candidates,
      force_refresh=force_refresh,
      dry_run=dry_run,
      prune=prune,
      allow_private_origins=extract_explicit_private_origins(
        [self.config.xtream.server_url]
      ),
      schedule_window=self.config.schedule_window(),
      on_progress=_on_logo_progress if on_progress is not None else None,
    )

    for key in lineup_keys:
      for mapped in items[key].mappings:
        if mapped.selected is None:
          continue
        ch = mapped.channel
        st_key = ch.gracenote_station_id or ch.channel_id
        pair = pairs.get(st_key)
        if pair is None:
          continue
        ch.logo = pair.dark_url or None
        ch.logo_light = pair.light_url or pair.dark_url or None

    if logo_cfg.enabled:
      _emit_progress(
        on_progress,
        stage="logos",
        message="Syncing station logos",
        completed=stats.urls_considered,
        total=stats.urls_considered,
        detail=(
          f"{stats.stations_with_local_logo}/{stats.stations_total} cached "
          f"(new={stats.downloaded} reuse={stats.cache_hits})"
        ),
        finished=True,
      )
    return stats, active_svc

  async def _run_phase_lineups(
    self,
    lineup_keys: Sequence[str],
    items: Mapping[str, LineupRunItem],
    active_phases: Sequence[str],
    opts: PipelineRunOptions,
    on_progress: PipelineProgressCallback | None,
  ) -> dict[str, LineupRetrievalResult]:
    force_lu = ("lineup" in active_phases) and ("lineup" in opts.force_refresh)
    shared_sd: LineupProvider = (
      self._sd_provider
      if self._sd_provider is not None
      else build_default_provider(self.config, lineup_keys)
    )
    _emit_progress(
      on_progress,
      stage="lineup",
      message="Retrieving lineups",
      completed=0,
      total=len(lineup_keys),
      detail="preparing",
    )
    raw_results: dict[str, LineupRetrievalResult] = {}
    for idx, key in enumerate(lineup_keys):
      lu_cfg = self.config.for_lineup(key)
      lu_lbl = lu_cfg.lineup.label or key
      _emit_progress(
        on_progress,
        stage="lineup",
        message="Retrieving lineups",
        completed=idx,
        total=len(lineup_keys),
        detail=f"{lu_lbl} ({lu_cfg.lineup.lineup_id})",
      )
      lu_res = await retrieve_raw_lineup(
        lu_cfg,
        force_refresh=force_lu,
        dry_run=opts.dry_run,
        provider=shared_sd,
      )
      raw_results[key] = lu_res
      if "lineup" in active_phases:
        items[key].lineup_result = lu_res
    _emit_progress(
      on_progress,
      stage="lineup",
      message="Retrieving lineups",
      completed=len(lineup_keys),
      total=len(lineup_keys),
      detail=f"{len(lineup_keys)} lineup(s) ready",
      finished=True,
    )
    return raw_results

  async def _run_phase_catalog(
    self,
    active_phases: Sequence[str],
    opts: PipelineRunOptions,
    on_progress: PipelineProgressCallback | None,
  ) -> CatalogFetchResult:
    force_cat = ("catalog" in active_phases) and (
      "catalog" in opts.force_refresh
    )
    _emit_progress(
      on_progress,
      stage="catalog",
      message="Fetching IPTV catalog",
      detail="player_api.php",
    )
    catalog_res = await fetch_daily_iptv_catalog(
      self.config,
      force_refresh=force_cat,
      dry_run=opts.dry_run,
    )
    src_note = "cached" if catalog_res.from_cache else "live"
    _emit_progress(
      on_progress,
      stage="catalog",
      message="Fetching IPTV catalog",
      completed=1,
      total=1,
      detail=f"{len(catalog_res.catalog.streams):,} streams ({src_note})",
      finished=True,
    )
    return catalog_res

  def _run_phase_match(
    self,
    lineup_keys: Sequence[str],
    default_lu_id: str,
    global_mpath: Path,
    probes_path: Path,
    shared_probes: dict[int, ProbeResult],
    raw_results: dict[str, LineupRetrievalResult],
    items: dict[str, LineupRunItem],
    catalog_res: CatalogFetchResult | None,
    active_phases: Sequence[str],
    needs_lineup: bool,
    opts: PipelineRunOptions,
    on_progress: PipelineProgressCallback | None,
  ) -> tuple[
    MappingDocument | None,
    list[CableLineup],
    ThreeBandMatcher | None,
    SideACacheDocument | None,
    tuple[RuleDiagnostic, ...],
  ]:
    all_lineups: list[CableLineup] = []
    if "match" in active_phases:
      assert catalog_res is not None
      shared_validation: dict[int, tuple[str, ProbeResult | None]] = (
        {}
        if opts.reprobe_all
        else {
          sid: ("valid" if pr.ok else "invalid", pr)
          for sid, pr in shared_probes.items()
        }
      )
      if opts.reset_mapping:
        existing_doc = MappingDocument.empty(lineup_id=default_lu_id)
      else:
        existing_doc = (
          load_mapping_document(global_mpath, lineup_id=default_lu_id)
          if global_mpath.is_file()
          else MappingDocument.empty(lineup_id=default_lu_id)
        )
        for sid, val in collect_slot_validation_history(
          existing_doc.channels
        ).items():
          if not opts.reprobe_all or val[0] == "valid":
            shared_validation.setdefault(sid, val)
          if val[1] is not None and (not opts.reprobe_all or val[0] == "valid"):
            shared_probes.setdefault(sid, val[1])

      (
        matcher_obj,
        side_a_obj,
        side_a_recomputed,
        all_lineups,
        sa_warnings,
      ) = self._run_side_a_and_project(
        lineup_keys,
        raw_results,
        items,
        reset_mapping=opts.reset_mapping,
        dry_run=opts.dry_run,
        on_progress=on_progress,
      )
      prep_file = (
        self.config.resolve_path(self.config.xtream.preprocess_file)
        if self.config.xtream.preprocess_file is not None
        else None
      )
      prov_ov_file = (
        self.config.resolve_path(self.config.xtream.overrides_file)
        if self.config.xtream.overrides_file is not None
        else None
      )
      side_b_doc, side_b_recomputed = run_side_b_cached(
        catalog_res.catalog.streams,
        matcher=matcher_obj,
        cache_path=self.config.resolve_path(self.config.side_b_cache_path()),
        preprocess_file=prep_file,
        overrides_file=prov_ov_file,
        force_recompute=opts.reset_mapping,
        dry_run=opts.dry_run,
        on_progress=on_progress,
      )

      sb_warnings = tuple(side_b_doc.diagnostics.warnings)
      for diag in sb_warnings:
        logger.warning(
          "%s rule diagnostic [%s]: %s", diag.source, diag.kind, diag.message
        )
      rule_diagnostics: tuple[RuleDiagnostic, ...] = (
        *sa_warnings,
        *sb_warnings,
      )
      if self.config.strict and rule_diagnostics:
        raise MatcherStrictError(rule_diagnostics)

      global_doc = reconcile_two_sided_mapping(
        existing_doc,
        all_lineups,
        catalog_res.catalog,
        self.config,
        side_a=side_a_obj,
        side_b=side_b_doc,
        matcher=matcher_obj,
        side_a_recomputed=side_a_recomputed,
        side_b_recomputed=side_b_recomputed,
        shared_validation=shared_validation,
        shared_probes=shared_probes,
        reprobe_all=opts.reprobe_all,
        on_progress=on_progress,
      )
      for sid, val in collect_slot_validation_history(
        global_doc.channels
      ).items():
        shared_validation[sid] = val
        if val[1] is not None:
          shared_probes[sid] = val[1]

      saved_flag = False
      if not opts.dry_run:
        save_mapping_document(global_doc, global_mpath)
        saved_flag = True
        if global_doc.last_summary.url_invalidated_streams > 0:
          save_stream_probe_cache(
            shared_probes,
            probes_path,
            redact_secret=_probe_redact_secret(self.config),
          )
      for key in lineup_keys:
        items[key].mapping_doc = global_doc
        items[key].mapping_saved = saved_flag
      return global_doc, all_lineups, matcher_obj, side_a_obj, rule_diagnostics

    opt_matcher: ThreeBandMatcher | None = None
    opt_side_a: SideACacheDocument | None = None
    opt_diags: tuple[RuleDiagnostic, ...] = ()
    if needs_lineup:
      needs_proj = bool(set(active_phases) & {"validate", "export"}) and any(
        raw_results[k].lineup is None for k in lineup_keys
      )
      if needs_proj:
        (
          opt_matcher,
          opt_side_a,
          _sa_recomp,
          all_lineups,
          opt_diags,
        ) = self._run_side_a_and_project(
          lineup_keys,
          raw_results,
          items,
          reset_mapping=opts.reset_mapping,
          dry_run=opts.dry_run,
          strict_check=True,
          on_progress=on_progress,
        )
      else:
        for key in lineup_keys:
          lu_res = raw_results[key]
          if lu_res.lineup is not None:
            lu_cfg = self.config.for_lineup(key)
            filtered, excluded_items = partition_lineup_filters(
              lu_res.lineup,
              excluded_channels=lu_cfg.lineup.excluded_channels,
              exclude_audio=lu_cfg.lineup.exclude_audio,
            )
            items[key].lineup = filtered
            items[key].excluded_channels = excluded_items
            lu_res.lineup = filtered
            all_lineups.append(filtered)

    global_doc_loaded: MappingDocument | None = None
    if set(active_phases) & {"validate", "export"}:
      if not global_mpath.is_file():
        raise FileNotFoundError(
          f"Channel mapping state file not found at {global_mpath}. "
          f"Run the `match` phase (or a full `bellhop run`) first."
        )
      global_doc_loaded = load_mapping_document(
        global_mpath, lineup_id=default_lu_id
      )
      for key in lineup_keys:
        items[key].mapping_doc = global_doc_loaded
    return (
      global_doc_loaded,
      all_lineups,
      opt_matcher,
      opt_side_a,
      opt_diags,
    )

  async def _preflight_validation_tuner(
    self,
    *,
    account: XtreamAccountInfo | None,
    tuner_server_url: str,
    live_xtream: bool,
    active_tracker: TunerUsageTracker | None,
  ) -> tuple[
    XtreamAccountInfo | None,
    int | None,
    int,
    set[tuple[str, float]],
    str | None,
    bool,
  ]:
    if not live_xtream:
      reason = _inactive_account_reason(account.status) if account else None
      return account, None, 0, set(), reason, reason is not None

    assert active_tracker is not None
    pipe_acct = self.config.pipeline_account
    assert pipe_acct is not None

    usage = await active_tracker.get_usage(
      tuner_server_url, pipe_acct, purpose="validation_preflight"
    )
    if usage.upstream is not None and not usage.upstream_error:
      inactive = _inactive_account_reason(usage.upstream.status)
      if inactive is not None:
        return account, None, 0, set(), inactive, True
    if usage.free_slots <= 0:
      return (
        account,
        None,
        0,
        set(),
        f"Upstream tuner busy ({usage.effective_active}/{usage.max_connections} active); "
        "deferring validation",
        False,
      )
    if usage.upstream is None or usage.upstream_error:
      return (
        account,
        None,
        0,
        set(),
        "Upstream Xtream account status unavailable (tuner availability unknown)",
        False,
      )
    resolved = upstream_tuner_to_account_info(
      pipe_acct.upstream_username,
      usage.upstream,
      active_connections=usage.upstream_active,
    )
    allowed_concurrency = min(
      effective_concurrency(self.config, resolved), usage.free_slots
    )
    redirect_keys = {(c.claim_id, c.created_at) for c in usage.redirect_claims}
    return (
      resolved,
      allowed_concurrency,
      usage.upstream_external_active,
      redirect_keys,
      None,
      False,
    )

  async def _run_phase_validate(
    self,
    global_doc: MappingDocument,
    all_lineups: list[CableLineup],
    catalog_res: CatalogFetchResult | None,
    shared_probes: dict[int, ProbeResult],
    global_mpath: Path,
    probes_path: Path,
    lineup_keys: Sequence[str],
    items: Mapping[str, LineupRunItem],
    active_phases: list[str],
    skipped_phases: list[str],
    opts: PipelineRunOptions,
    configured_server_url: str,
    on_validation_progress: ProgressCallback | None,
    on_progress: PipelineProgressCallback | None,
  ) -> _ValidatePhaseOutcome:
    now_ts = time.time()
    sched_window = self.config.schedule_window(now=now_ts)
    plan_probes: dict[int, ProbeResult] = dict(shared_probes)
    if self._custom_validator is not None:
      for sid, pr in self._custom_validator._probe_cache.items():
        plan_probes.setdefault(sid, pr)

    plan = build_validation_plan(
      global_doc,
      plan_probes,
      self.config,
      now=now_ts,
      schedule_window=sched_window,
      reprobe_all=opts.reprobe_all,
    )
    would_probe_slots = len(plan.affected_channel_ids)
    due_streams = len(plan.tasks)
    if opts.dry_run:
      return _ValidatePhaseOutcome(
        0,
        would_probe_slots,
        due_streams,
        None,
        False,
        active_phases,
        skipped_phases,
      )

    if not plan.tasks:
      logger.info("Stream validation: all candidate streams are fresh (0 due).")
      merged_known = extract_probes_from_mapping(global_doc)
      merged_known.update(plan_probes)
      check_audio = getattr(
        self._custom_validator, "_check_audio_language", True
      )
      sync_mapping_from_probes(
        global_doc,
        all_lineups,
        merged_known,
        check_audio_language=check_audio,
      )
      save_mapping_document(global_doc, global_mpath)
      for key in lineup_keys:
        items[key].mapping_saved = True
      _emit_progress(
        on_progress,
        stage="validate",
        message="Validating streams",
        completed=0,
        total=0,
        detail="all candidate streams fresh",
        finished=True,
      )
      return _ValidatePhaseOutcome(
        0, 0, 0, None, False, active_phases, skipped_phases
      )

    def _mark_skipped() -> tuple[list[str], list[str]]:
      return (
        [p for p in active_phases if p != "validate"],
        skipped_phases
        if "validate" in skipped_phases
        else [*skipped_phases, "validate"],
      )

    account = catalog_res.catalog.account if catalog_res else None
    xt = self.config.xtream
    pipe_acct = self.config.pipeline_account
    tuner_url = (configured_server_url or xt.server_url).strip()
    live_xtream = bool(
      self._custom_validator is None
      and xt.seed_json is None
      and tuner_url
      and pipe_acct is not None
      and pipe_acct.upstream_username
      and pipe_acct.upstream_password
    )

    local_tracker: TunerUsageTracker | None = None
    active_tracker: TunerUsageTracker | None = self._tuner_usage
    try:
      if live_xtream and active_tracker is None:
        local_tracker = TunerUsageTracker(
          self.config.tuner_usage_path(),
          upstream_fetcher=make_upstream_tuner_fetcher(
            timeout_sec=min(xt.request_timeout_sec, 15.0), warn_on_error=True
          ),
          auto_reconcile=False,
        )
        active_tracker = local_tracker

      (
        account,
        allowed_concurrency,
        baseline_external,
        redirect_keys,
        skip_reason,
        account_inactive,
      ) = await self._preflight_validation_tuner(
        account=account,
        tuner_server_url=tuner_url,
        live_xtream=live_xtream,
        active_tracker=active_tracker,
      )
      if skip_reason is not None:
        logger.warning(
          "Skipping stream validation (%d streams due across %d channels): %s",
          due_streams,
          would_probe_slots,
          skip_reason,
        )
        out_act, out_skip = _mark_skipped()
        return _ValidatePhaseOutcome(
          0,
          would_probe_slots,
          due_streams,
          skip_reason,
          account_inactive,
          out_act,
          out_skip,
        )

      active_validator = self._custom_validator or StreamValidator(
        self.config,
        account,
        tuner_usage=active_tracker if live_xtream else None,
        tuner_server_url=tuner_url,
        initial_concurrency=allowed_concurrency,
        baseline_external=baseline_external,
        initial_redirect_keys=redirect_keys,
      )

      redact_sec = _probe_redact_secret(self.config)
      # Keep strong refs so address reuse never hides overwritten probes.
      prev_probes = dict(shared_probes)
      logger.info(
        "Starting stream validation: %d due streams across %d channels "
        "(new/changed=%d, unchanged_due=%d, failed_due=%d, concurrency=%d).",
        due_streams,
        would_probe_slots,
        len(plan.new_or_changed_sids),
        len(plan.due_unchanged_sids),
        len(plan.due_failed_sids),
        allowed_concurrency,
      )
      probed_unique = await validate_mapping_candidates(
        global_doc,
        all_lineups,
        self.config,
        account=account,
        shared_probes=shared_probes,
        reprobe_all=opts.reprobe_all,
        now=now_ts,
        schedule_window=sched_window,
        on_channel_done=on_validation_progress,
        on_progress=on_progress,
        validator=active_validator,
        checkpoint_path=global_mpath,
        probes_checkpoint_path=probes_path,
        redact_secret=redact_sec,
      )
      probed_ok = 0
      probed_failed = 0
      for sid in plan.due_sids:
        probe_res = shared_probes.get(sid)
        if probe_res is not None and prev_probes.get(sid) is not probe_res:
          if probe_res.ok:
            probed_ok += 1
          else:
            probed_failed += 1
      for key in lineup_keys:
        items[key].mapping_saved = True
      if (
        shared_probes
        or self.config.is_multi_lineup_layout
        or probes_path.exists()
      ):
        save_stream_probe_cache(
          shared_probes,
          probes_path,
          redact_secret=redact_sec,
        )

      preempted_reason: str | None = None
      out_active = active_phases
      out_skipped = skipped_phases
      if active_validator.aborted_by_tuner_busy:
        preempted_reason = (
          active_validator.preempted_reason
          or "Upstream tuner busy; validation yielded cleanly"
        )
        logger.warning(
          "Stream validation stopped early: probed %d/%d streams "
          "(ok=%d, failed=%d): %s",
          probed_unique,
          due_streams,
          probed_ok,
          probed_failed,
          preempted_reason,
        )
        if probed_unique == 0:
          out_active, out_skipped = _mark_skipped()
      else:
        logger.info(
          "Stream validation completed: probed %d/%d streams (ok=%d, failed=%d).",
          probed_unique,
          due_streams,
          probed_ok,
          probed_failed,
        )

      return _ValidatePhaseOutcome(
        probed_unique,
        would_probe_slots,
        due_streams,
        preempted_reason,
        False,
        out_active,
        out_skipped,
        probed_ok=probed_ok,
        probed_failed=probed_failed,
      )
    finally:
      if local_tracker is not None:
        await local_tracker.close()

  async def _sync_sqlite_epg_for_staged_exports(
    self,
    staged_exports: Mapping[str, StagedXtreamExport],
    *,
    default_key: str,
    explicit_epg: bool,
  ) -> EpgStatusDict:
    static_store = build_static_guide_store_from_bundles(
      {k: s.bundle_dict for k, s in staged_exports.items()},
      default_key=default_key,
      fallback_xmltv_url=build_passthrough_xmltv_url(
        self.config, redact_secret=False
      ),
    )
    refresher = build_epg_refresher_from_config(self.config, store=static_store)
    try:
      await asyncio.to_thread(refresher.hydrate_from_cache)
      return await refresher.refresh_now(
        force=explicit_epg,
        reason="force_refresh" if explicit_epg else "pipeline",
      )
    finally:
      await refresher.stop()

  async def _run_phase_export(
    self,
    lineup_keys: Sequence[str],
    default_key: str,
    raw_results: Mapping[str, LineupRetrievalResult],
    items: Mapping[str, LineupRunItem],
    catalog_res: CatalogFetchResult | None,
    matcher_obj: ThreeBandMatcher | None,
    side_a_obj: SideACacheDocument | None,
    active_phases: Sequence[str],
    account_inactive: bool,
    opts: PipelineRunOptions,
    on_progress: PipelineProgressCallback | None,
  ) -> tuple[LogoSyncStats | None, EpgStatusDict | None, IpcReloadAck | None]:
    logo_sync_stats, active_logo_svc = await self._sync_and_apply_logos(
      lineup_keys,
      raw_results,
      items,
      matcher=matcher_obj,
      side_a_doc=side_a_obj,
      force_refresh=("logos" in opts.force_refresh),
      dry_run=opts.dry_run,
      prune=False,
      on_progress=on_progress,
    )
    raw_fallback = (
      len(catalog_res.catalog.streams) if catalog_res is not None else 0
    )
    account = (
      catalog_res.catalog.account
      if catalog_res is not None
      else load_cached_catalog_account(self.config)
    )
    should_verify_epg = self.config.epg.verify and not account_inactive
    explicit_epg = ("epg" in opts.force_refresh) or any(
      tok.strip().lower() == "epg"
      for item_tok in (opts.phases or [])
      for tok in item_tok.split(",")
    )
    has_sd_epg = any(
      bool(
        lu_cfg.lineup.schedules_direct.username.strip()
        and lu_cfg.lineup.schedules_direct.password.strip()
      )
      for lu_cfg in (self.config.for_lineup(k) for k in lineup_keys)
    )
    will_sync_epg = (not account_inactive) and (
      explicit_epg or (self.config.epg.verify and has_sd_epg)
    )
    export_total = len(lineup_keys) + (1 if will_sync_epg else 0)
    epg_sync_status: EpgStatusDict | None = None
    sa_entries: Mapping[str, SideACacheEntry]
    if side_a_obj is not None:
      sa_entries = side_a_obj.entries
    else:
      sa_cache = load_side_a_cache(
        self.config.resolve_path(self.config.side_a_cache_path())
      )
      sa_entries = sa_cache.entries if sa_cache is not None else {}
    dropped_station_ids = frozenset(
      sid for sid, entry in sa_entries.items() if entry.status == "dropped"
    )

    staged_exports: dict[str, StagedXtreamExport] = {}
    try:
      for idx, key in enumerate(lineup_keys):
        lu_cfg = self.config.for_lineup(key)
        item = items[key]
        _emit_progress(
          on_progress,
          stage="export",
          message="Exporting bundles & EPG",
          completed=idx,
          total=export_total,
          detail=item.label or key,
        )
        assert item.lineup is not None
        assert item.mapping_doc is not None
        any_validated = any(
          sl.preferred_source == "validated"
          for sl in item.mapping_doc.channels.values()
        )
        raw_total = (
          raw_fallback or item.mapping_doc.last_summary.raw_catalog_streams
        )
        lu_summary = _lineup_mapping_summary(
          item.lineup,
          item.mappings,
          item.mapping_doc,
          raw_catalog_streams=raw_total,
        )
        item.report_path = write_report(
          item.lineup,
          item.mappings,
          lu_cfg,
          total_catalog_streams=raw_total,
          validation_skipped=(
            "validate" not in active_phases and not any_validated
          ),
          mapping_summary=lu_summary,
        )
        staged = await stage_xtream_playlist_and_guide(
          item.lineup,
          item.mappings,
          lu_cfg,
          account=account,
          verify_epg=(should_verify_epg and idx == 0),
          excluded_channels=item.excluded_channels,
          dropped_station_ids=dropped_station_ids,
          failed_reasons=_collect_failed_validation_reasons(item),
        )
        staged_exports[key] = staged
        item.xtream_result = staged.result

      if will_sync_epg:
        _emit_progress(
          on_progress,
          stage="export",
          message="Exporting bundles & EPG",
          completed=len(lineup_keys),
          total=export_total,
          detail="syncing SQLite EPG cache",
        )
        epg_sync_status = await self._sync_sqlite_epg_for_staged_exports(
          staged_exports,
          default_key=default_key,
          explicit_epg=explicit_epg,
        )

      # Instant atomic switchover across all staged lineup bundles
      for staged in staged_exports.values():
        staged.commit()

      if self.config.is_multi_lineup_layout:
        base_xtream_dir = self.config.resolve_path(
          self.config.output.xtream_dir
        )
        with contextlib.suppress(OSError):
          (base_xtream_dir / "bellhop_xtream_playlist.json").unlink(
            missing_ok=True
          )
    except BaseException:
      for staged in staged_exports.values():
        staged.cleanup()
      raise

    ipc_reload_ack: IpcReloadAck | None = None
    if opts.notify_serve:
      ipc_reload_ack = await notify_serve_reload(
        self.config.serve_socket_path(),
        source="pipeline",
        phases=active_phases,
        lineups=lineup_keys,
      )

    if active_logo_svc is not None and logo_sync_stats is not None:
      logo_sync_stats.pruned_files = await asyncio.to_thread(
        active_logo_svc.prune_deferred_orphans
      )

    if epg_sync_status is not None and epg_sync_status["state"] == "ok":
      exp_detail = (
        f"{len(lineup_keys)} lineup bundle(s), "
        f"{epg_sync_status['program_count']:,} EPG listings"
      )
    elif epg_sync_status is not None:
      exp_detail = (
        epg_sync_status["last_error"] or f"{len(lineup_keys)} lineup bundle(s)"
      )
    else:
      exp_detail = f"{len(lineup_keys)} lineup bundle(s)"
    _emit_progress(
      on_progress,
      stage="export",
      message="Exporting bundles & EPG",
      completed=export_total,
      total=export_total,
      detail=exp_detail,
      finished=True,
    )
    return logo_sync_stats, epg_sync_status, ipc_reload_ack

  async def run(
    self,
    options: PipelineRunOptions | None = None,
    *,
    on_validation_progress: ProgressCallback | None = None,
    on_progress: PipelineProgressCallback | None = None,
  ) -> PipelineRunResult:
    opts = options or PipelineRunOptions()
    active_phases, skipped_phases = resolve_active_phases(
      self.config,
      include_phases=opts.phases or None,
      skip_phases=opts.skip_phases or None,
      force_validate=opts.validate,
    )
    started_iso = datetime.now(timezone.utc).isoformat()
    run_t0 = time.perf_counter()
    persist_summary = bool(active_phases and not opts.dry_run)
    logger.info(
      "Starting pipeline run (phases=%s, skipped=%s, force_refresh=%s, dry_run=%s).",
      ",".join(active_phases) or "none",
      ",".join(skipped_phases) or "none",
      ",".join(sorted(opts.force_refresh)) or "none",
      opts.dry_run,
    )
    with contextlib.ExitStack() as stack:
      if active_phases and not opts.dry_run and opts.acquire_lock:
        stack.enter_context(
          PipelineLock(
            self.config.pipeline_lock_path(),
            metadata={"phases": active_phases},
          )
        )
      try:
        res = await self._run_unlocked(
          opts,
          active_phases=active_phases,
          skipped_phases=skipped_phases,
          on_validation_progress=on_validation_progress,
          on_progress=on_progress,
        )
      except Exception as exc:
        if persist_summary:
          _write_last_run_summary(
            self.config,
            _build_last_run_payload(
              self.config,
              started_at=started_iso,
              finished_at=datetime.now(timezone.utc).isoformat(),
              duration_sec=time.perf_counter() - run_t0,
              executed_phases=active_phases,
              skipped_phases=skipped_phases,
              error=f"{type(exc).__name__}: {exc}",
            ),
          )
        raise
      if persist_summary:
        _write_last_run_summary(
          self.config,
          _build_last_run_payload(self.config, result=res),
        )
        _log_pipeline_run_summary(res)
      return res

  async def _run_unlocked(
    self,
    opts: PipelineRunOptions,
    *,
    active_phases: list[str],
    skipped_phases: list[str],
    on_validation_progress: ProgressCallback | None = None,
    on_progress: PipelineProgressCallback | None = None,
  ) -> PipelineRunResult:
    t0 = time.perf_counter()
    started_iso = datetime.now(timezone.utc).isoformat()
    configured_server_url = self.config.xtream.server_url

    lineup_keys = list(self.config.lineups.keys()) or ["default"]
    default_key = (
      self.config.default_lineup
      if self.config.default_lineup in lineup_keys
      else lineup_keys[0]
    )
    global_mpath = self.config.mapping_path_for()
    items: dict[str, LineupRunItem] = {
      k: LineupRunItem(
        key=k,
        label=(
          self.config.lineups[k].label if k in self.config.lineups else ""
        ),
        mapping_path=global_mpath,
      )
      for k in lineup_keys
    }

    needs_lineup = bool(
      set(active_phases) & {"lineup", "match", "validate", "export"}
    )
    needs_catalog = bool(set(active_phases) & {"catalog", "match", "validate"})

    raw_results = (
      await self._run_phase_lineups(
        lineup_keys, items, active_phases, opts, on_progress
      )
      if needs_lineup
      else {}
    )
    catalog_res = (
      await self._run_phase_catalog(active_phases, opts, on_progress)
      if needs_catalog
      else None
    )

    probes_path = self.config.resolve_path(self.config.stream_probes_path())
    shared_probes: dict[int, ProbeResult] = load_stream_probe_cache(probes_path)
    default_lu_id = (
      raw_results[default_key].raw_lineup.lineup_id
      if default_key in raw_results
      else self.config.lineup.lineup_id
    )

    (
      global_doc,
      all_lineups,
      matcher_obj,
      side_a_obj,
      rule_diagnostics,
    ) = self._run_phase_match(
      lineup_keys,
      default_lu_id,
      global_mpath,
      probes_path,
      shared_probes,
      raw_results,
      items,
      catalog_res,
      active_phases,
      needs_lineup,
      opts,
      on_progress,
    )

    probed_unique = 0
    probed_ok = 0
    probed_failed = 0
    would_probe_slots = 0
    due_streams = 0
    validation_skipped_reason: str | None = None
    validation_account_inactive = False
    if "validate" in active_phases:
      assert global_doc is not None
      val_outcome = await self._run_phase_validate(
        global_doc,
        all_lineups,
        catalog_res,
        shared_probes,
        global_mpath,
        probes_path,
        lineup_keys,
        items,
        active_phases,
        skipped_phases,
        opts,
        configured_server_url,
        on_validation_progress,
        on_progress,
      )
      probed_unique = val_outcome.probed_unique
      probed_ok = val_outcome.probed_ok
      probed_failed = val_outcome.probed_failed
      would_probe_slots = val_outcome.would_probe_slots
      due_streams = val_outcome.due_streams
      validation_skipped_reason = val_outcome.skipped_reason
      validation_account_inactive = val_outcome.account_inactive
      active_phases = val_outcome.active_phases
      skipped_phases = val_outcome.skipped_phases

    for key in lineup_keys:
      item = items[key]
      if item.mapping_doc is not None and item.lineup is not None:
        item.mappings = mapping_document_to_mapped_channels(
          item.mapping_doc, item.lineup
        )

    logo_sync_stats: LogoSyncStats | None = None
    epg_sync_status: EpgStatusDict | None = None
    ipc_reload_ack: IpcReloadAck | None = None
    if "export" in active_phases and not opts.dry_run:
      (
        logo_sync_stats,
        epg_sync_status,
        ipc_reload_ack,
      ) = await self._run_phase_export(
        lineup_keys,
        default_key,
        raw_results,
        items,
        catalog_res,
        matcher_obj,
        side_a_obj,
        active_phases,
        validation_account_inactive,
        opts,
        on_progress,
      )

    primary = items[default_key]
    return PipelineRunResult(
      started_at=started_iso,
      finished_at=datetime.now(timezone.utc).isoformat(),
      duration_sec=time.perf_counter() - t0,
      dry_run=opts.dry_run,
      executed_phases=active_phases,
      skipped_phases=skipped_phases,
      lineup_result=primary.lineup_result,
      catalog_result=catalog_res,
      lineup=primary.lineup,
      mapping_doc=primary.mapping_doc,
      mapping_path=primary.mapping_path
      if primary.mapping_doc is not None
      else None,
      mapping_saved=primary.mapping_saved,
      mappings=primary.mappings,
      validation_probed_streams=probed_unique,
      validation_probed_ok=probed_ok,
      validation_probed_failed=probed_failed,
      validation_would_probe_slots=would_probe_slots,
      validation_due_streams=due_streams,
      validation_skipped_reason=validation_skipped_reason,
      report_path=primary.report_path,
      xtream_result=primary.xtream_result,
      logo_sync_stats=logo_sync_stats,
      epg_sync_status=epg_sync_status,
      lineup_runs=items,
      config_warnings=self.config.config_warnings,
      rule_diagnostics=rule_diagnostics,
      ipc_reload_ack=ipc_reload_ack,
    )

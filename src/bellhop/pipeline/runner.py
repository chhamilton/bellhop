"""Reusable 5-phase pipeline runner for CLI and scheduling."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from collections.abc import (
  AsyncIterator,
  Awaitable,
  Callable,
  Mapping,
  Sequence,
)
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bellhop.common.api_contracts import EpgStatusDict
from bellhop.common.file_utils import write_private_json
from bellhop.common.http_utils import ClientSessionFactory, redact_url_secrets
from bellhop.common.ipc import (
  BELLHOP_RUN_TRIGGER_ENV,
  IpcReloadAck,
  PipelineLock,
  build_last_run_record,
)
from bellhop.common.tuner_usage import (
  DEFAULT_HOST_MIN_GAP_SEC,
  TunerUsageTracker,
)
from bellhop.config import AppConfig
from bellhop.logos import LogoCacheService, LogoSyncStats
from bellhop.pipeline.catalog_fetcher import (
  CatalogFetchResult,
  fetch_daily_iptv_catalog,
)
from bellhop.pipeline.export_stage import (
  format_probe_failure as _format_probe_failure,
)
from bellhop.pipeline.export_stage import run_phase_export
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
  MatcherStrictError,
  RuleDiagnostic,
  SideACacheDocument,
  ThreeBandMatcher,
  compute_projection_digest,
  partition_lineup_filters,
  project_raw_sd_lineup,
  run_side_a_cached,
  run_side_b_cached,
)
from bellhop.pipeline.models import (
  LineupChannel,
  PipelineProgressCallback,
  ProbeResult,
)
from bellhop.pipeline.providers import LineupProvider
from bellhop.pipeline.runner_types import (
  ALL_PHASES as ALL_PHASES,
)
from bellhop.pipeline.runner_types import (
  PHASE_ALIASES as PHASE_ALIASES,
)
from bellhop.pipeline.runner_types import (
  REFRESH_TARGETS as REFRESH_TARGETS,
)
from bellhop.pipeline.runner_types import (
  LineupRunItem as LineupRunItem,
)
from bellhop.pipeline.runner_types import (
  PipelineConfigError as PipelineConfigError,
)
from bellhop.pipeline.runner_types import (
  PipelineRunOptions as PipelineRunOptions,
)
from bellhop.pipeline.runner_types import (
  PipelineRunResult as PipelineRunResult,
)
from bellhop.pipeline.runner_types import (
  ValidationSession,
  count_probe_deltas,
  emit_progress,
  probe_redact_secret,
)
from bellhop.pipeline.runner_types import (
  parse_phase_tokens as parse_phase_tokens,
)
from bellhop.pipeline.runner_types import (
  parse_refresh_targets as parse_refresh_targets,
)
from bellhop.pipeline.runner_types import (
  resolve_active_phases as resolve_active_phases,
)
from bellhop.pipeline.targeted import (
  run_failed_channels_rescan,
  run_playback_failover,
  run_single_channel_rescan,
)
from bellhop.pipeline.validator import (
  ProgressCallback,
  StreamValidator,
  effective_concurrency,
)
from bellhop.xtream.client import (
  XtreamAccountInfo,
  make_upstream_tuner_fetcher,
  upstream_tuner_to_account_info,
)

logger = logging.getLogger(__name__)

_TEARDOWN_WAIT_SEC = 12.0
_TEARDOWN_POLL_INITIAL_SEC = 0.5
_TEARDOWN_POLL_STEP_SEC = 0.5
_TEARDOWN_POLL_MAX_SEC = 2.0

__all__ = [
  "ALL_PHASES",
  "PHASE_ALIASES",
  "REFRESH_TARGETS",
  "LineupRunItem",
  "PipelineConfigError",
  "PipelineRunOptions",
  "PipelineRunResult",
  "PipelineRunner",
  "_format_probe_failure",
  "parse_phase_tokens",
  "parse_refresh_targets",
  "resolve_active_phases",
]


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
  include_channel_deltas: bool = True,
) -> dict[str, Any]:
  trigger = os.environ.get(BELLHOP_RUN_TRIGGER_ENV, "").strip().lower() or "cli"
  if result is not None:
    if include_channel_deltas:
      new_ch, changed_ch, unchanged_ch, removed_ch = _extract_channel_deltas(
        result.mapping_doc
      )
    else:
      new_ch = changed_ch = unchanged_ch = removed_ch = 0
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
    redact_url_secrets(error, secrets=config.pipeline_secrets())[:300]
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
    emit_progress(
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
      emit_progress(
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
    emit_progress(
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
    emit_progress(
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
    emit_progress(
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
        save_mapping_document(
          global_doc,
          global_mpath,
          redact_secret=probe_redact_secret(self.config),
        )
        saved_flag = True
        if global_doc.last_summary.url_invalidated_streams > 0:
          save_stream_probe_cache(
            shared_probes,
            probes_path,
            redact_secret=probe_redact_secret(self.config),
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
    wait_for_teardown: bool = False,
    teardown_wait_sec: float = _TEARDOWN_WAIT_SEC,
    sleep_fn: Callable[[float], Awaitable[object]] = asyncio.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
  ) -> ValidationSession:
    if not live_xtream:
      reason = _inactive_account_reason(account.status) if account else None
      return ValidationSession(
        account=account,
        allowed_concurrency=None,
        baseline_external=0,
        redirect_keys=set(),
        skip_reason=reason,
        account_inactive=reason is not None,
        active_tracker=active_tracker,
        live_xtream=False,
        tuner_url=tuner_server_url,
      )

    assert active_tracker is not None
    pipe_acct = self.config.pipeline_account
    assert pipe_acct is not None

    usage = await active_tracker.get_usage(
      tuner_server_url, pipe_acct, purpose="validation_preflight"
    )
    if (
      wait_for_teardown
      and usage.free_slots <= 0
      and usage.is_releasing
      and not usage.upstream_error
    ):
      deadline = clock_fn() + max(0.0, teardown_wait_sec)
      delay = _TEARDOWN_POLL_INITIAL_SEC
      while (
        usage.free_slots <= 0
        and usage.is_releasing
        and not usage.upstream_error
      ):
        remaining = deadline - clock_fn()
        if remaining <= 0.0:
          break
        await sleep_fn(min(delay, remaining))
        delay = min(delay + _TEARDOWN_POLL_STEP_SEC, _TEARDOWN_POLL_MAX_SEC)
        usage = await active_tracker.get_usage(
          tuner_server_url,
          pipe_acct,
          purpose="validation_preflight",
          force_refresh=True,
        )

    if usage.upstream is not None and not usage.upstream_error:
      inactive = _inactive_account_reason(usage.upstream.status)
      if inactive is not None:
        return ValidationSession(
          account=account,
          allowed_concurrency=None,
          baseline_external=0,
          redirect_keys=set(),
          skip_reason=inactive,
          account_inactive=True,
          active_tracker=active_tracker,
          live_xtream=True,
          tuner_url=tuner_server_url,
        )
    if usage.free_slots <= 0:
      return ValidationSession(
        account=account,
        allowed_concurrency=None,
        baseline_external=0,
        redirect_keys=set(),
        skip_reason=(
          f"Upstream tuner busy "
          f"({usage.effective_active}/{usage.max_connections} active); "
          "deferring validation"
        ),
        account_inactive=False,
        active_tracker=active_tracker,
        live_xtream=True,
        tuner_url=tuner_server_url,
      )
    if usage.upstream is None or usage.upstream_error:
      return ValidationSession(
        account=account,
        allowed_concurrency=None,
        baseline_external=0,
        redirect_keys=set(),
        skip_reason=(
          "Upstream Xtream account status unavailable "
          "(tuner availability unknown)"
        ),
        account_inactive=False,
        active_tracker=active_tracker,
        live_xtream=True,
        tuner_url=tuner_server_url,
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
    # Subtract pending_teardown_slots so free_slots_for_validator does not
    # double-count releasing local connections on N > 1 accounts.
    baseline_external = max(
      0, usage.upstream_external_active - usage.pending_teardown_slots
    )
    return ValidationSession(
      account=resolved,
      allowed_concurrency=allowed_concurrency,
      baseline_external=baseline_external,
      redirect_keys=redirect_keys,
      skip_reason=None,
      account_inactive=False,
      active_tracker=active_tracker,
      live_xtream=True,
      tuner_url=tuner_server_url,
    )

  @contextlib.asynccontextmanager
  async def _open_validation_session(
    self,
    *,
    account: XtreamAccountInfo | None,
    tuner_server_url: str,
    wait_for_teardown: bool = False,
  ) -> AsyncIterator[ValidationSession]:
    xt = self.config.xtream
    pipe_acct = self.config.pipeline_account
    tuner_url = tuner_server_url.strip()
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
          host_min_gap_sec=DEFAULT_HOST_MIN_GAP_SEC,
          auto_reconcile=False,
        )
        active_tracker = local_tracker
      yield await self._preflight_validation_tuner(
        account=account,
        tuner_server_url=tuner_url,
        live_xtream=live_xtream,
        active_tracker=active_tracker,
        wait_for_teardown=wait_for_teardown,
      )
    finally:
      if local_tracker is not None:
        await local_tracker.close()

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
      save_mapping_document(
        global_doc,
        global_mpath,
        redact_secret=probe_redact_secret(self.config),
      )
      for key in lineup_keys:
        items[key].mapping_saved = True
      emit_progress(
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
    tuner_url = (configured_server_url or self.config.xtream.server_url).strip()
    async with self._open_validation_session(
      account=account,
      tuner_server_url=tuner_url,
    ) as val_session:
      if val_session.skip_reason is not None:
        logger.warning(
          "Skipping stream validation (%d streams due across %d channels): %s",
          due_streams,
          would_probe_slots,
          val_session.skip_reason,
        )
        out_act, out_skip = _mark_skipped()
        return _ValidatePhaseOutcome(
          0,
          would_probe_slots,
          due_streams,
          val_session.skip_reason,
          val_session.account_inactive,
          out_act,
          out_skip,
        )

      active_validator = val_session.build_validator(
        self.config, self._custom_validator
      )
      redact_sec = probe_redact_secret(self.config)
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
        active_validator.concurrency,
      )
      probed_unique = await validate_mapping_candidates(
        global_doc,
        all_lineups,
        self.config,
        account=val_session.account,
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
      probed_ok, probed_failed = count_probe_deltas(
        plan.due_sids, prev_probes, shared_probes
      )
      for key in lineup_keys:
        items[key].mapping_saved = True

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
    return await run_phase_export(
      self.config,
      lineup_keys,
      default_key,
      raw_results,
      items,
      catalog_res,
      matcher_obj,
      side_a_obj,
      active_phases,
      account_inactive,
      opts,
      on_progress,
      iptv_org_store=self._iptv_org_store,
      logo_service=self._logo_service,
      logo_session_factory=self._logo_session_factory,
    )

  async def _run_playback_failover(
    self, opts: PipelineRunOptions
  ) -> PipelineRunResult:
    return await run_playback_failover(self, opts)

  async def _run_single_channel_rescan(
    self, opts: PipelineRunOptions
  ) -> PipelineRunResult:
    return await run_single_channel_rescan(self, opts)

  async def _run_failed_channels_rescan(
    self,
    opts: PipelineRunOptions,
    *,
    on_validation_progress: ProgressCallback | None = None,
    on_progress: PipelineProgressCallback | None = None,
  ) -> PipelineRunResult:
    return await run_failed_channels_rescan(
      self,
      opts,
      on_validation_progress=on_validation_progress,
      on_progress=on_progress,
    )

  def _maybe_acquire_lock(
    self,
    stack: contextlib.ExitStack,
    opts: PipelineRunOptions,
    phases: Sequence[str],
  ) -> None:
    if phases and not opts.dry_run and opts.acquire_lock:
      stack.enter_context(
        PipelineLock(
          self.config.pipeline_lock_path(),
          metadata={"phases": list(phases)},
        )
      )

  async def run(
    self,
    options: PipelineRunOptions | None = None,
    *,
    on_validation_progress: ProgressCallback | None = None,
    on_progress: PipelineProgressCallback | None = None,
  ) -> PipelineRunResult:
    opts = options or PipelineRunOptions()
    targeted_modes = sum(
      bool(flag)
      for flag in (
        opts.failover_channel_id,
        opts.reprobe_channel_id,
        opts.reprobe_failed,
      )
    )
    if targeted_modes > 1:
      raise PipelineConfigError(
        "Cannot combine failover, single-channel reprobe, and failed-channel "
        "rescan modes."
      )
    if opts.failover_channel_id:
      with contextlib.ExitStack() as stack:
        self._maybe_acquire_lock(stack, opts, ["failover"])
        return await self._run_playback_failover(opts)
    if opts.reprobe_channel_id:
      with contextlib.ExitStack() as stack:
        self._maybe_acquire_lock(stack, opts, ["reprobe_channel"])
        return await self._run_single_channel_rescan(opts)
    if opts.reprobe_failed:
      started_iso = datetime.now(timezone.utc).isoformat()
      run_t0 = time.perf_counter()
      persist_summary = not opts.dry_run
      with contextlib.ExitStack() as stack:
        self._maybe_acquire_lock(stack, opts, ["reprobe_failed"])
        try:
          res = await self._run_failed_channels_rescan(
            opts,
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
                executed_phases=[],
                skipped_phases=list(ALL_PHASES),
                error=f"{type(exc).__name__}: {exc}",
              ),
            )
          raise
        is_noop = (
          res.validation_would_probe_slots == 0
          and res.validation_probed_streams == 0
          and not res.executed_phases
        )
        if persist_summary and not is_noop:
          _write_last_run_summary(
            self.config,
            _build_last_run_payload(
              self.config, result=res, include_channel_deltas=False
            ),
          )
          _log_pipeline_run_summary(res)
        return res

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
      self._maybe_acquire_lock(stack, opts, active_phases)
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

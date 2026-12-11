"""Reusable 5-phase pipeline runner for CLI and scheduling."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bellhop.common.api_contracts import EpgStatusDict
from bellhop.config import (
  DEFAULT_SD_BASE_URL,
  AppConfig,
)
from bellhop.epg.sync import build_epg_refresher_from_config
from bellhop.pipeline.catalog_fetcher import (
  CatalogFetchResult,
  fetch_daily_iptv_catalog,
)
from bellhop.pipeline.iptv_org import IptvOrgStore
from bellhop.pipeline.lineup_loader import CableLineup
from bellhop.pipeline.lineup_retriever import (
  LineupRetrievalResult,
  retrieve_raw_lineup,
  save_projected_lineup_to_snapshot,
)
from bellhop.pipeline.mapping_state import (
  MappingDocument,
  collect_slot_validation_history,
  extract_probes_from_mapping,
  load_mapping_document,
  load_stream_probe_cache,
  mapping_document_to_mapped_channels,
  reconcile_two_sided_mapping,
  save_mapping_document,
  save_stream_probe_cache,
  validate_mapping_candidates,
)
from bellhop.pipeline.matching import (
  MatcherStrictError,
  RuleDiagnostic,
  SideACacheDocument,
  ThreeBandMatcher,
  apply_lineup_filters,
  compute_projection_digest,
  project_raw_sd_lineup,
  run_side_a_cached,
  run_side_b_cached,
)
from bellhop.pipeline.models import (
  MappedChannel,
  PipelineProgressCallback,
  PipelineProgressEvent,
  ProbeResult,
)
from bellhop.pipeline.playlist import write_report
from bellhop.pipeline.providers import (
  LineupProvider,
  SchedulesDirectLineupProvider,
)
from bellhop.pipeline.validator import ProgressCallback, StreamValidator
from bellhop.pipeline.xtream_exporter import (
  XtreamExportResult,
  export_xtream_playlist_and_guide,
)
from bellhop.xtream.client import fetch_xtream_account_info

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
  "retrieve-lineup": ("lineup",),
  "retrieve_lineup": ("lineup",),
  "2": ("catalog",),
  "catalog": ("catalog",),
  "fetch": ("catalog",),
  "fetch-catalog": ("catalog",),
  "fetch_catalog": ("catalog",),
  "3": ("match",),
  "match": ("match",),
  "rough-match": ("match",),
  "rough_match": ("match",),
  "4": ("validate",),
  "validate": ("validate",),
  "validation": ("validate",),
  "validate-candidates": ("validate",),
  "validate_candidates": ("validate",),
  "5": ("export",),
  "6": ("export",),
  "export": ("export",),
  "outputs": ("export",),
  "xtream": ("export",),
  "epg": ("export",),
  "export-xtream": ("export",),
  "export_xtream": ("export",),
  "m3u8": ("export",),
  "playlist": ("export",),
  "generate": ("export",),
  "all": ALL_PHASES,
}

REFRESH_TARGETS = frozenset({"lineup", "catalog", "epg", "all"})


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
  """Parse `--force-refresh` target tokens into {'lineup', 'catalog', 'epg'}."""
  if raw_values is None:
    return set()
  if len(raw_values) == 0:
    return {"lineup", "catalog", "epg"}

  targets: set[str] = set()
  for item in raw_values:
    for tok in item.split(","):
      cleaned = tok.strip().lower()
      if not cleaned or cleaned == "all":
        return {"lineup", "catalog", "epg"}
      if cleaned not in REFRESH_TARGETS:
        raise PipelineConfigError(
          f"Unknown refresh target {tok!r}. Expected: lineup, catalog, epg, or all."
        )
      targets.add(cleaned)
  return targets or {"lineup", "catalog", "epg"}


def resolve_active_phases(
  config: AppConfig,
  *,
  include_phases: list[str] | None = None,
  skip_phases: list[str] | None = None,
) -> tuple[list[str], list[str]]:
  """Return `(active_phases, skipped_phases)` in canonical pipeline order."""
  skipped_req = set(parse_phase_tokens(skip_phases))

  if include_phases:
    base = parse_phase_tokens(include_phases)
  else:
    base = ["lineup", "catalog", "match"]
    if config.validation.enabled:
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
  validation_would_probe_slots: int = 0
  validation_skipped_reason: str | None = None
  report_path: Path | None = None
  xtream_result: XtreamExportResult | None = None
  epg_sync_status: EpgStatusDict | None = None
  lineup_runs: dict[str, LineupRunItem] = field(default_factory=dict)
  config_warnings: tuple[str, ...] = ()
  rule_diagnostics: tuple[RuleDiagnostic, ...] = ()


def _lineup_mapping_summary(
  lineup: CableLineup,
  mappings: list[MappedChannel],
  global_doc: MappingDocument,
  *,
  raw_catalog_streams: int,
) -> dict[str, Any]:
  matched_slots = sum(1 for m in mappings if m.selected is not None)
  slots_with_native = sum(
    1 for m in mappings if m.selected is not None and m.selected.has_native_epg
  )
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
    "slots_with_native_epg": slots_with_native,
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
) -> CableLineup:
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
  return apply_lineup_filters(
    projected,
    excluded_channels=lu_cfg.lineup.excluded_channels,
    exclude_audio=lu_cfg.lineup.exclude_audio,
  )


def _probe_redact_secret(config: AppConfig) -> str:
  pipe_acct = config.pipeline_account
  if config.xtream.server_url and pipe_acct is not None:
    return pipe_acct.upstream_password
  return ""


class PipelineRunner:
  """Executes selected pipeline phases against an `AppConfig`."""

  def __init__(
    self,
    config: AppConfig,
    *,
    validator: StreamValidator | None = None,
    sd_provider: LineupProvider | None = None,
    iptv_org_store: IptvOrgStore | None = None,
  ) -> None:
    self.config = config
    self._custom_validator = validator
    self._sd_provider = sd_provider
    self._iptv_org_store = iptv_org_store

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
    )

    t0 = time.perf_counter()
    started_iso = datetime.now(timezone.utc).isoformat()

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

    catalog_res: CatalogFetchResult | None = None
    probed_unique = 0
    would_probe_slots = 0
    validation_skipped_reason: str | None = None
    epg_sync_status: EpgStatusDict | None = None

    needs_lineup = bool(
      set(active_phases) & {"lineup", "match", "validate", "export"}
    )
    needs_catalog = bool(set(active_phases) & {"catalog", "match", "validate"})

    raw_results: dict[str, LineupRetrievalResult] = {}
    rule_diagnostics: tuple[RuleDiagnostic, ...] = ()

    # Phase (1): Raw Schedules Direct Lineup Retrieval
    if needs_lineup:
      force_lu = ("lineup" in active_phases) and (
        "lineup" in opts.force_refresh
      )
      cache_dir = self.config.resolve_path(self.config.cache_dir)
      lu_configs = [self.config.for_lineup(k).lineup for k in lineup_keys]
      sd_cfg = next(
        (
          lu.schedules_direct
          for lu in lu_configs
          if lu.schedules_direct.username.strip()
        ),
        self.config.lineup.schedules_direct,
      )
      sd_auto_add = any(
        lu.schedules_direct.auto_add_lineup for lu in lu_configs
      )
      shared_sd: LineupProvider = (
        self._sd_provider
        if self._sd_provider is not None
        else SchedulesDirectLineupProvider(
          username=sd_cfg.username,
          password=sd_cfg.password,
          base_url=DEFAULT_SD_BASE_URL,
          token_cache_path=cache_dir / "sd_token.json",
          auto_add_lineup=sd_auto_add,
        )
      )

      if on_progress is not None:
        on_progress(
          PipelineProgressEvent(
            stage="lineup",
            message="Retrieving lineups",
            completed=0,
            total=len(lineup_keys),
            detail="preparing",
          )
        )

      for idx, key in enumerate(lineup_keys):
        lu_cfg = self.config.for_lineup(key)
        if on_progress is not None:
          lu_lbl = lu_cfg.lineup.label or key
          on_progress(
            PipelineProgressEvent(
              stage="lineup",
              message="Retrieving lineups",
              completed=idx,
              total=len(lineup_keys),
              detail=f"{lu_lbl} ({lu_cfg.lineup.lineup_id})",
            )
          )
        lu_res = await retrieve_raw_lineup(
          lu_cfg,
          force_refresh=force_lu,
          dry_run=opts.dry_run,
          provider=shared_sd,
          on_progress=on_progress,
        )
        raw_results[key] = lu_res
        if "lineup" in active_phases:
          items[key].lineup_result = lu_res

      if on_progress is not None:
        on_progress(
          PipelineProgressEvent(
            stage="lineup",
            message="Retrieving lineups",
            completed=len(lineup_keys),
            total=len(lineup_keys),
            detail=f"{len(lineup_keys)} lineup(s) ready",
            finished=True,
          )
        )

    # Phase (2): IPTV Catalog Fetch (fetched once across all lineups)
    if needs_catalog:
      force_cat = ("catalog" in active_phases) and (
        "catalog" in opts.force_refresh
      )
      if on_progress is not None:
        on_progress(
          PipelineProgressEvent(
            stage="catalog",
            message="Fetching IPTV catalog",
            detail="player_api.php",
          )
        )
      catalog_res = await fetch_daily_iptv_catalog(
        self.config,
        force_refresh=force_cat,
        dry_run=opts.dry_run,
      )
      if on_progress is not None:
        src_note = "cached" if catalog_res.from_cache else "live"
        on_progress(
          PipelineProgressEvent(
            stage="catalog",
            message="Fetching IPTV catalog",
            completed=1,
            total=1,
            detail=f"{len(catalog_res.catalog.streams):,} streams ({src_note})",
            finished=True,
          )
        )

    # Phase (3): Two-Sided Matching, Lineup Projection & Global Mapping Join
    probes_path = self.config.resolve_path(self.config.stream_probes_path())
    shared_probes: dict[int, ProbeResult] = load_stream_probe_cache(probes_path)
    default_lu_id = (
      raw_results[default_key].raw_lineup.lineup_id
      if default_key in raw_results
      else self.config.lineup.lineup_id
    )
    global_doc: MappingDocument | None = None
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

      matcher = ThreeBandMatcher.from_store(self._iptv_org_store)
      sd_ov_paths = _collect_sd_override_paths(self.config, lineup_keys)
      side_a_doc, side_a_recomputed = run_side_a_cached(
        [raw_results[k].raw_lineup for k in lineup_keys],
        matcher=matcher,
        cache_path=self.config.resolve_path(self.config.side_a_cache_path()),
        sd_override_paths=sd_ov_paths,
        force_recompute=opts.reset_mapping,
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
        matcher=matcher,
        cache_path=self.config.resolve_path(self.config.side_b_cache_path()),
        preprocess_file=prep_file,
        overrides_file=prov_ov_file,
        force_recompute=opts.reset_mapping,
        dry_run=opts.dry_run,
        on_progress=on_progress,
      )

      rule_diagnostics = (
        *side_a_doc.diagnostics.warnings,
        *side_b_doc.diagnostics.warnings,
      )
      for diag in rule_diagnostics:
        logger.warning(
          "%s rule diagnostic [%s]: %s", diag.source, diag.kind, diag.message
        )
      if self.config.strict and rule_diagnostics:
        raise MatcherStrictError(rule_diagnostics)

      for key in lineup_keys:
        lu_res = raw_results[key]
        filtered = _project_and_filter_lineup(
          lu_res,
          self.config.for_lineup(key),
          side_a=side_a_doc,
          matcher=matcher,
          reset_mapping=opts.reset_mapping,
          dry_run=opts.dry_run,
          on_progress=on_progress,
        )
        items[key].lineup = filtered
        lu_res.lineup = filtered
        all_lineups.append(filtered)

      global_doc = reconcile_two_sided_mapping(
        existing_doc,
        all_lineups,
        catalog_res.catalog,
        self.config,
        side_a=side_a_doc,
        side_b=side_b_doc,
        matcher=matcher,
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
    else:
      if needs_lineup:
        needs_proj = bool(set(active_phases) & {"validate", "export"}) and any(
          raw_results[k].lineup is None for k in lineup_keys
        )
        if needs_proj:
          matcher = ThreeBandMatcher.from_store(self._iptv_org_store)
          sd_ov_paths = _collect_sd_override_paths(self.config, lineup_keys)
          side_a_doc, _recomp = run_side_a_cached(
            [raw_results[k].raw_lineup for k in lineup_keys],
            matcher=matcher,
            cache_path=self.config.resolve_path(
              self.config.side_a_cache_path()
            ),
            sd_override_paths=sd_ov_paths,
            force_recompute=opts.reset_mapping,
            dry_run=opts.dry_run,
            on_progress=on_progress,
          )
          rule_diagnostics = tuple(side_a_doc.diagnostics.warnings)
          for diag in rule_diagnostics:
            logger.warning(
              "%s rule diagnostic [%s]: %s",
              diag.source,
              diag.kind,
              diag.message,
            )
          if self.config.strict and rule_diagnostics:
            raise MatcherStrictError(rule_diagnostics)
          for key in lineup_keys:
            lu_res = raw_results[key]
            filtered = _project_and_filter_lineup(
              lu_res,
              self.config.for_lineup(key),
              side_a=side_a_doc,
              matcher=matcher,
              reset_mapping=opts.reset_mapping,
              dry_run=opts.dry_run,
              on_progress=on_progress,
            )
            items[key].lineup = filtered
            lu_res.lineup = filtered
            all_lineups.append(filtered)
        else:
          for key in lineup_keys:
            lu_res = raw_results[key]
            if lu_res.lineup is not None:
              lu_cfg = self.config.for_lineup(key)
              filtered = apply_lineup_filters(
                lu_res.lineup,
                excluded_channels=lu_cfg.lineup.excluded_channels,
                exclude_audio=lu_cfg.lineup.exclude_audio,
              )
              items[key].lineup = filtered
              lu_res.lineup = filtered
              all_lineups.append(filtered)

      if set(active_phases) & {"validate", "export"}:
        if global_mpath.is_file():
          global_doc = load_mapping_document(
            global_mpath, lineup_id=default_lu_id
          )
        else:
          raise FileNotFoundError(
            f"Channel mapping state file not found at {global_mpath}. "
            f"Run the `match` phase (or a full `bellhop run`) first."
          )
        for key in lineup_keys:
          items[key].mapping_doc = global_doc

    # Phase (4): Candidate-Only Stream Validation across unique global channels
    if "validate" in active_phases:
      assert global_doc is not None
      only_changed = (
        False if opts.reprobe_all else self.config.validation.only_changed
      )
      for sl in global_doc.channels.values():
        if not sl.candidates:
          continue
        pref_cand = (
          next(
            (c for c in sl.candidates if c.stream_id == sl.preferred_stream_id),
            None,
          )
          if sl.preferred_stream_id is not None
          else None
        )
        if (
          only_changed
          and sl.preferred_source in {"validated", "pinned"}
          and sl.change_status in {"unchanged", "candidates_updated"}
          and pref_cand is not None
          and pref_cand.validation_status != "unvalidated"
        ):
          continue
        would_probe_slots += 1

      if not opts.dry_run:
        account = catalog_res.catalog.account if catalog_res else None
        xt = self.config.xtream
        pipe_acct = self.config.pipeline_account
        if (
          self._custom_validator is None
          and xt.seed_json is None
          and bool(
            xt.server_url
            and pipe_acct is not None
            and pipe_acct.upstream_username
            and pipe_acct.upstream_password
          )
          and (catalog_res is None or catalog_res.from_cache)
        ):
          account = await fetch_xtream_account_info(
            self.config, account=pipe_acct
          )
        if account is not None and account.status.strip().lower() not in {
          "active",
          "unknown",
          "",
        }:
          validation_skipped_reason = (
            f"Xtream account status is {account.status!r}"
          )
          active_phases = [p for p in active_phases if p != "validate"]
          if "validate" not in skipped_phases:
            skipped_phases = [*skipped_phases, "validate"]
        elif would_probe_slots > 0:
          active_validator = self._custom_validator or StreamValidator(
            self.config, account
          )
          if not opts.reprobe_all:
            for sid, pr in shared_probes.items():
              active_validator._probe_cache.setdefault(sid, pr)
          initial_cached_sids = set(active_validator._probe_cache)

          await validate_mapping_candidates(
            global_doc,
            all_lineups,
            self.config,
            account=account,
            only_changed=only_changed,
            on_channel_done=on_validation_progress,
            on_progress=on_progress,
            validator=active_validator,
            checkpoint_path=global_mpath,
          )
          save_mapping_document(global_doc, global_mpath)
          for key in lineup_keys:
            items[key].mapping_saved = True
          shared_probes.update(extract_probes_from_mapping(global_doc))

          probed_unique = len(
            set(active_validator._probe_cache) - initial_cached_sids
          )
          shared_probes.update(active_validator._probe_cache)
          if shared_probes or self.config.is_multi_lineup_layout:
            save_stream_probe_cache(
              shared_probes,
              probes_path,
              redact_secret=_probe_redact_secret(self.config),
            )
        elif on_progress is not None:
          on_progress(
            PipelineProgressEvent(
              stage="validate",
              message="Validating streams",
              completed=0,
              total=0,
              detail="all channels already validated",
              finished=True,
            )
          )

    for key in lineup_keys:
      item = items[key]
      if item.mapping_doc is not None and item.lineup is not None:
        item.mappings = mapping_document_to_mapped_channels(
          item.mapping_doc, item.lineup
        )

    # Phase (5): Per-Lineup Reports & Xtream Bundles + Shared SQLite EPG Sync
    if "export" in active_phases and not opts.dry_run:
      raw_fallback = (
        len(catalog_res.catalog.streams) if catalog_res is not None else 0
      )
      account = catalog_res.catalog.account if catalog_res is not None else None
      should_verify_epg = (
        self.config.epg.verify and validation_skipped_reason is None
      )

      if self.config.is_multi_lineup_layout:
        base_xtream_dir = self.config.resolve_path(
          self.config.output.xtream_dir
        )
        base_report = self.config.resolve_path(self.config.output.report_path)
        for stale_file in (
          base_xtream_dir / "bellhop_xtream_playlist.json",
          base_xtream_dir / "bellhop_xtream_guide.json",
          base_report.parent / "bellhop.m3u8",
        ):
          with contextlib.suppress(OSError):
            stale_file.unlink(missing_ok=True)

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
      will_sync_epg = validation_skipped_reason is None and (
        explicit_epg or (self.config.epg.verify and has_sd_epg)
      )
      export_total = len(lineup_keys) + (1 if will_sync_epg else 0)

      for idx, key in enumerate(lineup_keys):
        lu_cfg = self.config.for_lineup(key)
        item = items[key]
        if on_progress is not None:
          on_progress(
            PipelineProgressEvent(
              stage="export",
              message="Exporting bundles & EPG",
              completed=idx,
              total=export_total,
              detail=item.label or key,
            )
          )
        assert item.lineup is not None and item.mapping_doc is not None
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
        item.xtream_result = await export_xtream_playlist_and_guide(
          item.lineup,
          item.mappings,
          lu_cfg,
          account=account,
          verify_epg=(should_verify_epg and idx == 0),
        )

      if will_sync_epg:
        if on_progress is not None:
          on_progress(
            PipelineProgressEvent(
              stage="export",
              message="Exporting bundles & EPG",
              completed=len(lineup_keys),
              total=export_total,
              detail="syncing SQLite EPG cache",
            )
          )
        refresher = build_epg_refresher_from_config(self.config)
        await asyncio.to_thread(refresher.hydrate_from_cache)
        epg_sync_status = await refresher.refresh_now(
          force=explicit_epg,
          reason="force_refresh" if explicit_epg else "pipeline",
        )
        await refresher.stop()

      if on_progress is not None:
        if epg_sync_status is not None and epg_sync_status["state"] == "ok":
          exp_detail = (
            f"{len(lineup_keys)} lineup bundle(s), "
            f"{epg_sync_status['program_count']:,} EPG listings"
          )
        elif epg_sync_status is not None:
          exp_detail = (
            epg_sync_status["last_error"]
            or f"{len(lineup_keys)} lineup bundle(s)"
          )
        else:
          exp_detail = f"{len(lineup_keys)} lineup bundle(s)"
        on_progress(
          PipelineProgressEvent(
            stage="export",
            message="Exporting bundles & EPG",
            completed=export_total,
            total=export_total,
            detail=exp_detail,
            finished=True,
          )
        )

    primary = items[default_key]
    finished_iso = datetime.now(timezone.utc).isoformat()
    return PipelineRunResult(
      started_at=started_iso,
      finished_at=finished_iso,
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
      validation_would_probe_slots=would_probe_slots,
      validation_skipped_reason=validation_skipped_reason,
      report_path=primary.report_path,
      xtream_result=primary.xtream_result,
      epg_sync_status=epg_sync_status,
      lineup_runs=items,
      config_warnings=self.config.config_warnings,
      rule_diagnostics=rule_diagnostics,
    )

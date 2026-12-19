"""Phase 5 export staging, logo sync, SQLite EPG sync, and bundle commits."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Mapping, Sequence
from typing import Any

from bellhop.common.api_contracts import EpgStatusDict
from bellhop.common.http_utils import (
  ClientSessionFactory,
  extract_explicit_private_origins,
)
from bellhop.common.ipc import IpcReloadAck, notify_serve_reload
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
  load_cached_catalog_account,
)
from bellhop.pipeline.iptv_org import IptvOrgStore
from bellhop.pipeline.lineup_loader import CableLineup
from bellhop.pipeline.lineup_retriever import LineupRetrievalResult
from bellhop.pipeline.mapping_state import MappingDocument
from bellhop.pipeline.matching import (
  LogoInfo,
  SideACacheDocument,
  SideACacheEntry,
  ThreeBandMatcher,
  load_side_a_cache,
)
from bellhop.pipeline.models import (
  MappedChannel,
  PipelineProgressCallback,
  ProbeResult,
)
from bellhop.pipeline.playlist import write_report
from bellhop.pipeline.runner_types import (
  LineupRunItem,
  PipelineRunOptions,
  emit_progress,
)
from bellhop.pipeline.xtream_exporter import (
  StagedXtreamExport,
  stage_xtream_playlist_and_guide,
)
from bellhop.xtream.client import XtreamAccountInfo

logger = logging.getLogger(__name__)


def lineup_mapping_summary(
  lineup: CableLineup,
  mappings: list[MappedChannel],
  global_doc: MappingDocument,
  *,
  raw_catalog_streams: int,
) -> dict[str, Any]:
  """Build per-lineup mapping counts and candidate-reduction metrics."""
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
    if slot is None:
      continue
    if slot.change_status == "upgraded_pending_validation":
      status_counts["upgraded"] += 1
    elif slot.change_status in status_counts:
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


def format_probe_failure(probe: ProbeResult) -> str:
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
        reasons[cid] = format_probe_failure(cand.probe)
        break
  return reasons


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


async def sync_and_apply_logos(
  config: AppConfig,
  lineup_keys: Sequence[str],
  raw_results: Mapping[str, LineupRetrievalResult],
  items: Mapping[str, LineupRunItem],
  *,
  matcher: ThreeBandMatcher | None,
  side_a_doc: SideACacheDocument | None,
  force_refresh: bool,
  dry_run: bool,
  allow_network: bool = True,
  prune: bool = False,
  iptv_org_store: IptvOrgStore | None = None,
  logo_service: LogoCacheService | None = None,
  logo_session_factory: ClientSessionFactory | None = None,
  on_progress: PipelineProgressCallback | None = None,
) -> tuple[LogoSyncStats | None, LogoCacheService | None]:
  """Sync station logos into local cache and populate mapped logo URLs."""
  if side_a_doc is not None:
    sa_entries: Mapping[str, SideACacheEntry] = side_a_doc.entries
  else:
    sa_cache = load_side_a_cache(
      config.resolve_path(config.side_a_cache_path())
    )
    sa_entries = sa_cache.entries if sa_cache is not None else {}

  station_candidates = _collect_logo_candidates_for_lineups(
    lineup_keys,
    raw_results,
    items,
    matcher=matcher,
    sa_entries=sa_entries,
    iptv_store=iptv_org_store,
  )

  if not station_candidates:
    return None, None

  logo_cfg = config.logos
  active_svc = logo_service or LogoCacheService(
    config.logos_dir(),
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
    session_factory=logo_session_factory,
  )

  if logo_cfg.enabled:
    emit_progress(
      on_progress,
      stage="logos",
      message="Syncing station logos",
      completed=0,
      total=len(station_candidates),
      detail=f"{len(station_candidates)} stations",
    )

  def _on_logo_progress(done: int, total: int, _url: str) -> None:
    emit_progress(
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
    allow_network=allow_network,
    prune=prune,
    allow_private_origins=extract_explicit_private_origins(
      [config.xtream.server_url]
    ),
    schedule_window=config.schedule_window(),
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
    emit_progress(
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


async def sync_sqlite_epg_for_staged_exports(
  config: AppConfig,
  staged_exports: Mapping[str, StagedXtreamExport],
  *,
  default_key: str,
  explicit_epg: bool,
) -> EpgStatusDict:
  """Hydrate and refresh the WAL SQLite EPG cache against staged bundles."""
  static_store = build_static_guide_store_from_bundles(
    {k: s.bundle_dict for k, s in staged_exports.items()},
    default_key=default_key,
    fallback_xmltv_url=build_passthrough_xmltv_url(config, redact_secret=False),
  )
  refresher = build_epg_refresher_from_config(config, store=static_store)
  try:
    await asyncio.to_thread(refresher.hydrate_from_cache)
    return await refresher.refresh_now(
      force=explicit_epg,
      reason="force_refresh" if explicit_epg else "pipeline",
    )
  finally:
    await refresher.stop()


async def stage_and_commit_bundles(
  config: AppConfig,
  lineup_keys: Sequence[str],
  items: Mapping[str, LineupRunItem],
  *,
  account: XtreamAccountInfo | None,
  raw_fallback: int,
  dropped_station_ids: frozenset[str],
  active_phases: Sequence[str],
  verify_epg_first: bool,
  will_sync_epg: bool = False,
  default_key: str = "",
  explicit_epg: bool = False,
  export_total: int = 0,
  notify_serve: bool = True,
  on_progress: PipelineProgressCallback | None = None,
) -> tuple[EpgStatusDict | None, IpcReloadAck | None]:
  """Write reports, stage Xtream exports, sync EPG, commit, and notify IPC."""
  epg_sync_status: EpgStatusDict | None = None
  staged_exports: dict[str, StagedXtreamExport] = {}
  try:
    for idx, key in enumerate(lineup_keys):
      lu_cfg = config.for_lineup(key)
      item = items[key]
      emit_progress(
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
      lu_summary = lineup_mapping_summary(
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
        verify_epg=(verify_epg_first and idx == 0),
        excluded_channels=item.excluded_channels,
        dropped_station_ids=dropped_station_ids,
        failed_reasons=_collect_failed_validation_reasons(item),
      )
      staged_exports[key] = staged
      item.xtream_result = staged.result

    if will_sync_epg:
      emit_progress(
        on_progress,
        stage="export",
        message="Exporting bundles & EPG",
        completed=len(lineup_keys),
        total=export_total,
        detail="syncing SQLite EPG cache",
      )
      epg_sync_status = await sync_sqlite_epg_for_staged_exports(
        config,
        staged_exports,
        default_key=default_key,
        explicit_epg=explicit_epg,
      )

    for staged in staged_exports.values():
      staged.commit()

    if config.is_multi_lineup_layout:
      base_xtream_dir = config.resolve_path(config.output.xtream_dir)
      with contextlib.suppress(OSError):
        (base_xtream_dir / "bellhop_xtream_playlist.json").unlink(
          missing_ok=True
        )
  except BaseException:
    for staged in staged_exports.values():
      staged.cleanup()
    raise

  ipc_reload_ack: IpcReloadAck | None = None
  if notify_serve:
    ipc_reload_ack = await notify_serve_reload(
      config.serve_socket_path(),
      source="pipeline",
      phases=list(active_phases),
      lineups=list(lineup_keys),
    )
  return epg_sync_status, ipc_reload_ack


async def run_phase_export(
  config: AppConfig,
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
  *,
  iptv_org_store: IptvOrgStore | None = None,
  logo_service: LogoCacheService | None = None,
  logo_session_factory: ClientSessionFactory | None = None,
) -> tuple[LogoSyncStats | None, EpgStatusDict | None, IpcReloadAck | None]:
  """Execute Phase 5 logo sync, EPG refresh, bundle commit, and pruning."""
  logo_sync_stats, active_logo_svc = await sync_and_apply_logos(
    config,
    lineup_keys,
    raw_results,
    items,
    matcher=matcher_obj,
    side_a_doc=side_a_obj,
    force_refresh=("logos" in opts.force_refresh),
    dry_run=opts.dry_run,
    prune=False,
    iptv_org_store=iptv_org_store,
    logo_service=logo_service,
    logo_session_factory=logo_session_factory,
    on_progress=on_progress,
  )
  raw_fallback = (
    len(catalog_res.catalog.streams) if catalog_res is not None else 0
  )
  account = (
    catalog_res.catalog.account
    if catalog_res is not None
    else load_cached_catalog_account(config)
  )
  should_verify_epg = config.epg.verify and not account_inactive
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
    for lu_cfg in (config.for_lineup(k) for k in lineup_keys)
  )
  will_sync_epg = (not account_inactive) and (
    explicit_epg or (config.epg.verify and has_sd_epg)
  )
  export_total = len(lineup_keys) + (1 if will_sync_epg else 0)
  sa_entries: Mapping[str, SideACacheEntry]
  if side_a_obj is not None:
    sa_entries = side_a_obj.entries
  else:
    sa_cache = load_side_a_cache(
      config.resolve_path(config.side_a_cache_path())
    )
    sa_entries = sa_cache.entries if sa_cache is not None else {}
  dropped_station_ids = frozenset(
    sid for sid, entry in sa_entries.items() if entry.status == "dropped"
  )
  epg_sync_status, ipc_reload_ack = await stage_and_commit_bundles(
    config,
    lineup_keys,
    items,
    account=account,
    raw_fallback=raw_fallback,
    dropped_station_ids=dropped_station_ids,
    active_phases=active_phases,
    verify_epg_first=should_verify_epg,
    will_sync_epg=will_sync_epg,
    default_key=default_key,
    explicit_epg=explicit_epg,
    export_total=export_total,
    notify_serve=opts.notify_serve,
    on_progress=on_progress,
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
  emit_progress(
    on_progress,
    stage="export",
    message="Exporting bundles & EPG",
    completed=export_total,
    total=export_total,
    detail=exp_detail,
    finished=True,
  )
  return logo_sync_stats, epg_sync_status, ipc_reload_ack

"""Targeted failover, single-channel rescan, and failed-channel flows."""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from bellhop.common.api_contracts import AdminChannelRescanResponseDict
from bellhop.common.file_utils import write_private_json
from bellhop.common.http_utils import ClientSessionFactory
from bellhop.common.ipc import IpcReloadAck
from bellhop.config import AppConfig
from bellhop.logos import LogoCacheService
from bellhop.pipeline.catalog_fetcher import load_cached_catalog_account
from bellhop.pipeline.export_stage import (
  stage_and_commit_bundles,
  sync_and_apply_logos,
)
from bellhop.pipeline.iptv_org import IptvOrgStore
from bellhop.pipeline.lineup_loader import CableLineup
from bellhop.pipeline.lineup_retriever import (
  LineupRetrievalResult,
  load_cached_raw_lineup,
)
from bellhop.pipeline.mapping_state import (
  ChannelMappingSlot,
  MappingDocument,
  build_failed_channels_validation_plan,
  build_single_channel_validation_plan,
  load_mapping_document,
  load_stream_probe_cache,
  mapping_document_to_mapped_channels,
  save_mapping_document,
  save_stream_probe_cache,
  sync_slots_for_streams,
  validate_mapping_candidates,
)
from bellhop.pipeline.matching import (
  SideACacheDocument,
  ThreeBandMatcher,
  load_side_a_cache,
  partition_lineup_filters,
  project_raw_sd_lineup,
)
from bellhop.pipeline.models import PipelineProgressCallback, ProbeResult
from bellhop.pipeline.runner_types import (
  ALL_PHASES,
  LineupRunItem,
  PipelineRunOptions,
  PipelineRunResult,
  ValidationSession,
  count_probe_deltas,
  probe_redact_secret,
)
from bellhop.pipeline.validator import (
  ProgressCallback,
  StreamProbeTask,
  StreamValidator,
)
from bellhop.xtream.client import XtreamAccountInfo

logger = logging.getLogger(__name__)


class TargetedRunnerHost(Protocol):
  """Minimal runner surface required by targeted failover/rescan flows."""

  config: AppConfig
  _iptv_org_store: IptvOrgStore | None
  _logo_service: LogoCacheService | None
  _logo_session_factory: ClientSessionFactory | None
  _custom_validator: StreamValidator | None

  def _open_validation_session(
    self,
    *,
    account: XtreamAccountInfo | None,
    tuner_server_url: str,
    wait_for_teardown: bool = False,
  ) -> AbstractAsyncContextManager[ValidationSession]: ...


@dataclass(slots=True)
class CachedTargetedLineups:
  """Cached projected lineups shared across targeted failover/rescan runs."""

  active_keys: list[str]
  raw_results: dict[str, LineupRetrievalResult]
  items: dict[str, LineupRunItem]
  all_lineups: list[CableLineup]
  side_a_cache: SideACacheDocument | None
  matcher: ThreeBandMatcher | None


def write_targeted_result_json(
  path: Path | None, payload: Mapping[str, Any]
) -> None:
  """Write an owner-only JSON result payload when `path` is provided."""
  if path is None:
    return
  write_private_json(path, dict(payload))


def find_mapping_slot(
  doc: MappingDocument, identifier: str
) -> ChannelMappingSlot | None:
  """Find a mapping slot by channel ID, Gracenote station ID, or dial chno."""
  cleaned = identifier.strip()
  if not cleaned:
    return None
  direct = doc.channels.get(cleaned)
  if direct is not None:
    return direct
  for slot in doc.channels.values():
    if slot.gracenote_station_id and slot.gracenote_station_id == cleaned:
      return slot
  if cleaned.isdigit():
    target_chno = int(cleaned)
    for slot in doc.channels.values():
      if slot.chno == target_chno:
        return slot
  return None


def make_targeted_run_result(
  *,
  started_iso: str,
  t0: float,
  dry_run: bool,
  phases: list[str],
  mapping_doc: MappingDocument | None = None,
  mapping_path: Path | None = None,
  mapping_saved: bool = False,
  probed: int = 0,
  probed_ok: int = 0,
  probed_failed: int = 0,
  due_streams: int = 0,
  would_probe_slots: int = 0,
  skipped_reason: str | None = None,
  ipc_reload_ack: IpcReloadAck | None = None,
) -> PipelineRunResult:
  """Build a `PipelineRunResult` for targeted failover or rescan runs."""
  return PipelineRunResult(
    started_at=started_iso,
    finished_at=datetime.now(timezone.utc).isoformat(),
    duration_sec=time.perf_counter() - t0,
    dry_run=dry_run,
    executed_phases=phases,
    skipped_phases=[p for p in ALL_PHASES if p not in phases],
    mapping_doc=mapping_doc,
    mapping_path=mapping_path,
    mapping_saved=mapping_saved,
    validation_probed_streams=probed,
    validation_probed_ok=probed_ok,
    validation_probed_failed=probed_failed,
    validation_would_probe_slots=would_probe_slots,
    validation_due_streams=due_streams,
    validation_skipped_reason=skipped_reason,
    config_warnings=(),
    ipc_reload_ack=ipc_reload_ack,
  )


def load_cached_lineups_for_targeted(
  host: TargetedRunnerHost,
  global_doc: MappingDocument,
  global_mpath: Path,
) -> CachedTargetedLineups:
  """Load and project cached lineup snapshots for fast targeted exports."""
  lineup_keys = list(host.config.lineups.keys()) or ["default"]
  raw_results: dict[str, LineupRetrievalResult] = {}
  items: dict[str, LineupRunItem] = {}
  all_lineups: list[CableLineup] = []
  side_a_cache = load_side_a_cache(
    host.config.resolve_path(host.config.side_a_cache_path())
  )
  matcher: ThreeBandMatcher | None = None
  active_keys: list[str] = []
  for key in lineup_keys:
    lu_cfg = host.config.for_lineup(key)
    lu_res = load_cached_raw_lineup(lu_cfg)
    if lu_res is None:
      logger.warning(
        "Cached lineup snapshot missing or invalid for %r; skipping fast export.",
        key,
      )
      continue
    if lu_res.lineup is None:
      if side_a_cache is None:
        logger.warning(
          "Side A cache missing; cannot project cached lineup %r.", key
        )
        continue
      if matcher is None:
        matcher = ThreeBandMatcher.from_store(host._iptv_org_store)
      projected = project_raw_sd_lineup(
        lu_res.raw_lineup, side_a=side_a_cache, matcher=matcher
      )
      lu_res.lineup = projected
    filtered, excluded_items = partition_lineup_filters(
      lu_res.lineup,
      excluded_channels=lu_cfg.lineup.excluded_channels,
      exclude_audio=lu_cfg.lineup.exclude_audio,
    )
    lu_res.lineup = filtered
    raw_results[key] = lu_res
    item = LineupRunItem(
      key=key,
      label=host.config.lineups[key].label
      if key in host.config.lineups
      else "",
      lineup_result=lu_res,
      lineup=filtered,
      mapping_doc=global_doc,
      mapping_path=global_mpath,
      mapping_saved=True,
      mappings=[],
      excluded_channels=excluded_items,
    )
    items[key] = item
    all_lineups.append(filtered)
    active_keys.append(key)
  return CachedTargetedLineups(
    active_keys=active_keys,
    raw_results=raw_results,
    items=items,
    all_lineups=all_lineups,
    side_a_cache=side_a_cache,
    matcher=matcher,
  )


async def fast_export_from_mapping(
  host: TargetedRunnerHost,
  global_doc: MappingDocument,
  global_mpath: Path,
  *,
  notify_serve: bool,
  cached_lineups: CachedTargetedLineups | None = None,
  active_phases: Sequence[str] = ("export",),
) -> tuple[bool, IpcReloadAck | None]:
  """Re-export bundles from mapping state without network logo fetches."""
  if cached_lineups is None:
    cached_lineups = load_cached_lineups_for_targeted(
      host, global_doc, global_mpath
    )
  if not cached_lineups.active_keys:
    return False, None

  for key in cached_lineups.active_keys:
    item = cached_lineups.items[key]
    assert item.lineup is not None
    item.mappings = mapping_document_to_mapped_channels(global_doc, item.lineup)

  await sync_and_apply_logos(
    host.config,
    cached_lineups.active_keys,
    cached_lineups.raw_results,
    cached_lineups.items,
    matcher=cached_lineups.matcher,
    side_a_doc=cached_lineups.side_a_cache,
    force_refresh=False,
    dry_run=False,
    allow_network=False,
    prune=False,
    iptv_org_store=host._iptv_org_store,
    logo_service=host._logo_service,
    logo_session_factory=host._logo_session_factory,
  )
  account = load_cached_catalog_account(host.config)
  sa_entries = (
    cached_lineups.side_a_cache.entries
    if cached_lineups.side_a_cache is not None
    else {}
  )
  dropped_station_ids = frozenset(
    sid for sid, entry in sa_entries.items() if entry.status == "dropped"
  )
  _epg_status, ipc_ack = await stage_and_commit_bundles(
    host.config,
    cached_lineups.active_keys,
    cached_lineups.items,
    account=account,
    raw_fallback=global_doc.last_summary.raw_catalog_streams,
    dropped_station_ids=dropped_station_ids,
    active_phases=list(active_phases),
    verify_epg_first=False,
    notify_serve=notify_serve,
  )
  return True, ipc_ack


async def _probe_with_rollback_retry(
  active_validator: StreamValidator,
  tasks: Sequence[StreamProbeTask],
) -> tuple[dict[int, ProbeResult], set[int]]:
  probed_results = dict(await active_validator.validate_streams(tasks))
  rolled_back = set(getattr(active_validator, "rolled_back_sids", ()))
  if not (rolled_back and not active_validator.aborted_by_tuner_busy):
    return probed_results, rolled_back

  confirmed_sids = {k for k in probed_results if k not in rolled_back}
  retry_tasks = [
    t
    for t in tasks
    if t.stream.stream_id in rolled_back
    and t.stream.stream_id not in confirmed_sids
  ]
  if not retry_tasks:
    return probed_results, rolled_back

  rolled_attr = getattr(active_validator, "rolled_back_sids", None)
  if isinstance(rolled_attr, set):
    rolled_attr.clear()
  retry_results = await active_validator.validate_streams(retry_tasks)
  retry_rolled = set(getattr(active_validator, "rolled_back_sids", ()))
  probed_results.update(
    {sid: pr for sid, pr in retry_results.items() if sid not in retry_rolled}
  )
  rolled_back = (rolled_back - set(retry_results)) | retry_rolled
  return probed_results, rolled_back


async def run_playback_failover(
  host: TargetedRunnerHost, opts: PipelineRunOptions
) -> PipelineRunResult:
  """Record inline `/black.ts` failover observations and re-export bundles."""
  t0 = time.perf_counter()
  started_iso = datetime.now(timezone.utc).isoformat()
  cid = (opts.failover_channel_id or "").strip()
  global_mpath = host.config.mapping_path_for()
  probes_path = host.config.resolve_path(host.config.stream_probes_path())

  if not global_mpath.is_file():
    write_targeted_result_json(
      opts.result_json_path,
      {
        "ok": False,
        "channel_id": cid,
        "previous_stream_id": None,
        "selected_stream_id": None,
        "channel_offline": False,
        "changed": False,
      },
    )
    return make_targeted_run_result(
      started_iso=started_iso, t0=t0, dry_run=opts.dry_run, phases=[]
    )

  global_doc = load_mapping_document(
    global_mpath, lineup_id=host.config.lineup.lineup_id
  )
  slot = find_mapping_slot(global_doc, cid)
  if slot is None:
    write_targeted_result_json(
      opts.result_json_path,
      {
        "ok": False,
        "channel_id": cid,
        "previous_stream_id": None,
        "selected_stream_id": None,
        "channel_offline": False,
        "changed": False,
      },
    )
    return make_targeted_run_result(
      started_iso=started_iso,
      t0=t0,
      dry_run=opts.dry_run,
      phases=[],
      mapping_doc=global_doc,
      mapping_path=global_mpath,
    )

  shared_probes = load_stream_probe_cache(probes_path)
  prev_sid = slot.preferred_stream_id
  now_iso = datetime.now(timezone.utc).isoformat()
  failed_set = {sid for sid in opts.failover_failed_sids if sid > 0}
  touched_sids: set[int] = set()
  cleared_active_fp = ""

  for cand in slot.candidates:
    if cand.stream_id in failed_set:
      fp = cand.stream_fingerprint()
      shared_probes[cand.stream_id] = ProbeResult(
        stream_id=cand.stream_id,
        url=cand.direct_source or "",
        ok=False,
        error="Offline placeholder (black.ts observed during playback)",
        stream_fingerprint=fp,
        checked_at=now_iso,
      )
      touched_sids.add(cand.stream_id)

  active_sid = (
    opts.failover_active_sid
    if (opts.failover_active_sid and opts.failover_active_sid > 0)
    else None
  )
  if active_sid is not None and active_sid not in failed_set:
    existing_pr = shared_probes.get(active_sid)
    active_cand = next(
      (c for c in slot.candidates if c.stream_id == active_sid), None
    )
    if (existing_pr is not None and not existing_pr.ok) or (
      active_cand is not None
      and (
        active_cand.validation_status == "invalid"
        or (active_cand.probe is not None and not active_cand.probe.ok)
      )
    ):
      if active_cand is not None:
        cleared_active_fp = active_cand.stream_fingerprint()
      elif existing_pr is not None:
        cleared_active_fp = existing_pr.stream_fingerprint
      shared_probes.pop(active_sid, None)
      touched_sids.add(active_sid)

    if cleared_active_fp:
      for other_slot in global_doc.channels.values():
        for cand in other_slot.candidates:
          if (
            cand.stream_id == active_sid
            and cand.stream_fingerprint() == cleared_active_fp
          ):
            cand.probe = None
            cand.validation_status = "unvalidated"

  cached_lineups = load_cached_lineups_for_targeted(
    host, global_doc, global_mpath
  )
  check_audio = getattr(host._custom_validator, "_check_audio_language", True)
  changed_cids = sync_slots_for_streams(
    global_doc,
    cached_lineups.all_lineups,
    shared_probes,
    target_sids=touched_sids,
    check_audio_language=check_audio,
  )

  if active_sid is not None and active_sid not in failed_set:
    promoted = next(
      (c for c in slot.candidates if c.stream_id == active_sid), None
    )
    if (
      promoted is not None
      and promoted.validation_status != "invalid"
      and slot.preferred_stream_id != active_sid
    ):
      slot.preferred_stream_id = active_sid
      slot.preferred_source = (
        "validated"
        if promoted.probe is not None and promoted.probe.ok
        else "matched"
      )
      if slot.change_status == "unmatched":
        slot.change_status = "replaced_invalid"
      slot.change_detail = (
        f"Promoted live backup stream #{active_sid} ({promoted.name})"
      )
      changed_cids.add(slot.channel_id)

  any_changed = bool(changed_cids) or bool(cleared_active_fp)
  should_persist = bool(not opts.dry_run and (touched_sids or any_changed))
  exported = False
  ipc_ack: IpcReloadAck | None = None
  if should_persist:
    redact_sec = probe_redact_secret(host.config)
    global_doc.updated_at = datetime.now(timezone.utc).isoformat()
    save_stream_probe_cache(
      shared_probes, probes_path, redact_secret=redact_sec
    )
    save_mapping_document(global_doc, global_mpath, redact_secret=redact_sec)
    if any_changed or slot.preferred_stream_id is None:
      exported, ipc_ack = await fast_export_from_mapping(
        host,
        global_doc,
        global_mpath,
        notify_serve=opts.notify_serve,
        cached_lineups=cached_lineups,
      )

  channel_offline = slot.preferred_stream_id is None
  write_targeted_result_json(
    opts.result_json_path,
    {
      "ok": True,
      "channel_id": slot.channel_id,
      "previous_stream_id": prev_sid,
      "selected_stream_id": slot.preferred_stream_id,
      "channel_offline": channel_offline,
      "changed": any_changed,
    },
  )
  logger.info(
    "Inline playback failover for %s: failed=%s active=%s "
    "(prev=%s -> selected=%s, offline=%s, updated_slots=%d).",
    slot.channel_id,
    sorted(failed_set),
    active_sid,
    prev_sid,
    slot.preferred_stream_id,
    channel_offline,
    len(changed_cids),
  )
  return make_targeted_run_result(
    started_iso=started_iso,
    t0=t0,
    dry_run=opts.dry_run,
    phases=["export"] if exported else [],
    mapping_doc=global_doc,
    mapping_path=global_mpath,
    mapping_saved=should_persist,
    ipc_reload_ack=ipc_ack,
  )


async def run_single_channel_rescan(
  host: TargetedRunnerHost, opts: PipelineRunOptions
) -> PipelineRunResult:
  """Reprobe every candidate stream for one channel and re-export on change."""
  t0 = time.perf_counter()
  started_iso = datetime.now(timezone.utc).isoformat()
  req_cid = (opts.reprobe_channel_id or "").strip()
  global_mpath = host.config.mapping_path_for()
  probes_path = host.config.resolve_path(host.config.stream_probes_path())

  def _emit_rescan_payload(
    *,
    ok: bool,
    channel_id: str,
    started: bool,
    status: str,
    probed_streams: int = 0,
    probed_ok: int = 0,
    probed_failed: int = 0,
    previous_stream_id: int | None = None,
    selected_stream_id: int | None = None,
    changed: bool = False,
    message: str,
  ) -> None:
    payload: AdminChannelRescanResponseDict = {
      "ok": ok,
      "channel_id": channel_id,
      "started": started,
      "status": status,
      "probed_streams": probed_streams,
      "probed_ok": probed_ok,
      "probed_failed": probed_failed,
      "previous_stream_id": previous_stream_id,
      "selected_stream_id": selected_stream_id,
      "changed": changed,
      "message": message,
    }
    write_targeted_result_json(opts.result_json_path, payload)

  if not global_mpath.is_file():
    _emit_rescan_payload(
      ok=False,
      channel_id=req_cid,
      started=False,
      status="not_found",
      message="Channel mapping state file not found.",
    )
    return make_targeted_run_result(
      started_iso=started_iso, t0=t0, dry_run=opts.dry_run, phases=[]
    )

  global_doc = load_mapping_document(
    global_mpath, lineup_id=host.config.lineup.lineup_id
  )
  slot = find_mapping_slot(global_doc, req_cid)
  if slot is None:
    _emit_rescan_payload(
      ok=False,
      channel_id=req_cid,
      started=False,
      status="not_found",
      message=f"Channel {req_cid!r} was not found in mapping state.",
    )
    return make_targeted_run_result(
      started_iso=started_iso,
      t0=t0,
      dry_run=opts.dry_run,
      phases=[],
      mapping_doc=global_doc,
      mapping_path=global_mpath,
    )

  prev_sid = slot.preferred_stream_id
  plan = build_single_channel_validation_plan(global_doc, slot)
  tasks = plan.tasks
  fp_by_sid = {task.stream.stream_id: task.stream_fingerprint for task in tasks}

  if not tasks:
    _emit_rescan_payload(
      ok=True,
      channel_id=slot.channel_id,
      started=False,
      status="unchanged",
      previous_stream_id=prev_sid,
      selected_stream_id=slot.preferred_stream_id,
      message=f"Channel {slot.name or slot.channel_id} has no candidate streams.",
    )
    return make_targeted_run_result(
      started_iso=started_iso,
      t0=t0,
      dry_run=opts.dry_run,
      phases=[],
      mapping_doc=global_doc,
      mapping_path=global_mpath,
    )

  if opts.dry_run:
    _emit_rescan_payload(
      ok=True,
      channel_id=slot.channel_id,
      started=False,
      status="unchanged",
      previous_stream_id=prev_sid,
      selected_stream_id=slot.preferred_stream_id,
      message="Dry run: skipped live stream probing.",
    )
    return make_targeted_run_result(
      started_iso=started_iso,
      t0=t0,
      dry_run=True,
      phases=[],
      mapping_doc=global_doc,
      mapping_path=global_mpath,
    )

  account = load_cached_catalog_account(host.config)
  async with host._open_validation_session(
    account=account,
    tuner_server_url=host.config.xtream.server_url,
    wait_for_teardown=True,
  ) as val_session:
    if val_session.skip_reason is not None:
      _emit_rescan_payload(
        ok=False,
        channel_id=slot.channel_id,
        started=False,
        status="error" if val_session.account_inactive else "busy",
        previous_stream_id=prev_sid,
        selected_stream_id=slot.preferred_stream_id,
        message=val_session.skip_reason,
      )
      return make_targeted_run_result(
        started_iso=started_iso,
        t0=t0,
        dry_run=opts.dry_run,
        phases=[],
        mapping_doc=global_doc,
        mapping_path=global_mpath,
        skipped_reason=val_session.skip_reason,
      )

    active_validator = val_session.build_validator(
      host.config, host._custom_validator
    )
    probed_results, rolled_back = await _probe_with_rollback_retry(
      active_validator, tasks
    )
    shared_probes = load_stream_probe_cache(probes_path)
    now_iso = datetime.now(timezone.utc).isoformat()
    applied_sids: set[int] = set()
    probed_ok = 0
    probed_failed = 0
    for sid, raw_pr in probed_results.items():
      if sid in rolled_back:
        continue
      pr = raw_pr
      if not pr.stream_fingerprint and sid in fp_by_sid:
        pr = replace(pr, stream_fingerprint=fp_by_sid[sid])
      if not pr.checked_at:
        pr = replace(pr, checked_at=now_iso)
      shared_probes[sid] = pr
      applied_sids.add(sid)
      if pr.ok:
        probed_ok += 1
      else:
        probed_failed += 1

    cached_lineups = load_cached_lineups_for_targeted(
      host, global_doc, global_mpath
    )
    check_audio = getattr(host._custom_validator, "_check_audio_language", True)
    changed_cids = sync_slots_for_streams(
      global_doc,
      cached_lineups.all_lineups,
      shared_probes,
      target_sids=applied_sids,
      newly_probed_sids=applied_sids,
      check_audio_language=check_audio,
    )
    exported = False
    ipc_ack: IpcReloadAck | None = None
    if applied_sids:
      redact_sec = probe_redact_secret(host.config)
      global_doc.updated_at = now_iso
      save_stream_probe_cache(
        shared_probes, probes_path, redact_secret=redact_sec
      )
      save_mapping_document(global_doc, global_mpath, redact_secret=redact_sec)
      if changed_cids or slot.preferred_stream_id is None:
        exported, ipc_ack = await fast_export_from_mapping(
          host,
          global_doc,
          global_mpath,
          notify_serve=opts.notify_serve,
          cached_lineups=cached_lineups,
          active_phases=("validate", "export"),
        )

    status = (
      "active" if slot.preferred_stream_id is not None else "failed_validation"
    )
    preempted_reason: str | None = None
    phases_run: list[str] = []
    if not applied_sids:
      if active_validator.aborted_by_tuner_busy:
        preempted_reason = (
          active_validator.preempted_reason
          or "Upstream tuner busy; rescan deferred."
        )
        status = "busy"
        msg_empty = preempted_reason
      else:
        status = "error"
        msg_empty = "No candidate stream probes completed."
        preempted_reason = msg_empty
      _emit_rescan_payload(
        ok=False,
        channel_id=slot.channel_id,
        started=False,
        status=status,
        previous_stream_id=prev_sid,
        selected_stream_id=slot.preferred_stream_id,
        message=msg_empty,
      )
    else:
      phases_run.append("validate")
      if exported:
        phases_run.append("export")
      ch_label = slot.name or slot.channel_id
      preempt_note = ""
      if active_validator.aborted_by_tuner_busy:
        preempted_reason = (
          active_validator.preempted_reason
          or "Upstream tuner busy; rescan yielded early."
        )
        preempt_note = f" (stopped early: {preempted_reason})"
      if status == "active":
        msg = (
          f"Rescanned {ch_label}: {probed_ok}/{len(applied_sids)} stream(s) "
          f"healthy (active stream #{slot.preferred_stream_id}){preempt_note}."
        )
      else:
        msg = (
          f"Rescanned {ch_label}: {probed_ok}/{len(applied_sids)} stream(s) "
          f"healthy; channel remains offline{preempt_note}."
        )
      _emit_rescan_payload(
        ok=True,
        channel_id=slot.channel_id,
        started=True,
        status=status,
        probed_streams=len(applied_sids),
        probed_ok=probed_ok,
        probed_failed=probed_failed,
        previous_stream_id=prev_sid,
        selected_stream_id=slot.preferred_stream_id,
        changed=bool(changed_cids),
        message=msg,
      )
    logger.info(
      "Single-channel rescan for %s: probed=%d ok=%d failed=%d "
      "(prev=%s -> selected=%s, status=%s).",
      slot.channel_id,
      len(applied_sids),
      probed_ok,
      probed_failed,
      prev_sid,
      slot.preferred_stream_id,
      status,
    )
    return make_targeted_run_result(
      started_iso=started_iso,
      t0=t0,
      dry_run=opts.dry_run,
      phases=phases_run,
      mapping_doc=global_doc,
      mapping_path=global_mpath,
      mapping_saved=bool(applied_sids),
      probed=len(applied_sids),
      probed_ok=probed_ok,
      probed_failed=probed_failed,
      skipped_reason=preempted_reason,
      ipc_reload_ack=ipc_ack,
    )


async def run_failed_channels_rescan(
  host: TargetedRunnerHost,
  opts: PipelineRunOptions,
  *,
  on_validation_progress: ProgressCallback | None = None,
  on_progress: PipelineProgressCallback | None = None,
) -> PipelineRunResult:
  """Reprobe candidate streams for all currently failed channels."""
  t0 = time.perf_counter()
  started_iso = datetime.now(timezone.utc).isoformat()
  global_mpath = host.config.mapping_path_for()
  probes_path = host.config.resolve_path(host.config.stream_probes_path())
  if not global_mpath.is_file():
    return make_targeted_run_result(
      started_iso=started_iso,
      t0=t0,
      dry_run=opts.dry_run,
      phases=[],
      skipped_reason="Channel mapping state file not found.",
    )

  global_doc = load_mapping_document(
    global_mpath, lineup_id=host.config.lineup.lineup_id
  )
  shared_probes = load_stream_probe_cache(probes_path)
  plan = build_failed_channels_validation_plan(global_doc)
  due_streams = len(plan.tasks)
  would_probe_slots = len(plan.affected_channel_ids)
  if opts.dry_run or not plan.tasks:
    return make_targeted_run_result(
      started_iso=started_iso,
      t0=t0,
      dry_run=opts.dry_run,
      phases=[],
      mapping_doc=global_doc,
      mapping_path=global_mpath,
      mapping_saved=False,
      due_streams=due_streams,
      would_probe_slots=would_probe_slots,
    )

  account = load_cached_catalog_account(host.config)
  async with host._open_validation_session(
    account=account,
    tuner_server_url=host.config.xtream.server_url,
    wait_for_teardown=True,
  ) as val_session:
    if val_session.skip_reason is not None:
      logger.warning(
        "Skipping failed-channel rescan (%d streams across %d channels): %s",
        due_streams,
        would_probe_slots,
        val_session.skip_reason,
      )
      return make_targeted_run_result(
        started_iso=started_iso,
        t0=t0,
        dry_run=opts.dry_run,
        phases=[],
        mapping_doc=global_doc,
        mapping_path=global_mpath,
        due_streams=due_streams,
        would_probe_slots=would_probe_slots,
        skipped_reason=val_session.skip_reason,
      )

    cached_lineups = load_cached_lineups_for_targeted(
      host, global_doc, global_mpath
    )
    active_validator = val_session.build_validator(
      host.config, host._custom_validator
    )
    redact_sec = probe_redact_secret(host.config)
    prev_probes = dict(shared_probes)
    logger.info(
      "Starting failed-channel rescan: %d streams across %d affected "
      "channels (concurrency=%d).",
      due_streams,
      would_probe_slots,
      active_validator.concurrency,
    )
    probed_unique = await validate_mapping_candidates(
      global_doc,
      cached_lineups.all_lineups,
      host.config,
      account=val_session.account,
      shared_probes=shared_probes,
      plan=plan,
      on_channel_done=on_validation_progress,
      on_progress=on_progress,
      validator=active_validator,
      checkpoint_path=global_mpath,
      probes_checkpoint_path=probes_path,
      redact_secret=redact_sec,
      targeted_slots_only=True,
    )
    probed_ok, probed_failed = count_probe_deltas(
      plan.due_sids, prev_probes, shared_probes
    )

    exported = False
    ipc_ack: IpcReloadAck | None = None
    phases_run: list[str] = []
    if probed_unique > 0:
      phases_run.append("validate")
      exported, ipc_ack = await fast_export_from_mapping(
        host,
        global_doc,
        global_mpath,
        notify_serve=opts.notify_serve,
        cached_lineups=cached_lineups,
        active_phases=("validate", "export"),
      )
      if exported:
        phases_run.append("export")

    preempted_reason: str | None = None
    if active_validator.aborted_by_tuner_busy:
      preempted_reason = (
        active_validator.preempted_reason
        or "Upstream tuner busy; failed-channel rescan yielded cleanly."
      )
      logger.warning(
        "Failed-channel rescan stopped early: probed %d/%d streams "
        "(ok=%d, failed=%d): %s",
        probed_unique,
        due_streams,
        probed_ok,
        probed_failed,
        preempted_reason,
      )
    else:
      logger.info(
        "Failed-channel rescan completed: probed %d/%d streams "
        "(ok=%d, failed=%d).",
        probed_unique,
        due_streams,
        probed_ok,
        probed_failed,
      )

    return make_targeted_run_result(
      started_iso=started_iso,
      t0=t0,
      dry_run=opts.dry_run,
      phases=phases_run,
      mapping_doc=global_doc,
      mapping_path=global_mpath,
      mapping_saved=bool(probed_unique > 0),
      probed=probed_unique,
      probed_ok=probed_ok,
      probed_failed=probed_failed,
      due_streams=due_streams,
      would_probe_slots=would_probe_slots,
      skipped_reason=preempted_reason,
      ipc_reload_ack=ipc_ack,
    )

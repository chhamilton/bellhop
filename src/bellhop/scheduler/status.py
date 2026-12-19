"""Admin pipeline status, coverage matrix, and last-run inspection helpers."""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from bellhop.common.api_contracts import (
  AdminGlobalCoverageDict,
  AdminLastRunDict,
  AdminLineupHealthDict,
  AdminPipelineLockDict,
  AdminProbingHealthDict,
  AdminScheduleDict,
)
from bellhop.common.dial import dedup_feed_key, resolve_channel_id
from bellhop.common.export_bundle import ExportBundleReader
from bellhop.common.file_utils import read_json_mapping
from bellhop.common.ipc import (
  empty_admin_global_coverage,
  empty_admin_last_run,
  inspect_pipeline_lock,
)
from bellhop.common.text_utils import safe_float, safe_int
from bellhop.config import AppConfig
from bellhop.scheduler.freshness import (
  IndexedMappingState,
  ProbeState,
  find_due_pipeline_reasons,
  iter_slot_candidates,
  load_mapping_and_probes,
)

_FeedMeta = tuple[str | None, str | None, bool]


class SyncStatusSource(Protocol):
  """Minimal scheduler interface needed for admin pipeline status checks."""

  @property
  def is_sync_in_progress(self) -> bool: ...


@dataclass(frozen=True, slots=True)
class AdminPipelineSnapshot:
  """Consolidated scheduler, lock, last-run, coverage, & probing status."""

  pipeline_lock: AdminPipelineLockDict
  schedule: AdminScheduleDict
  last_run: AdminLastRunDict
  coverage: AdminGlobalCoverageDict
  lineups: tuple[AdminLineupHealthDict, ...]
  probing: AdminProbingHealthDict


def _str_list(raw: object) -> list[str]:
  if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
    return [str(x).strip() for x in raw if str(x).strip()]
  return []


def read_admin_last_run(config: AppConfig) -> AdminLastRunDict:
  """Read the latest pipeline run summary from `last_run.json` or mapping."""
  raw = read_json_mapping(config.last_run_path())
  if raw is not None:
    dur_raw = raw.get("duration_sec")
    dur = (
      round(safe_float(dur_raw, 0.0), 2)
      if isinstance(dur_raw, (int, float)) and not isinstance(dur_raw, bool)
      else None
    )
    val_reason = raw.get("validation_skipped_reason")
    err_raw = raw.get("error")
    return {
      "has_run": True,
      "status": str(raw.get("status") or "ok").strip() or "ok",
      "trigger": str(raw.get("trigger") or "cli").strip() or "cli",
      "started_at": str(raw.get("started_at") or "").strip() or None,
      "finished_at": str(raw.get("finished_at") or "").strip() or None,
      "duration_sec": dur,
      "executed_phases": _str_list(raw.get("executed_phases")),
      "skipped_phases": _str_list(raw.get("skipped_phases")),
      "new_channels": max(0, safe_int(raw.get("new_channels"), 0)),
      "changed_channels": max(0, safe_int(raw.get("changed_channels"), 0)),
      "unchanged_channels": max(0, safe_int(raw.get("unchanged_channels"), 0)),
      "removed_channels": max(0, safe_int(raw.get("removed_channels"), 0)),
      "probed_streams": max(0, safe_int(raw.get("probed_streams"), 0)),
      "probed_ok": max(0, safe_int(raw.get("probed_ok"), 0)),
      "probed_failed": max(0, safe_int(raw.get("probed_failed"), 0)),
      "validation_due": max(0, safe_int(raw.get("validation_due"), 0)),
      "validation_skipped_reason": (
        str(val_reason).strip() if isinstance(val_reason, str) else None
      )
      or None,
      "error": (str(err_raw).strip() if isinstance(err_raw, str) else None)
      or None,
    }

  map_raw = read_json_mapping(config.mapping_path_for())
  if map_raw is not None:
    ls_raw = map_raw.get("last_summary")
    ls = ls_raw if isinstance(ls_raw, Mapping) else {}
    updated_at = str(map_raw.get("updated_at") or "").strip() or None
    new_ch = max(0, safe_int(ls.get("new_slots"), 0))
    changed_ch = (
      max(0, safe_int(ls.get("upgraded_slots"), 0))
      + max(0, safe_int(ls.get("replaced_missing_slots"), 0))
      + max(0, safe_int(ls.get("replaced_invalid_slots"), 0))
      + max(0, safe_int(ls.get("candidates_updated_slots"), 0))
    )
    unchanged_ch = max(0, safe_int(ls.get("unchanged_slots"), 0))
    rem_ch = len(_str_list(ls.get("removed_channel_ids")))
    has_run = bool(updated_at or ls)
    summary = empty_admin_last_run()
    summary["has_run"] = has_run
    summary["status"] = "ok" if has_run else "never"
    summary["trigger"] = "existing" if has_run else "none"
    summary["started_at"] = updated_at
    summary["finished_at"] = updated_at
    summary["new_channels"] = new_ch
    summary["changed_channels"] = changed_ch
    summary["unchanged_channels"] = unchanged_ch
    summary["removed_channels"] = rem_ch
    return summary

  return empty_admin_last_run()


def _read_lineup_feed_meta(
  config: AppConfig, lineup_id: str
) -> dict[str, _FeedMeta]:
  cleaned_lid = lineup_id.strip().upper()
  if not cleaned_lid:
    return {}
  snap_raw = read_json_mapping(config.lineup_snapshot_path(cleaned_lid))
  lu_obj = snap_raw.get("lineup") if isinstance(snap_raw, Mapping) else None
  ch_list = lu_obj.get("channels") if isinstance(lu_obj, Mapping) else None
  if not isinstance(ch_list, Sequence) or isinstance(ch_list, (str, bytes)):
    return {}
  out: dict[str, _FeedMeta] = {}
  for raw_ch in ch_list:
    if not isinstance(raw_ch, Mapping):
      continue
    cid = str(raw_ch.get("channel_id") or "").strip()
    if not cid:
      continue
    tvg = str(raw_ch.get("tvg_id") or "").strip() or None
    fid = str(raw_ch.get("iptv_feed_id") or "").strip() or None
    out[cid] = (tvg, fid, bool(raw_ch.get("is_4k", False)))
  return out


def _slot_candidate_info(
  slot_raw: object,
) -> tuple[bool, bool, list[int]]:
  if not isinstance(slot_raw, Mapping):
    return False, False, []
  sids = [sid for sid, _c in iter_slot_candidates(slot_raw)]
  has_cand = len(sids) > 0
  has_pref = slot_raw.get("preferred_stream_id") is not None
  return has_pref, has_cand, sids


def _count_stream_states(
  sids: set[int], probe_status_by_sid: Mapping[int, ProbeState]
) -> tuple[int, int, int, int]:
  healthy = 0
  failed = 0
  unprobed = 0
  for sid in sids:
    st = probe_status_by_sid.get(sid, "unprobed")
    if st == "ok":
      healthy += 1
    elif st == "failed":
      failed += 1
    else:
      unprobed += 1
  return len(sids), healthy, failed, unprobed


def _pct(active: int, total: int) -> float:
  return round((active / total) * 100.0, 1) if total > 0 else 0.0


def _build_admin_coverage_and_lineups(
  config: AppConfig,
  indexed: IndexedMappingState,
) -> tuple[AdminGlobalCoverageDict, list[AdminLineupHealthDict]]:
  rows: list[AdminLineupHealthDict] = []
  all_feed_meta: dict[str, _FeedMeta] = {}
  global_active_feeds: set[tuple[str, str, bool]] = set()
  global_matched_feeds: set[tuple[str, str, bool]] = set()

  channels_raw = indexed.channels_raw
  probe_status_by_sid = indexed.probe_status_by_sid

  for key, lu in config.lineups.items():
    label = lu.label or key
    feed_meta = _read_lineup_feed_meta(config, lu.lineup_id)
    for cid_k, meta_v in feed_meta.items():
      all_feed_meta.setdefault(cid_k, meta_v)

    rep_raw = read_json_mapping(config.report_path_for(key))
    summary = rep_raw.get("summary") if isinstance(rep_raw, Mapping) else None
    if isinstance(rep_raw, Mapping) and isinstance(summary, Mapping):
      tot_slots = max(0, safe_int(summary.get("total_lineup_channels"), 0))
      act_slots = max(0, safe_int(summary.get("active_channels_emitted"), 0))
      fail_slots = max(0, safe_int(summary.get("failed_validation"), 0))
      unm_slots = max(0, safe_int(summary.get("unmatched"), 0))
      cov_pct = round(
        max(0.0, safe_float(summary.get("coverage_percent"), 0.0)), 1
      )
      gen_at = str(rep_raw.get("generated_at") or "").strip() or None

      rep_channels = rep_raw.get("channels")
      if (
        isinstance(rep_channels, Sequence)
        and not isinstance(rep_channels, (str, bytes))
        and len(rep_channels) > 0
      ):
        lu_station_state: dict[str, tuple[bool, bool]] = {}
        lu_active_feeds: set[tuple[str, str, bool]] = set()
        lu_matched_feeds: set[tuple[str, str, bool]] = set()
        lu_sids: set[int] = set()
        for r_ch in rep_channels:
          if not isinstance(r_ch, Mapping):
            continue
          chno = safe_int(r_ch.get("chno"), 0)
          gsid = str(r_ch.get("gracenote_station_id") or "").strip() or None
          rtvg = str(r_ch.get("tvg_id") or "").strip() or None
          cid = resolve_channel_id(
            chno=chno, gracenote_station_id=gsid, tvg_id=rtvg
          )
          slot_raw = channels_raw.get(cid)
          if slot_raw is not None:
            has_pref, has_cand, slot_sids = _slot_candidate_info(slot_raw)
            lu_sids.update(slot_sids)
          else:
            r_status = str(r_ch.get("status") or "").strip().lower()
            has_pref = (
              r_status in {"active", "ok"}
              or r_ch.get("selected_stream") is not None
            )
            has_cand = (
              has_pref
              or r_status == "failed_validation"
              or bool(r_ch.get("top_candidates"))
            )
          lu_station_state[cid] = (has_pref, has_cand)

          meta = feed_meta.get(cid)
          if meta is not None:
            tvg_id, iptv_fid, is_4k = meta
          else:
            slot_tvg = (
              str(slot_raw.get("tvg_id") or "").strip() or None
              if isinstance(slot_raw, Mapping)
              else None
            )
            tvg_id = rtvg or slot_tvg
            iptv_fid = None
            is_4k = False
          fk = dedup_feed_key(
            tvg_id=tvg_id, iptv_feed_id=iptv_fid, is_4k=is_4k, fallback_id=cid
          )
          if has_cand:
            lu_matched_feeds.add(fk)
            global_matched_feeds.add(fk)
          if has_pref:
            lu_active_feeds.add(fk)
            global_active_feeds.add(fk)

        tot_st = len(lu_station_state)
        act_st = sum(1 for p, _ in lu_station_state.values() if p)
        fail_st = sum(1 for p, c in lu_station_state.values() if not p and c)
        unm_st = max(0, tot_st - act_st - fail_st)
        act_fd = len(lu_active_feeds)
        fail_fd = len(lu_matched_feeds - lu_active_feeds)
        m_str, h_str, f_str, u_str = _count_stream_states(
          lu_sids, probe_status_by_sid
        )
      else:
        tot_st = tot_slots
        act_st = act_slots
        fail_st = fail_slots
        unm_st = unm_slots
        act_fd = act_slots
        fail_fd = fail_slots
        m_str = h_str = f_str = u_str = 0

      rows.append(
        {
          "key": key,
          "label": label,
          "lineup_id": str(rep_raw.get("lineup_id") or lu.lineup_id),
          "total_channels": tot_slots,
          "active_channels": act_slots,
          "failed_validation": fail_slots,
          "unmatched": unm_slots,
          "coverage_percent": cov_pct,
          "total_stations": tot_st,
          "active_stations": act_st,
          "failed_stations": fail_st,
          "unmatched_stations": unm_st,
          "active_feeds": act_fd,
          "failed_feeds": fail_fd,
          "matched_streams": m_str,
          "healthy_streams": h_str,
          "failed_streams": f_str,
          "unprobed_streams": u_str,
          "generated_at": gen_at,
        }
      )
      continue

    bundle = ExportBundleReader(config.xtream_dir_for(key)).read()
    if bundle.initialized:
      active_cnt = len(bundle.streams)
      miss_fail = sum(
        1 for m in bundle.missing_channels if m.status == "failed_validation"
      )
      miss_unm = sum(
        1
        for m in bundle.missing_channels
        if m.status not in {"failed_validation", "excluded"}
      )
      total_cnt = active_cnt + miss_fail + miss_unm
      cov = _pct(active_cnt, total_cnt)
      bundle_lineup = (
        bundle.lineup_id
        if bundle.lineup_id and bundle.lineup_id != "UNINITIALIZED"
        else ""
      )
      active_station_ids = {
        s.channel_id for s in bundle.streams if s.channel_id
      }
      act_st = len(active_station_ids) if active_station_ids else active_cnt
      tot_st = act_st + miss_fail + miss_unm
      act_fd = sum(1 for s in bundle.streams if not s.is_duplicate)
      lu_sids_fb: set[int] = set()
      for cid in active_station_ids:
        _, _, slot_sids = _slot_candidate_info(channels_raw.get(cid))
        lu_sids_fb.update(slot_sids)
      m_str, h_str, f_str, u_str = _count_stream_states(
        lu_sids_fb, probe_status_by_sid
      )
      rows.append(
        {
          "key": key,
          "label": label,
          "lineup_id": str(bundle_lineup or lu.lineup_id or ""),
          "total_channels": total_cnt,
          "active_channels": active_cnt,
          "failed_validation": miss_fail,
          "unmatched": miss_unm,
          "coverage_percent": cov,
          "total_stations": tot_st,
          "active_stations": act_st,
          "failed_stations": miss_fail,
          "unmatched_stations": miss_unm,
          "active_feeds": act_fd,
          "failed_feeds": miss_fail,
          "matched_streams": m_str,
          "healthy_streams": h_str,
          "failed_streams": f_str,
          "unprobed_streams": u_str,
          "generated_at": None,
        }
      )
    else:
      rows.append(
        {
          "key": key,
          "label": label,
          "lineup_id": lu.lineup_id,
          "total_channels": 0,
          "active_channels": 0,
          "failed_validation": 0,
          "unmatched": 0,
          "coverage_percent": 0.0,
          "total_stations": 0,
          "active_stations": 0,
          "failed_stations": 0,
          "unmatched_stations": 0,
          "active_feeds": 0,
          "failed_feeds": 0,
          "matched_streams": 0,
          "healthy_streams": 0,
          "failed_streams": 0,
          "unprobed_streams": 0,
          "generated_at": None,
        }
      )

  tot_slots_all = sum(r["total_channels"] for r in rows)
  act_slots_all = sum(r["active_channels"] for r in rows)
  fail_slots_all = sum(r["failed_validation"] for r in rows)
  unm_slots_all = sum(r["unmatched"] for r in rows)

  if channels_raw:
    act_st_all = 0
    fail_st_all = 0
    tot_st_all = 0
    for cid, slot_raw in channels_raw.items():
      if not isinstance(slot_raw, Mapping):
        continue
      tot_st_all += 1
      has_pref, has_cand, _ = _slot_candidate_info(slot_raw)
      if has_pref:
        act_st_all += 1
      elif has_cand:
        fail_st_all += 1
      meta = all_feed_meta.get(cid)
      if meta is not None:
        tvg_id, iptv_fid, is_4k = meta
      else:
        tvg_id = str(slot_raw.get("tvg_id") or "").strip() or None
        iptv_fid = None
        is_4k = False
      fk = dedup_feed_key(
        tvg_id=tvg_id, iptv_feed_id=iptv_fid, is_4k=is_4k, fallback_id=cid
      )
      if has_cand:
        global_matched_feeds.add(fk)
      if has_pref:
        global_active_feeds.add(fk)
    unm_st_all = max(0, tot_st_all - act_st_all - fail_st_all)
    act_fd_all = len(global_active_feeds)
    fail_fd_all = len(global_matched_feeds - global_active_feeds)
  else:
    tot_st_all = sum(r["total_stations"] for r in rows)
    act_st_all = sum(r["active_stations"] for r in rows)
    fail_st_all = sum(r["failed_stations"] for r in rows)
    unm_st_all = sum(r["unmatched_stations"] for r in rows)
    act_fd_all = (
      len(global_active_feeds)
      if global_active_feeds
      else sum(r["active_feeds"] for r in rows)
    )
    fail_fd_all = (
      len(global_matched_feeds - global_active_feeds)
      if global_matched_feeds
      else sum(r["failed_feeds"] for r in rows)
    )

  cov_dict = empty_admin_global_coverage()
  cov_dict.update(
    {
      "total_slots": tot_slots_all,
      "active_slots": act_slots_all,
      "failed_slots": fail_slots_all,
      "unmatched_slots": unm_slots_all,
      "slot_coverage_percent": _pct(act_slots_all, tot_slots_all),
      "total_stations": tot_st_all,
      "active_stations": act_st_all,
      "failed_stations": fail_st_all,
      "unmatched_stations": unm_st_all,
      "station_coverage_percent": _pct(act_st_all, tot_st_all),
      "active_feeds": act_fd_all,
      "failed_feeds": fail_fd_all,
      "raw_catalog_streams": indexed.raw_catalog_streams,
      "matched_streams": indexed.probing["total_candidate_streams"],
      "healthy_streams": indexed.probing["validated_ok"],
      "failed_streams": indexed.probing["validated_failed"],
      "unprobed_streams": indexed.probing["unprobed"],
    }
  )
  return cov_dict, rows


def inspect_admin_pipeline_status(
  config: AppConfig,
  *,
  scheduler: SyncStatusSource | None = None,
  now: float | None = None,
) -> AdminPipelineSnapshot:
  """Gather non-destructive lock, schedule, last-run, coverage & probe info."""
  ref_now = time.time() if now is None else float(now)
  lock_st = inspect_pipeline_lock(config.pipeline_lock_path())
  lock_dict: AdminPipelineLockDict = {
    "locked": lock_st.locked,
    "pid": lock_st.pid,
    "started_at": lock_st.started_at,
    "phases": list(lock_st.phases),
  }
  sync_active = bool(
    lock_st.locked or (scheduler is not None and scheduler.is_sync_in_progress)
  )
  sched_win = config.schedule_window(now=ref_now)
  indexed = load_mapping_and_probes(
    config, now=ref_now, schedule_window=sched_win
  )
  due_reasons = find_due_pipeline_reasons(
    config,
    now=ref_now,
    schedule_window=sched_win,
    probing_health=indexed.probing_summary,
  )
  coverage, lineups = _build_admin_coverage_and_lineups(config, indexed)
  schedule_dict: AdminScheduleDict = {
    "enabled": bool(config.schedule.enabled),
    "time": config.schedule.time,
    "timezone": config.schedule.timezone or None,
    "next_run_at": (
      float(sched_win.next_run_ts) if sched_win is not None else None
    ),
    "due_reasons": list(due_reasons),
    "sync_in_progress": sync_active,
  }
  return AdminPipelineSnapshot(
    pipeline_lock=lock_dict,
    schedule=schedule_dict,
    last_run=read_admin_last_run(config),
    coverage=coverage,
    lineups=tuple(lineups),
    probing=indexed.probing,
  )

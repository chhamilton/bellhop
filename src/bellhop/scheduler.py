"""Background daily pipeline scheduler and startup freshness checks."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from bellhop.common.api_contracts import (
  AdminChannelRescanResponseDict,
  AdminGlobalCoverageDict,
  AdminLastRunDict,
  AdminLineupHealthDict,
  AdminPipelineLockDict,
  AdminProbingHealthDict,
  AdminScheduleDict,
)
from bellhop.common.dial import (
  dedup_feed_key,
  resolve_channel_id,
  validate_safe_channel_id,
)
from bellhop.common.export_bundle import ExportBundleReader
from bellhop.common.file_utils import (
  ensure_private_dir,
  read_json_mapping,
  write_private_json,
)
from bellhop.common.http_utils import redact_url_secrets
from bellhop.common.ipc import (
  BELLHOP_RUN_TRIGGER_ENV,
  build_last_run_record,
  empty_admin_global_coverage,
  empty_admin_last_run,
  inspect_pipeline_lock,
)
from bellhop.common.schedule import (
  ScheduleWindow,
  compute_schedule_window,
  compute_stream_fingerprint,
  is_cache_fresh,
  parse_iso_timestamp,
  select_due_revalidation_ids,
)
from bellhop.common.text_utils import opt_int, safe_float, safe_int
from bellhop.config import AppConfig, ConfigManager

__all__ = [
  "EXIT_PIPELINE_LOCK_BUSY",
  "AdminPipelineSnapshot",
  "PipelineScheduler",
  "ProbingHealthSummary",
  "ScheduleCycleResult",
  "SubprocessRunner",
  "build_pipeline_subprocess_cmd",
  "check_startup_data_freshness",
  "find_due_pipeline_reasons",
  "inspect_admin_pipeline_status",
  "inspect_probing_health",
]

logger = logging.getLogger("bellhop.scheduler")

EXIT_PIPELINE_LOCK_BUSY = 3

SubprocessRunner = Callable[[Sequence[str], Path], Awaitable[tuple[int, str]]]


def _extract_saved_timestamp(raw: Mapping[str, object] | None) -> float | None:
  if raw is None:
    return None
  ts_raw = raw.get("saved_timestamp")
  if isinstance(ts_raw, (int, float)) and not isinstance(ts_raw, bool):
    val = float(ts_raw)
    return val if val > 0.0 else None
  return None


def _check_timestamp_ttl(
  label: str,
  path: Path,
  saved_ts: float | None,
  *,
  now: float,
  ttl: float,
  unit_sec: float,
  unit_suffix: str,
) -> str | None:
  if saved_ts is None:
    return f"{label} is missing ({path}); run `bellhop run` to refresh."
  age = max(0.0, (now - saved_ts) / unit_sec)
  if age > ttl:
    return (
      f"{label} is expired ({age:.1f}{unit_suffix} > {ttl:g}{unit_suffix} "
      "TTL); run `bellhop run` to refresh."
    )
  return None


def _inspect_bundle_init_state(
  config: AppConfig,
) -> tuple[list[str], list[str]]:
  initialized_keys: list[str] = []
  uninitialized_keys: list[str] = []
  for spec in config.lineup_bundle_specs():
    if ExportBundleReader(spec.xtream_dir).read().initialized:
      initialized_keys.append(spec.key)
    else:
      uninitialized_keys.append(spec.key)
  return initialized_keys, uninitialized_keys


def _iter_cached_lineup_snapshots(
  config: AppConfig,
) -> Iterator[tuple[str, str, float, Path, float | None]]:
  for key, lu in config.lineups.items():
    lid = lu.lineup_id.strip().upper()
    if not lid or lu.refresh_days <= 0:
      continue
    snap_path = config.lineup_snapshot_path(lid)
    saved_ts = _extract_saved_timestamp(read_json_mapping(snap_path))
    yield key, lid, lu.refresh_days, snap_path, saved_ts


def _live_catalog_cache_state(
  config: AppConfig,
) -> tuple[Path, float | None, float] | None:
  if (
    config.xtream.server_url.strip()
    and config.xtream.seed_json is None
    and config.xtream.cache_ttl_hours > 0
  ):
    cat_path = config.catalog_snapshot_path()
    saved_ts = _extract_saved_timestamp(read_json_mapping(cat_path))
    return cat_path, saved_ts, config.xtream.cache_ttl_hours
  return None


def _logo_fetch_timestamps(
  config: AppConfig, *, ok_only: bool = False
) -> list[float]:
  index_raw = read_json_mapping(config.logos_dir() / "index.json")
  entries = index_raw.get("entries") if index_raw is not None else None
  if not isinstance(entries, Mapping) or not entries:
    return []
  timestamps: list[float] = []
  for item in entries.values():
    if not isinstance(item, Mapping):
      continue
    if ok_only and item.get("status") != "ok":
      continue
    raw_ft = item.get("fetched_at")
    if isinstance(raw_ft, (int, float)) and not isinstance(raw_ft, bool):
      ft = float(raw_ft)
      if ft > 0.0:
        timestamps.append(ft)
  return timestamps


def check_startup_data_freshness(
  config: AppConfig, *, now: float | None = None
) -> list[str]:
  """Inspect exported bundles and state snapshots without triggering a run."""
  ref_now = time.time() if now is None else now
  warnings: list[str] = []

  initialized_keys, uninitialized_keys = _inspect_bundle_init_state(config)
  if not initialized_keys:
    base_dir = config.resolve_path(config.output.xtream_dir)
    warnings.append(
      f"No exported lineup data found under {base_dir}; run `bellhop run` "
      "to populate channels, logos, and exports."
    )
    return warnings

  for key in uninitialized_keys:
    warnings.append(
      f"Lineup '{key}' has no exported bundle on disk; run `bellhop run` "
      "to generate it."
    )

  for (
    key,
    lid,
    refresh_days,
    snap_path,
    saved_ts,
  ) in _iter_cached_lineup_snapshots(config):
    msg = _check_timestamp_ttl(
      f"Lineup snapshot for '{key}' ({lid})",
      snap_path,
      saved_ts,
      now=ref_now,
      ttl=refresh_days,
      unit_sec=86400.0,
      unit_suffix="d",
    )
    if msg is not None:
      warnings.append(msg)

  cat_state = _live_catalog_cache_state(config)
  if cat_state is not None:
    cat_path, cat_saved_ts, cat_ttl_hours = cat_state
    msg = _check_timestamp_ttl(
      "IPTV catalog snapshot",
      cat_path,
      cat_saved_ts,
      now=ref_now,
      ttl=cat_ttl_hours,
      unit_sec=3600.0,
      unit_suffix="h",
    )
    if msg is not None:
      warnings.append(msg)

  if config.logos.enabled and config.logos.refresh_days > 0:
    logo_timestamps = _logo_fetch_timestamps(config, ok_only=False)
    if logo_timestamps:
      age_days = max(0.0, (ref_now - max(logo_timestamps)) / 86400.0)
      if age_days > config.logos.refresh_days:
        warnings.append(
          f"Station logo cache is expired "
          f"({age_days:.1f}d > {config.logos.refresh_days:g}d TTL); "
          "run `bellhop run` to refresh."
        )

  return warnings


@dataclass(frozen=True, slots=True)
class ProbingHealthSummary:
  """Overall stream probe freshness & revalidation backlog counts."""

  validation_enabled: bool
  total_candidate_streams: int
  validated_ok: int
  validated_failed: int
  unprobed: int
  due_now: int

  def to_dict(self) -> AdminProbingHealthDict:
    return {
      "validation_enabled": self.validation_enabled,
      "total_candidate_streams": self.total_candidate_streams,
      "validated_ok": self.validated_ok,
      "validated_failed": self.validated_failed,
      "unprobed": self.unprobed,
      "due_now": self.due_now,
    }


@dataclass(frozen=True, slots=True)
class AdminPipelineSnapshot:
  """Consolidated scheduler, lock, last-run, coverage, & probing status."""

  pipeline_lock: AdminPipelineLockDict
  schedule: AdminScheduleDict
  last_run: AdminLastRunDict
  coverage: AdminGlobalCoverageDict
  lineups: tuple[AdminLineupHealthDict, ...]
  probing: AdminProbingHealthDict


_ProbeState = Literal["ok", "failed", "unprobed"]
_FeedMeta = tuple[str | None, str | None, bool]


@dataclass(frozen=True, slots=True)
class _IndexedMappingState:
  probing: AdminProbingHealthDict
  probing_summary: ProbingHealthSummary
  probe_status_by_sid: dict[int, _ProbeState]
  channels_raw: Mapping[str, object]
  raw_catalog_streams: int


def _empty_probing_summary(enabled: bool) -> ProbingHealthSummary:
  return ProbingHealthSummary(
    validation_enabled=enabled,
    total_candidate_streams=0,
    validated_ok=0,
    validated_failed=0,
    unprobed=0,
    due_now=0,
  )


def _iter_slot_candidates(
  slot_raw: object,
) -> Iterator[tuple[int, Mapping[str, object]]]:
  """Yield valid `(stream_id, candidate_dict)` pairs for a mapping slot."""
  if not isinstance(slot_raw, Mapping):
    return
  cands_raw = slot_raw.get("candidates")
  if not isinstance(cands_raw, Sequence) or isinstance(cands_raw, (str, bytes)):
    return
  for c_raw in cands_raw:
    if not isinstance(c_raw, Mapping):
      continue
    sid = opt_int(c_raw.get("stream_id"))
    if sid is not None and sid > 0:
      yield sid, c_raw


def _load_mapping_and_probes(
  config: AppConfig,
  *,
  now: float | None = None,
  schedule_window: ScheduleWindow | None = None,
) -> _IndexedMappingState:
  enabled = bool(config.validation.enabled)
  mapping_raw = read_json_mapping(config.mapping_path_for())
  channels_raw = (
    mapping_raw.get("channels") if isinstance(mapping_raw, Mapping) else None
  )
  last_summary_raw = (
    mapping_raw.get("last_summary")
    if isinstance(mapping_raw, Mapping)
    else None
  )
  raw_catalog_streams = (
    max(0, safe_int(last_summary_raw.get("raw_catalog_streams"), 0))
    if isinstance(last_summary_raw, Mapping)
    else 0
  )
  if not isinstance(channels_raw, Mapping) or not channels_raw:
    empty_sum = _empty_probing_summary(enabled)
    return _IndexedMappingState(
      probing=empty_sum.to_dict(),
      probing_summary=empty_sum,
      probe_status_by_sid={},
      channels_raw={},
      raw_catalog_streams=raw_catalog_streams,
    )

  cand_fps: dict[int, str] = {}
  fallback_probes: dict[int, Mapping[str, object]] = {}
  for slot_raw in channels_raw.values():
    for sid, c_raw in _iter_slot_candidates(slot_raw):
      if sid not in cand_fps:
        cand_fps[sid] = compute_stream_fingerprint(
          str(c_raw.get("category_name") or ""),
          str(c_raw.get("name") or ""),
          str(c_raw.get("url_fingerprint") or ""),
        )
      if sid not in fallback_probes:
        cand_probe = c_raw.get("probe")
        if isinstance(cand_probe, Mapping):
          fallback_probes[sid] = cand_probe

  if not cand_fps:
    empty_sum = _empty_probing_summary(enabled)
    return _IndexedMappingState(
      probing=empty_sum.to_dict(),
      probing_summary=empty_sum,
      probe_status_by_sid={},
      channels_raw=channels_raw,
      raw_catalog_streams=raw_catalog_streams,
    )

  ref_now = time.time() if now is None else float(now)
  probes_raw = read_json_mapping(config.stream_probes_path())
  probes_map = (
    probes_raw.get("probes") if isinstance(probes_raw, Mapping) else None
  )
  unchanged_ts: dict[int, float] = {}
  failed_ts: dict[int, float] = {}
  probe_status_by_sid: dict[int, _ProbeState] = {}
  unprobed = 0

  for sid, expected_fp in cand_fps.items():
    pr_raw = (
      probes_map.get(str(sid)) if isinstance(probes_map, Mapping) else None
    )
    pr = pr_raw if isinstance(pr_raw, Mapping) else fallback_probes.get(sid)
    if not isinstance(pr, Mapping):
      probe_status_by_sid[sid] = "unprobed"
      unprobed += 1
      continue
    if str(pr.get("stream_fingerprint") or "") != expected_fp:
      probe_status_by_sid[sid] = "unprobed"
      unprobed += 1
      continue
    checked_ts = parse_iso_timestamp(pr.get("checked_at"))
    if checked_ts is None:
      probe_status_by_sid[sid] = "unprobed"
      unprobed += 1
      continue
    if bool(pr.get("ok", False)):
      probe_status_by_sid[sid] = "ok"
      unchanged_ts[sid] = checked_ts
    else:
      probe_status_by_sid[sid] = "failed"
      failed_ts[sid] = checked_ts

  u_overdue, u_paced = select_due_revalidation_ids(
    unchanged_ts,
    min_age_hours=config.validation.unchanged.min_age_hours,
    max_age_hours=config.validation.unchanged.max_age_hours,
    now=ref_now,
    schedule_window=schedule_window,
  )
  f_overdue, f_paced = select_due_revalidation_ids(
    failed_ts,
    min_age_hours=config.validation.failed.min_age_hours,
    max_age_hours=config.validation.failed.max_age_hours,
    now=ref_now,
    schedule_window=schedule_window,
  )
  due_total = (
    unprobed + len(u_overdue) + len(u_paced) + len(f_overdue) + len(f_paced)
  )
  probing_sum = ProbingHealthSummary(
    validation_enabled=enabled,
    total_candidate_streams=len(cand_fps),
    validated_ok=len(unchanged_ts),
    validated_failed=len(failed_ts),
    unprobed=unprobed,
    due_now=due_total if enabled else 0,
  )
  return _IndexedMappingState(
    probing=probing_sum.to_dict(),
    probing_summary=probing_sum,
    probe_status_by_sid=probe_status_by_sid,
    channels_raw=channels_raw,
    raw_catalog_streams=raw_catalog_streams,
  )


def inspect_probing_health(
  config: AppConfig,
  *,
  now: float | None = None,
  schedule_window: ScheduleWindow | None = None,
) -> ProbingHealthSummary:
  """Inspect probe freshness & due backlog across `channel_mapping.json`."""
  return _load_mapping_and_probes(
    config, now=now, schedule_window=schedule_window
  ).probing_summary


def _validation_is_due(
  config: AppConfig,
  *,
  now: float,
  schedule_window: ScheduleWindow | None,
  probing_health: ProbingHealthSummary | None = None,
) -> bool:
  if not config.validation.enabled:
    return False
  summary = (
    probing_health
    if probing_health is not None
    else inspect_probing_health(
      config, now=now, schedule_window=schedule_window
    )
  )
  return summary.due_now > 0


def find_due_pipeline_reasons(
  config: AppConfig,
  *,
  now: float | None = None,
  schedule_window: ScheduleWindow | None = None,
  probing_health: ProbingHealthSummary | None = None,
) -> list[str]:
  """Return due pipeline update reasons using next-run-aware cache horizon."""
  ref_now = time.time() if now is None else float(now)
  eff_window = (
    config.schedule_window(now=ref_now)
    if schedule_window is None
    else schedule_window
  )

  reasons: list[str] = []
  initialized_keys, uninitialized_keys = _inspect_bundle_init_state(config)
  if not initialized_keys:
    return ["exports_missing"]
  for key in uninitialized_keys:
    reasons.append(f"lineup_bundle_missing:{key}")

  for key, _lid, refresh_days, _path, saved_ts in _iter_cached_lineup_snapshots(
    config
  ):
    if saved_ts is None or not is_cache_fresh(
      saved_ts,
      refresh_days * 86400.0,
      now=ref_now,
      schedule_window=eff_window,
    ):
      reasons.append(f"lineup:{key}")

  cat_state = _live_catalog_cache_state(config)
  if cat_state is not None:
    _cat_path, cat_saved_ts, cat_ttl_hours = cat_state
    if cat_saved_ts is None or not is_cache_fresh(
      cat_saved_ts,
      cat_ttl_hours * 3600.0,
      now=ref_now,
      schedule_window=eff_window,
    ):
      reasons.append("catalog")

  if config.logos.enabled and config.logos.refresh_days > 0:
    ok_timestamps = _logo_fetch_timestamps(config, ok_only=True)
    if ok_timestamps and not is_cache_fresh(
      min(ok_timestamps),
      config.logos.refresh_days * 86400.0,
      now=ref_now,
      schedule_window=eff_window,
    ):
      reasons.append("logos")

  if _validation_is_due(
    config,
    now=ref_now,
    schedule_window=eff_window,
    probing_health=probing_health,
  ):
    reasons.append("validation")

  return reasons


@dataclass(frozen=True, slots=True)
class ScheduleCycleResult:
  """Outcome of one scheduled daily check / pipeline subprocess trigger."""

  triggered: bool
  reasons: tuple[str, ...]
  exit_code: int | None
  next_run_local: datetime | None


def _rescan_error_payload(
  channel_id: str,
  status: str,
  message: str,
) -> AdminChannelRescanResponseDict:
  return {
    "ok": False,
    "channel_id": channel_id,
    "started": False,
    "status": status,
    "probed_streams": 0,
    "probed_ok": 0,
    "probed_failed": 0,
    "previous_stream_id": None,
    "selected_stream_id": None,
    "changed": False,
    "message": message,
  }


def _create_private_temp_json(base_dir: Path, prefix: str) -> Path:
  ensure_private_dir(base_dir)
  fd, raw_path = tempfile.mkstemp(
    prefix=prefix, suffix=".json", dir=str(base_dir)
  )
  os.close(fd)
  return Path(raw_path)


def build_pipeline_subprocess_cmd(
  config: AppConfig,
  *,
  force_refresh: Sequence[str] = (),
  extra_args: Sequence[str] = (),
) -> list[str]:
  """Build argv for invoking `bellhop run --quiet` as an isolated child."""
  cmd = [
    sys.executable,
    "-m",
    "bellhop",
    "run",
    "--quiet",
    "--log-level",
    config.logging.level,
  ]
  if config.config_file is not None:
    cmd.extend(["-c", str(config.config_file)])
  clean_targets = [str(t).strip() for t in force_refresh if str(t).strip()]
  if clean_targets:
    cmd.extend(["--force-refresh", ",".join(clean_targets)])
  if extra_args:
    cmd.extend(str(a) for a in extra_args)
  return cmd


def _str_list(raw: object) -> list[str]:
  if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
    return [str(x).strip() for x in raw if str(x).strip()]
  return []


def _count_failed_mapping_channels(config: AppConfig) -> tuple[int, int]:
  """Return `(failed_stations, unique_candidate_streams)` from mapping state."""
  mapping_raw = read_json_mapping(config.mapping_path_for())
  channels_raw = (
    mapping_raw.get("channels") if isinstance(mapping_raw, Mapping) else None
  )
  if not isinstance(channels_raw, Mapping):
    return 0, 0
  failed_stations = 0
  unique_sids: set[int] = set()
  for raw_slot in channels_raw.values():
    if (
      not isinstance(raw_slot, Mapping)
      or raw_slot.get("preferred_stream_id") is not None
    ):
      continue
    slot_sids = [sid for sid, _c in _iter_slot_candidates(raw_slot)]
    if slot_sids:
      failed_stations += 1
      unique_sids.update(slot_sids)
  return failed_stations, len(unique_sids)


def _read_admin_last_run(config: AppConfig) -> AdminLastRunDict:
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


_CHILD_LOG_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\S+\s+")
_CHILD_LOG_LEVEL_RE = re.compile(r"^(CRITICAL|ERROR|WARNING|INFO|DEBUG)\b")
_CHILD_STDERR_MAX_LINES = 60


def _forward_child_stderr_logs(
  stderr_text: str,
  *,
  trigger: str,
  secret: str = "",
  secrets: Sequence[str] = (),
) -> None:
  """Relay redacted trailing child stderr log lines into `bellhop.scheduler`."""
  lines = [ln.strip() for ln in stderr_text.splitlines() if ln.strip()]
  if not lines:
    return
  for raw in lines[-_CHILD_STDERR_MAX_LINES:]:
    safe = redact_url_secrets(raw, secret=secret, secrets=secrets)
    body = _CHILD_LOG_TS_RE.sub("", safe)
    level_match = _CHILD_LOG_LEVEL_RE.match(body)
    level = level_match.group(1) if level_match is not None else ""
    if level in {"ERROR", "CRITICAL"}:
      logger.error("[pipeline/%s] %s", trigger, body)
    elif level == "WARNING":
      logger.warning("[pipeline/%s] %s", trigger, body)
    else:
      logger.info("[pipeline/%s] %s", trigger, body)


def _log_sync_completion_summary(
  cfg: AppConfig, *, label: str, reasons: Sequence[str] = ()
) -> None:
  """Log structured post-sync summary (including deferred validation alerts)."""
  last = _read_admin_last_run(cfg)
  if not last["has_run"]:
    logger.info("%s completed.", label)
    return
  phases = ",".join(last["executed_phases"]) or "none"
  channels = (
    f"+{last['new_channels']}/~{last['changed_channels']}/"
    f"={last['unchanged_channels']}/-{last['removed_channels']}"
  )
  probed = (
    f"{last['probed_streams']}/{last['validation_due']} "
    f"(ok={last['probed_ok']}, failed={last['probed_failed']})"
  )
  dur = (
    f"{last['duration_sec']:.1f}s, " if last["duration_sec"] is not None else ""
  )
  reasons_part = f", reasons={','.join(reasons)}" if reasons else ""
  detail = (
    f"{dur}phases={phases}, channels={channels}, probed={probed}{reasons_part}"
  )
  deferred = last["validation_skipped_reason"]
  if deferred:
    logger.warning(
      "%s completed with deferred validation (%s): %s",
      label,
      detail,
      deferred,
    )
  else:
    logger.info("%s completed (%s).", label, detail)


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
  sids = [sid for sid, _c in _iter_slot_candidates(slot_raw)]
  has_cand = len(sids) > 0
  has_pref = slot_raw.get("preferred_stream_id") is not None
  return has_pref, has_cand, sids


def _count_stream_states(
  sids: set[int], probe_status_by_sid: Mapping[int, _ProbeState]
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
  indexed: _IndexedMappingState,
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
  scheduler: PipelineScheduler | None = None,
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
  indexed = _load_mapping_and_probes(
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
    last_run=_read_admin_last_run(config),
    coverage=coverage,
    lineups=tuple(lineups),
    probing=indexed.probing,
  )


class PipelineScheduler:
  """Daily wall-clock scheduler running `bellhop run` inside `bellhop serve`."""

  def __init__(
    self,
    config_manager: ConfigManager,
    *,
    clock: Callable[[], float] = time.time,
    command_runner: SubprocessRunner | None = None,
    poll_cap_sec: float = 300.0,
  ) -> None:
    self._config_manager = config_manager
    self._clock = clock
    self._command_runner = command_runner
    self._poll_cap_sec = max(0.05, float(poll_cap_sec))
    self._stop_event = asyncio.Event()
    self._task: asyncio.Task[None] | None = None
    self._manual_task: asyncio.Task[ScheduleCycleResult] | None = None
    self._active_proc: asyncio.subprocess.Process | None = None
    self._cycle_running: bool = False
    self._manual_starting: bool = False
    self._targeted_running: bool = False
    self._targeted_tasks: set[asyncio.Task[Any]] = set()

  @property
  def is_running(self) -> bool:
    """Return `True` when the background scheduler loop task is active."""
    return self._task is not None and not self._task.done()

  @property
  def is_sync_in_progress(self) -> bool:
    """Return `True` while a scheduled, manual, or targeted run is active."""
    return bool(
      self._manual_starting
      or self._cycle_running
      or self._targeted_running
      or (
        self._active_proc is not None and self._active_proc.returncode is None
      )
      or (self._manual_task is not None and not self._manual_task.done())
    )

  async def _run_default_subprocess(
    self,
    cmd: Sequence[str],
    cwd: Path,
    *,
    trigger: str = "scheduled",
    redact_secrets: Sequence[str] = (),
  ) -> tuple[int, str]:
    env = os.environ.copy()
    env[BELLHOP_RUN_TRIGGER_ENV] = trigger
    proc = await asyncio.create_subprocess_exec(
      *cmd,
      cwd=str(cwd),
      env=env,
      stdout=asyncio.subprocess.PIPE,
      stderr=asyncio.subprocess.PIPE,
    )
    if self._stop_event.is_set():
      await self._terminate_proc(proc)
      return 1, "Scheduler is shutting down."
    self._active_proc = proc
    try:
      _stdout_bytes, stderr_bytes = await proc.communicate()
      rc = 0 if proc.returncode is None else int(proc.returncode)
      raw_err = (stderr_bytes or b"").decode("utf-8", errors="replace").strip()
      if raw_err:
        _forward_child_stderr_logs(
          raw_err,
          trigger=trigger,
          secrets=redact_secrets,
        )
      err_tail = redact_url_secrets(raw_err, secrets=redact_secrets)
      if len(err_tail) > 400:
        err_tail = err_tail[-400:]
      return rc, err_tail
    except asyncio.CancelledError:
      await self._terminate_proc(proc)
      raise
    finally:
      if self._active_proc is proc:
        self._active_proc = None

  @staticmethod
  def _record_subprocess_error_if_missing(
    cfg: AppConfig,
    *,
    trigger: str,
    started_ts: float,
    finished_ts: float,
    duration_sec: float,
    rc: int,
    err_tail: str,
  ) -> None:
    """Write a fallback `last_run.json` error if the child did not update it.

    `bellhop run` persists `state/last_run.json` once `PipelineRunner.run`
    enters execution; this parent fallback fills the gap when a subprocess
    crashes earlier (e.g., CLI/config import error or fatal signal).
    """
    if rc in {0, EXIT_PIPELINE_LOCK_BUSY}:
      return
    last_path = cfg.last_run_path()
    prev = read_json_mapping(last_path)
    prev_fin = (
      parse_iso_timestamp(prev.get("finished_at"))
      if isinstance(prev, Mapping)
      else None
    )
    if prev_fin is not None and prev_fin >= started_ts:
      return
    secrets = cfg.pipeline_secrets()
    safe_err = (
      redact_url_secrets(err_tail, secrets=secrets)[-300:]
      if err_tail
      else f"bellhop run exited with code {rc}"
    )
    started_iso = datetime.fromtimestamp(
      started_ts, tz=timezone.utc
    ).isoformat()
    finished_iso = datetime.fromtimestamp(
      finished_ts, tz=timezone.utc
    ).isoformat()
    with contextlib.suppress(OSError):
      write_private_json(
        last_path,
        build_last_run_record(
          status="error",
          trigger=trigger,
          started_at=started_iso,
          finished_at=finished_iso,
          duration_sec=duration_sec,
          error=safe_err,
        ),
      )

  async def _invoke_runner(
    self,
    cmd: Sequence[str],
    cwd: Path,
    *,
    trigger: str,
    redact_secrets: Sequence[str] = (),
  ) -> tuple[int, str]:
    if self._command_runner is not None:
      return await self._command_runner(cmd, cwd)
    return await self._run_default_subprocess(
      cmd,
      cwd,
      trigger=trigger,
      redact_secrets=redact_secrets,
    )

  async def _execute_pipeline_subprocess(
    self,
    cfg: AppConfig,
    cmd: Sequence[str],
    *,
    trigger: str,
    label: str,
    reasons: Sequence[str],
    summary_reasons: Sequence[str] = (),
    next_run_local: datetime | None,
  ) -> ScheduleCycleResult:
    secrets = cfg.pipeline_secrets()
    started_ts = self._clock()
    t0 = time.perf_counter()
    try:
      rc, err_tail = await self._invoke_runner(
        cmd,
        cfg.project_root,
        trigger=trigger,
        redact_secrets=secrets,
      )
    except asyncio.CancelledError:
      raise
    except Exception as exc:
      safe_exc = redact_url_secrets(str(exc), secrets=secrets)
      logger.warning("%s execution error: %s", label, safe_exc)
      await asyncio.to_thread(
        self._record_subprocess_error_if_missing,
        cfg,
        trigger=trigger,
        started_ts=started_ts,
        finished_ts=self._clock(),
        duration_sec=time.perf_counter() - t0,
        rc=1,
        err_tail=safe_exc,
      )
      return ScheduleCycleResult(
        triggered=True,
        reasons=tuple(reasons),
        exit_code=1,
        next_run_local=next_run_local,
      )

    if rc == 0:
      await asyncio.to_thread(
        _log_sync_completion_summary,
        cfg,
        label=label,
        reasons=summary_reasons,
      )
    elif rc == EXIT_PIPELINE_LOCK_BUSY:
      logger.info(
        "%s skipped because another `bellhop run` holds pipeline.lock.",
        label,
      )
    else:
      safe_tail = (
        redact_url_secrets(err_tail, secrets=secrets) if err_tail else ""
      )
      logger.warning(
        "%s exited with code %d%s.",
        label,
        rc,
        f": {safe_tail}" if safe_tail else "",
      )
      await asyncio.to_thread(
        self._record_subprocess_error_if_missing,
        cfg,
        trigger=trigger,
        started_ts=started_ts,
        finished_ts=self._clock(),
        duration_sec=time.perf_counter() - t0,
        rc=rc,
        err_tail=safe_tail,
      )

    return ScheduleCycleResult(
      triggered=True,
      reasons=tuple(reasons),
      exit_code=rc,
      next_run_local=next_run_local,
    )

  @staticmethod
  async def _terminate_proc(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
      return
    with contextlib.suppress(ProcessLookupError):
      proc.terminate()
    try:
      await asyncio.wait_for(proc.wait(), timeout=5.0)
    except (TimeoutError, ProcessLookupError):
      with contextlib.suppress(ProcessLookupError):
        proc.kill()
      with contextlib.suppress(OSError, ProcessLookupError):
        await proc.wait()

  async def _sleep_until_or_stop(self, delay_sec: float) -> bool:
    try:
      await asyncio.wait_for(
        self._stop_event.wait(), timeout=max(0.05, delay_sec)
      )
      return True
    except TimeoutError:
      return False

  async def run_cycle_if_due(
    self, *, now: float | None = None, slot_ts: float | None = None
  ) -> ScheduleCycleResult:
    """Evaluate next-run cache horizon and trigger `bellhop run` if due."""
    cfg = await asyncio.to_thread(self._config_manager.get)
    if not cfg.schedule.enabled:
      return ScheduleCycleResult(
        triggered=False,
        reasons=(),
        exit_code=None,
        next_run_local=None,
      )

    ref_now = self._clock() if now is None else float(now)
    anchor_now = (
      max(ref_now, slot_ts + 0.001) if slot_ts is not None else ref_now
    )
    window = cfg.schedule_window(now=anchor_now)
    assert window is not None

    reasons = await asyncio.to_thread(
      find_due_pipeline_reasons, cfg, now=ref_now, schedule_window=window
    )
    if not reasons:
      logger.info(
        "Scheduled check at %s (%s): all caches valid through next run (%s); skipping.",
        cfg.schedule.time,
        cfg.schedule.timezone or "local",
        window.next_run_local.strftime("%Y-%m-%d %H:%M %Z"),
      )
      return ScheduleCycleResult(
        triggered=False,
        reasons=(),
        exit_code=None,
        next_run_local=window.next_run_local,
      )

    if self.is_sync_in_progress:
      logger.info(
        "Scheduled pipeline check skipped because another sync is active."
      )
      return ScheduleCycleResult(
        triggered=False,
        reasons=tuple(reasons),
        exit_code=EXIT_PIPELINE_LOCK_BUSY,
        next_run_local=window.next_run_local,
      )

    cmd = build_pipeline_subprocess_cmd(cfg)
    logger.info(
      "Triggering scheduled pipeline run (reasons=%s).", ", ".join(reasons)
    )
    self._cycle_running = True
    try:
      return await self._execute_pipeline_subprocess(
        cfg,
        cmd,
        trigger="scheduled",
        label="Scheduled pipeline run",
        reasons=reasons,
        summary_reasons=reasons,
        next_run_local=window.next_run_local,
      )
    finally:
      self._cycle_running = False

  async def _preflight_subprocess_run(
    self, *, label: str
  ) -> tuple[AppConfig | None, Literal["ok", "busy", "error"], str]:
    try:
      cfg = await asyncio.to_thread(self._config_manager.get)
    except (OSError, ValueError) as exc:
      logger.warning("%s rejected due to invalid config: %s", label, exc)
      return None, "error", f"Unable to load configuration: {exc}"
    if self._stop_event.is_set():
      return None, "busy", "Scheduler is shutting down."
    lock_st = await asyncio.to_thread(
      inspect_pipeline_lock, cfg.pipeline_lock_path()
    )
    if self._stop_event.is_set():
      return None, "busy", "Scheduler is shutting down."
    if lock_st.locked:
      return None, "busy", "Pipeline lock is currently held by another process."
    return cfg, "ok", ""

  async def _start_background_run(
    self,
    *,
    trigger: str,
    label: str,
    reasons: Sequence[str],
    task_name: str,
    log_message: str,
    force_refresh: Sequence[str] = (),
    extra_args: Sequence[str] = (),
    precheck: Callable[[AppConfig], tuple[bool, str]] | None = None,
    before_start: Callable[[], Awaitable[None]] | None = None,
  ) -> tuple[bool, str]:
    if self._stop_event.is_set():
      return False, "Scheduler is shutting down."
    if self.is_sync_in_progress:
      return False, "A pipeline sync is already in progress."

    self._manual_starting = True
    try:
      cfg, _kind, err_msg = await self._preflight_subprocess_run(label=label)
      if cfg is None:
        return False, err_msg

      started_msg = "Pipeline sync started."
      if precheck is not None:
        ok, msg = await asyncio.to_thread(precheck, cfg)
        if not ok:
          return False, msg
        started_msg = msg

      if before_start is not None:
        await before_start()
        if self._stop_event.is_set():
          return False, "Scheduler is shutting down."

      cmd = build_pipeline_subprocess_cmd(
        cfg, force_refresh=force_refresh, extra_args=extra_args
      )
      logger.info(log_message)

      async def _execute_bg() -> ScheduleCycleResult:
        try:
          return await self._execute_pipeline_subprocess(
            cfg,
            cmd,
            trigger=trigger,
            label=label,
            reasons=reasons,
            next_run_local=None,
          )
        finally:
          if self._manual_task is asyncio.current_task():
            self._manual_task = None

      task = asyncio.create_task(_execute_bg(), name=task_name)
      self._manual_task = task
      return True, started_msg
    finally:
      self._manual_starting = False

  async def trigger_manual_run(
    self,
    *,
    force_refresh: Sequence[str] = ("lineup", "catalog", "epg"),
  ) -> tuple[bool, str]:
    """Start an immediate background pipeline sync if no run holds lock."""
    return await self._start_background_run(
      trigger="manual",
      label="Manual pipeline sync",
      reasons=("manual",),
      task_name="bellhop-manual-sync",
      log_message="Triggering manual pipeline sync from Admin UI.",
      force_refresh=force_refresh,
    )

  async def trigger_failed_rescan(
    self,
    before_start: Callable[[], Awaitable[None]] | None = None,
  ) -> tuple[bool, str]:
    """Start a background rescan of all currently failed stations."""

    def _precheck(cfg: AppConfig) -> tuple[bool, str]:
      failed_channels, unique_streams = _count_failed_mapping_channels(cfg)
      if failed_channels <= 0:
        return False, "No currently failed channels to rescan."
      ch_word = "channel" if failed_channels == 1 else "channels"
      st_word = "stream" if unique_streams == 1 else "streams"
      return (
        True,
        f"Rescanning {failed_channels} failed {ch_word} "
        f"({unique_streams} {st_word}) in background.",
      )

    return await self._start_background_run(
      trigger="rescan_failed",
      label="Failed-channel rescan",
      reasons=("rescan_failed",),
      task_name="bellhop-rescan-failed",
      log_message="Triggering failed-channel rescan from Admin UI.",
      extra_args=("--reprobe-failed",),
      precheck=_precheck,
      before_start=before_start,
    )

  async def _run_targeted_subprocess(
    self,
    *,
    prefix: str,
    trigger: str,
    extra_args: Sequence[str],
    before_start: Callable[[], Awaitable[None]] | None = None,
  ) -> tuple[bool, str, Mapping[str, object] | None, str]:
    if self._stop_event.is_set():
      return False, "busy", None, "Scheduler is shutting down."
    if self.is_sync_in_progress:
      return False, "busy", None, "A pipeline operation is already in progress."

    self._targeted_running = True
    cur_task = asyncio.current_task()
    if cur_task is not None:
      self._targeted_tasks.add(cur_task)
    tmp_path: Path | None = None
    secrets: tuple[str, ...] = ()
    try:
      cfg, kind, err_msg = await self._preflight_subprocess_run(label=trigger)
      if cfg is None:
        return False, kind, None, err_msg
      secrets = cfg.pipeline_secrets()
      if before_start is not None:
        await before_start()
        if self._stop_event.is_set():
          return False, "busy", None, "Scheduler is shutting down."
      tmp_path = await asyncio.to_thread(
        _create_private_temp_json, cfg.resolve_path(cfg.cache_dir), prefix
      )
      if self._stop_event.is_set():
        return False, "busy", None, "Scheduler is shutting down."
      cmd = build_pipeline_subprocess_cmd(
        cfg, extra_args=[*extra_args, "--result-json", str(tmp_path)]
      )
      rc, err_tail = await self._invoke_runner(
        cmd,
        cfg.project_root,
        trigger=trigger,
        redact_secrets=secrets,
      )
      if rc == EXIT_PIPELINE_LOCK_BUSY:
        return (
          False,
          "busy",
          None,
          "Pipeline lock is currently held by another process.",
        )
      if rc != 0:
        safe_tail = (
          redact_url_secrets(err_tail, secrets=secrets) if err_tail else ""
        )
        msg = (
          f"Subprocess exited with code {rc}: {safe_tail}"
          if safe_tail
          else f"Subprocess exited with code {rc}."
        )
        return False, "error", None, msg
      data = await asyncio.to_thread(read_json_mapping, tmp_path)
      if data is None:
        return (
          False,
          "error",
          None,
          "Subprocess completed without returning a result payload.",
        )
      return True, "ok", data, ""
    except asyncio.CancelledError:
      raise
    except Exception as exc:
      safe_exc = redact_url_secrets(str(exc), secrets=secrets)
      return False, "error", None, safe_exc
    finally:
      self._targeted_running = False
      if cur_task is not None:
        self._targeted_tasks.discard(cur_task)
      if tmp_path is not None:
        with contextlib.suppress(OSError):
          tmp_path.unlink(missing_ok=True)

  async def trigger_playback_failover(
    self,
    channel_id: str,
    failed_sids: tuple[int, ...],
    active_sid: int | None = None,
  ) -> tuple[bool, bool]:
    """Persist inline `/black.ts` failover via an isolated `bellhop run`."""
    cid = validate_safe_channel_id(channel_id)
    clean_sids: list[int] = []
    for sid in failed_sids:
      if (
        not isinstance(sid, bool)
        and int(sid) > 0
        and int(sid) not in clean_sids
      ):
        clean_sids.append(int(sid))
    if not cid or not clean_sids:
      return False, False
    extra_args = [
      "--failover-channel",
      cid,
      "--failed-sids",
      ",".join(str(s) for s in clean_sids),
    ]
    if (
      active_sid is not None
      and not isinstance(active_sid, bool)
      and active_sid > 0
    ):
      extra_args.extend(["--active-sid", str(int(active_sid))])
    ok, status, data, err_msg = await self._run_targeted_subprocess(
      prefix="bellhop-failover-",
      trigger="playback_failover",
      extra_args=extra_args,
    )
    if not ok or data is None:
      if status == "error" and err_msg:
        logger.warning("Playback failover error for %s: %s", cid, err_msg)
      return False, False
    return bool(data.get("ok")), bool(data.get("channel_offline"))

  async def trigger_channel_rescan(
    self,
    channel_id: str,
    before_start: Callable[[], Awaitable[None]] | None = None,
  ) -> AdminChannelRescanResponseDict:
    """Run an isolated live rescan for one channel (admin action)."""
    cid = validate_safe_channel_id(channel_id)
    if not cid:
      return _rescan_error_payload(
        str(channel_id or "").strip(), "error", "Invalid channel identifier."
      )
    ok, status, data, err_msg = await self._run_targeted_subprocess(
      prefix="bellhop-rescan-",
      trigger="admin_rescan",
      extra_args=["--reprobe-channel", cid],
      before_start=before_start,
    )
    if not ok or data is None:
      return _rescan_error_payload(
        cid, status, err_msg or "Rescan failed unexpectedly."
      )
    return {
      "ok": bool(data.get("ok")),
      "channel_id": str(data.get("channel_id") or cid),
      "started": bool(data.get("started")),
      "status": str(data.get("status") or "error"),
      "probed_streams": safe_int(data.get("probed_streams"), 0),
      "probed_ok": safe_int(data.get("probed_ok"), 0),
      "probed_failed": safe_int(data.get("probed_failed"), 0),
      "previous_stream_id": opt_int(data.get("previous_stream_id")),
      "selected_stream_id": opt_int(data.get("selected_stream_id")),
      "changed": bool(data.get("changed")),
      "message": str(data.get("message") or ""),
    }

  async def _run_loop(self) -> None:
    target_slot_ts: float | None = None
    last_spec: tuple[bool, str, str | None] | None = None

    while not self._stop_event.is_set():
      try:
        cfg = await asyncio.to_thread(self._config_manager.get)
      except (OSError, ValueError) as exc:
        logger.warning("Scheduler failed to reload config: %s", exc)
        if await self._sleep_until_or_stop(self._poll_cap_sec):
          break
        continue

      now = self._clock()
      cur_spec = (
        cfg.schedule.enabled,
        cfg.schedule.time,
        cfg.schedule.timezone,
      )
      if not cfg.schedule.enabled:
        target_slot_ts = None
        last_spec = cur_spec
        if await self._sleep_until_or_stop(self._poll_cap_sec):
          break
        continue

      if cur_spec != last_spec or target_slot_ts is None:
        win = compute_schedule_window(
          cfg.schedule.time, tz_name=cfg.schedule.timezone, now=now
        )
        target_slot_ts = win.next_run_ts
        last_spec = cur_spec

      remaining = target_slot_ts - now
      if remaining > 0.0:
        if await self._sleep_until_or_stop(min(remaining, self._poll_cap_sec)):
          break
        continue

      fired_slot = target_slot_ts
      await self.run_cycle_if_due(now=now, slot_ts=fired_slot)
      advance_ref = max(self._clock(), fired_slot + 0.001)
      next_win = compute_schedule_window(
        cfg.schedule.time, tz_name=cfg.schedule.timezone, now=advance_ref
      )
      target_slot_ts = next_win.next_run_ts

  async def start(self) -> None:
    """Start the background daily scheduler task if not already running."""
    if self._task is not None and not self._task.done():
      return
    self._stop_event.clear()
    try:
      cfg = await asyncio.to_thread(self._config_manager.get)
      if cfg.schedule.enabled:
        win = cfg.schedule_window(now=self._clock())
        if win is not None:
          logger.info(
            "Pipeline scheduler enabled (daily at %s %s; next run %s).",
            cfg.schedule.time,
            cfg.schedule.timezone or "local",
            win.next_run_local.strftime("%Y-%m-%d %H:%M %Z"),
          )
    except (OSError, ValueError):
      pass
    self._task = asyncio.create_task(
      self._run_loop(), name="bellhop-pipeline-scheduler"
    )

  async def stop(self) -> None:
    """Stop the background scheduler task and terminate any active child run."""
    self._stop_event.set()
    proc = self._active_proc
    if proc is not None and proc.returncode is None:
      await self._terminate_proc(proc)
    cur_task = asyncio.current_task()
    tasks_to_cancel: list[asyncio.Task[Any]] = [
      t
      for t in (self._task, self._manual_task, *self._targeted_tasks)
      if t is not None and t is not cur_task and not t.done()
    ]
    for task in tasks_to_cancel:
      task.cancel()
    for task in tasks_to_cancel:
      with contextlib.suppress(asyncio.CancelledError):
        await task
    self._task = None
    self._manual_task = None

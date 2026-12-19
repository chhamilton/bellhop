"""Startup freshness checks, probe health inspection, and due-work logic."""

from __future__ import annotations

import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from bellhop.common.api_contracts import AdminProbingHealthDict
from bellhop.common.export_bundle import ExportBundleReader
from bellhop.common.file_utils import read_json_mapping
from bellhop.common.schedule import (
  ScheduleWindow,
  compute_stream_fingerprint,
  is_cache_fresh,
  parse_iso_timestamp,
  select_due_revalidation_ids,
)
from bellhop.common.text_utils import opt_int, safe_int
from bellhop.config import AppConfig

ProbeState = Literal["ok", "failed", "unprobed"]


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
class IndexedMappingState:
  """Indexed mapping state and probe status snapshot shared across readers."""

  probing: AdminProbingHealthDict
  probing_summary: ProbingHealthSummary
  probe_status_by_sid: dict[int, ProbeState]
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


def iter_slot_candidates(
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


def load_mapping_and_probes(
  config: AppConfig,
  *,
  now: float | None = None,
  schedule_window: ScheduleWindow | None = None,
) -> IndexedMappingState:
  """Load `channel_mapping.json` and `stream_probes.json` into probe stats."""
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
    return IndexedMappingState(
      probing=empty_sum.to_dict(),
      probing_summary=empty_sum,
      probe_status_by_sid={},
      channels_raw={},
      raw_catalog_streams=raw_catalog_streams,
    )

  cand_fps: dict[int, str] = {}
  fallback_probes: dict[int, Mapping[str, object]] = {}
  for slot_raw in channels_raw.values():
    for sid, c_raw in iter_slot_candidates(slot_raw):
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
    return IndexedMappingState(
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
  probe_status_by_sid: dict[int, ProbeState] = {}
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
  return IndexedMappingState(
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
  return load_mapping_and_probes(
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


def count_failed_mapping_channels(config: AppConfig) -> tuple[int, int]:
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
    slot_sids = [sid for sid, _c in iter_slot_candidates(raw_slot)]
    if slot_sids:
      failed_stations += 1
      unique_sids.update(slot_sids)
  return failed_stations, len(unique_sids)

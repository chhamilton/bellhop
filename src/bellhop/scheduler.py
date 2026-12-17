"""Background daily pipeline scheduler and startup freshness checks."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from bellhop.common.export_bundle import ExportBundleReader
from bellhop.common.file_utils import read_json_mapping
from bellhop.common.schedule import (
  ScheduleWindow,
  compute_schedule_window,
  compute_stream_fingerprint,
  is_cache_fresh,
  parse_iso_timestamp,
  select_due_revalidation_ids,
)
from bellhop.config import AppConfig, ConfigManager

__all__ = [
  "EXIT_PIPELINE_LOCK_BUSY",
  "PipelineScheduler",
  "ScheduleCycleResult",
  "SubprocessRunner",
  "build_pipeline_subprocess_cmd",
  "check_startup_data_freshness",
  "find_due_pipeline_reasons",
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


def _validation_is_due(
  config: AppConfig,
  *,
  now: float,
  schedule_window: ScheduleWindow | None,
) -> bool:
  if not config.validation.enabled:
    return False
  mapping_raw = read_json_mapping(config.mapping_path_for())
  channels_raw = (
    mapping_raw.get("channels") if isinstance(mapping_raw, Mapping) else None
  )
  if not isinstance(channels_raw, Mapping) or not channels_raw:
    return False

  cand_fps: dict[int, str] = {}
  fallback_probes: dict[int, Mapping[str, object]] = {}
  for slot_raw in channels_raw.values():
    if not isinstance(slot_raw, Mapping):
      continue
    cands_raw = slot_raw.get("candidates")
    if not isinstance(cands_raw, Sequence) or isinstance(
      cands_raw, (str, bytes)
    ):
      continue
    for c_raw in cands_raw:
      if not isinstance(c_raw, Mapping):
        continue
      raw_sid = c_raw.get("stream_id")
      if isinstance(raw_sid, bool) or not isinstance(raw_sid, (int, str)):
        continue
      try:
        sid = int(raw_sid)
      except ValueError:
        continue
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
    return False

  probes_raw = read_json_mapping(config.stream_probes_path())
  probes_map = (
    probes_raw.get("probes") if isinstance(probes_raw, Mapping) else None
  )
  unchanged_ts: dict[int, float] = {}
  failed_ts: dict[int, float] = {}

  for sid, expected_fp in cand_fps.items():
    pr_raw = (
      probes_map.get(str(sid)) if isinstance(probes_map, Mapping) else None
    )
    pr = pr_raw if isinstance(pr_raw, Mapping) else fallback_probes.get(sid)
    if not isinstance(pr, Mapping):
      return True
    if str(pr.get("stream_fingerprint") or "") != expected_fp:
      return True
    checked_ts = parse_iso_timestamp(pr.get("checked_at"))
    if checked_ts is None:
      return True
    if bool(pr.get("ok", False)):
      unchanged_ts[sid] = checked_ts
    else:
      failed_ts[sid] = checked_ts

  u_overdue, u_paced = select_due_revalidation_ids(
    unchanged_ts,
    min_age_hours=config.validation.unchanged.min_age_hours,
    max_age_hours=config.validation.unchanged.max_age_hours,
    now=now,
    schedule_window=schedule_window,
  )
  if u_overdue or u_paced:
    return True

  f_overdue, f_paced = select_due_revalidation_ids(
    failed_ts,
    min_age_hours=config.validation.failed.min_age_hours,
    max_age_hours=config.validation.failed.max_age_hours,
    now=now,
    schedule_window=schedule_window,
  )
  return bool(f_overdue or f_paced)


def find_due_pipeline_reasons(
  config: AppConfig,
  *,
  now: float | None = None,
  schedule_window: ScheduleWindow | None = None,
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

  if _validation_is_due(config, now=ref_now, schedule_window=eff_window):
    reasons.append("validation")

  return reasons


@dataclass(frozen=True, slots=True)
class ScheduleCycleResult:
  """Outcome of one scheduled daily check / pipeline subprocess trigger."""

  triggered: bool
  reasons: tuple[str, ...]
  exit_code: int | None
  next_run_local: datetime | None


def build_pipeline_subprocess_cmd(config: AppConfig) -> list[str]:
  """Build argv for invoking `bellhop run --quiet` as an isolated child."""
  cmd = [sys.executable, "-m", "bellhop", "run", "--quiet"]
  if config.config_file is not None:
    cmd.extend(["-c", str(config.config_file)])
  return cmd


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
    self._active_proc: asyncio.subprocess.Process | None = None

  @property
  def is_running(self) -> bool:
    """Return `True` when the background scheduler loop task is active."""
    return self._task is not None and not self._task.done()

  async def _run_default_subprocess(
    self, cmd: Sequence[str], cwd: Path
  ) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
      *cmd,
      cwd=str(cwd),
      stdout=asyncio.subprocess.PIPE,
      stderr=asyncio.subprocess.PIPE,
    )
    self._active_proc = proc
    try:
      _stdout_bytes, stderr_bytes = await proc.communicate()
      rc = 0 if proc.returncode is None else int(proc.returncode)
      err_tail = (stderr_bytes or b"").decode("utf-8", errors="replace").strip()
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

    cmd = build_pipeline_subprocess_cmd(cfg)
    logger.info(
      "Triggering scheduled pipeline run (reasons=%s).", ", ".join(reasons)
    )
    runner = self._command_runner or self._run_default_subprocess
    try:
      rc, err_tail = await runner(cmd, cfg.project_root)
    except asyncio.CancelledError:
      raise
    except Exception as exc:
      logger.warning("Scheduled pipeline execution error: %s", exc)
      return ScheduleCycleResult(
        triggered=True,
        reasons=tuple(reasons),
        exit_code=1,
        next_run_local=window.next_run_local,
      )

    if rc == 0:
      logger.info(
        "Scheduled pipeline run completed (reasons=%s).", ", ".join(reasons)
      )
    elif rc == EXIT_PIPELINE_LOCK_BUSY:
      logger.info(
        "Scheduled pipeline run skipped because another `bellhop run` holds pipeline.lock."
      )
    else:
      logger.warning(
        "Scheduled pipeline run exited with code %d%s.",
        rc,
        f": {err_tail}" if err_tail else "",
      )

    return ScheduleCycleResult(
      triggered=True,
      reasons=tuple(reasons),
      exit_code=rc,
      next_run_local=window.next_run_local,
    )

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
    if self._task is not None and not self._task.done():
      self._task.cancel()
      with contextlib.suppress(asyncio.CancelledError):
        await self._task
    self._task = None

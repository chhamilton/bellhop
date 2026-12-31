"""Daily background scheduler and isolated `bellhop run` subprocess runner."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from bellhop.common.api_contracts import AdminChannelRescanResponseDict
from bellhop.common.dial import validate_safe_channel_id
from bellhop.common.file_utils import (
  ensure_private_dir,
  read_json_mapping,
  write_private_json,
)
from bellhop.common.http_utils import redact_url_secrets
from bellhop.common.ipc import (
  BELLHOP_RUN_TRIGGER_ENV,
  build_last_run_record,
  inspect_pipeline_lock,
)
from bellhop.common.schedule import compute_schedule_window, parse_iso_timestamp
from bellhop.common.text_utils import opt_int, safe_int
from bellhop.config import AppConfig, ConfigManager
from bellhop.scheduler.freshness import (
  count_failed_mapping_channels,
  find_due_pipeline_reasons,
)
from bellhop.scheduler.status import read_admin_last_run

logger = logging.getLogger("bellhop.scheduler")

EXIT_PIPELINE_LOCK_BUSY = 3

SubprocessRunner = Callable[[Sequence[str], Path], Awaitable[tuple[int, str]]]
SyncOutcomeCallback = Callable[[AppConfig, str, int, str], Awaitable[None]]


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
  last = read_admin_last_run(cfg)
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


class PipelineScheduler:
  """Daily wall-clock scheduler running `bellhop run` inside `bellhop serve`."""

  def __init__(
    self,
    config_manager: ConfigManager,
    *,
    clock: Callable[[], float] = time.time,
    command_runner: SubprocessRunner | None = None,
    poll_cap_sec: float = 300.0,
    on_sync_outcome: SyncOutcomeCallback | None = None,
  ) -> None:
    self._config_manager = config_manager
    self._clock = clock
    self._command_runner = command_runner
    self._poll_cap_sec = max(0.05, float(poll_cap_sec))
    self._on_sync_outcome = on_sync_outcome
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
      await self._notify_sync_outcome(
        cfg, trigger=trigger, rc=1, err_tail=safe_exc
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
      await self._notify_sync_outcome(cfg, trigger=trigger, rc=0, err_tail="")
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
      await self._notify_sync_outcome(
        cfg, trigger=trigger, rc=rc, err_tail=safe_tail
      )

    return ScheduleCycleResult(
      triggered=True,
      reasons=tuple(reasons),
      exit_code=rc,
      next_run_local=next_run_local,
    )

  async def _notify_sync_outcome(
    self,
    cfg: AppConfig,
    *,
    trigger: str,
    rc: int,
    err_tail: str,
  ) -> None:
    if self._stop_event.is_set():
      return
    cb = self._on_sync_outcome
    if cb is None:
      return
    try:
      await cb(cfg, trigger, rc, err_tail)
    except asyncio.CancelledError:
      raise
    except Exception as exc:
      safe_err = redact_url_secrets(str(exc), secrets=cfg.all_secrets())
      logger.warning("Sync outcome callback error: %s", safe_err)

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
      failed_channels, unique_streams = count_failed_mapping_channels(cfg)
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

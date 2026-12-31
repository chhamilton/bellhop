"""Periodic upstream service health monitor (`Xtream` & `Schedules Direct`).

Runs lightweight metadata-only probes on a configurable interval (default 60m)
using the existing per-host rate-limiting infrastructure (`TunerUsageTracker`),
confirms new failures after a short delay to filter transient blips, routes
anomalies through `AlertManager`, and publishes secret-free status snapshots
for the `/admin` console.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal
from urllib.parse import urlparse

from bellhop.common.accounts import (
  UserAccount,
  normalize_upstream_host_key,
)
from bellhop.common.api_contracts import (
  AdminUpstreamHealthDict,
  AdminUpstreamServiceHealthDict,
)
from bellhop.common.http_utils import redact_url_secrets
from bellhop.common.schedule import parse_iso_timestamp
from bellhop.config import AppConfig, ConfigManager
from bellhop.scheduler.alerts import AlertManager

__all__ = [
  "DEFAULT_PENDING_RETRY_SEC",
  "DEFAULT_STARTUP_DELAY_SEC",
  "SdProbeResult",
  "UpstreamHealthMonitor",
  "XtreamAccountProbeResult",
  "parse_expiry_epoch",
]

logger = logging.getLogger("bellhop.health")

DEFAULT_STARTUP_DELAY_SEC = 15.0
DEFAULT_PENDING_RETRY_SEC = 600.0

ServiceHealthStatus = Literal["ok", "degraded", "error", "unknown"]
ExpirySeverity = Literal["ok", "warning", "error"]


@dataclass(slots=True, frozen=True)
class XtreamAccountProbeResult:
  """Secret-free result of probing one Xtream account via `player_api.php`."""

  account_id: str
  reachable: bool
  status: str = ""
  exp_date: str | None = None
  error: str = ""


@dataclass(slots=True, frozen=True)
class SdProbeResult:
  """Secret-free result of probing Schedules Direct `GET /status`."""

  configured: bool
  reachable: bool
  online: bool = False
  system_status: str = ""
  system_message: str = ""
  account_expires: str | None = None
  lineup_count: int = 0
  error: str = ""


XtreamProbeFn = Callable[
  [str, UserAccount], Awaitable[XtreamAccountProbeResult]
]
SdProbeFn = Callable[[AppConfig], Awaitable[SdProbeResult]]


def parse_expiry_epoch(raw: str | None) -> float | None:
  """Parse a Unix epoch or ISO-8601 expiration string into UTC epoch seconds."""
  if not raw:
    return None
  cleaned = str(raw).strip()
  if not cleaned or cleaned.lower() in {"null", "none", "unlimited", "0"}:
    return None
  if cleaned.isdigit():
    val = float(int(cleaned))
    return val if val > 0.0 else None
  iso_ts = parse_iso_timestamp(cleaned)
  if iso_ts is not None and iso_ts > 0.0:
    return iso_ts
  try:
    dt = datetime.strptime(cleaned, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return dt.timestamp()
  except ValueError:
    return None


def _match_expiry_threshold(
  days_remaining: float, thresholds: tuple[int, ...]
) -> int | None:
  if not thresholds or days_remaining <= 0.0:
    return None
  matched: int | None = None
  for days in sorted(thresholds, reverse=True):
    if days_remaining <= float(days):
      matched = days
  return matched


def _format_expiry_date(epoch: float) -> str:
  return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%d")


def _extract_host_label(url: str) -> str:
  cleaned = (url or "").strip()
  if not cleaned:
    return ""
  parsed = urlparse(cleaned if "://" in cleaned else f"http://{cleaned}")
  return (parsed.hostname or cleaned).strip()


def _has_sd_credentials(cfg: AppConfig) -> bool:
  return any(
    lu.schedules_direct.has_credentials
    for lu in (cfg.lineup, *cfg.lineups.values())
  )


class UpstreamHealthMonitor:
  """Background periodic probe loop for upstream Xtream & Schedules Direct."""

  def __init__(
    self,
    config_manager: ConfigManager,
    alert_manager: AlertManager,
    *,
    xtream_probe: XtreamProbeFn | None = None,
    sd_probe: SdProbeFn | None = None,
    clock: Callable[[], float] = time.time,
    startup_delay_sec: float = DEFAULT_STARTUP_DELAY_SEC,
    pending_retry_sec: float = DEFAULT_PENDING_RETRY_SEC,
  ) -> None:
    self._config_manager = config_manager
    self._alert_manager = alert_manager
    self._xtream_probe = xtream_probe
    self._sd_probe = sd_probe
    self._clock = clock
    self._startup_delay_sec = max(0.0, float(startup_delay_sec))
    self._pending_retry_sec = max(1.0, float(pending_retry_sec))

    self._stop_event = asyncio.Event()
    self._task: asyncio.Task[None] | None = None
    self._probe_lock = asyncio.Lock()
    self._checking_count: int = 0
    self._last_checked_at: float | None = None
    self._services: list[AdminUpstreamServiceHealthDict] = []

  @property
  def is_running(self) -> bool:
    """Return `True` when the background health-monitor task is active."""
    return self._task is not None and not self._task.done()

  async def _sleep_or_stop(self, delay_sec: float) -> bool:
    if delay_sec <= 0.0:
      return self._stop_event.is_set()
    try:
      await asyncio.wait_for(self._stop_event.wait(), timeout=delay_sec)
      return True
    except TimeoutError:
      return False

  async def start(self) -> None:
    """Start the background upstream health monitor loop."""
    if self.is_running:
      return
    self._stop_event.clear()
    self._task = asyncio.create_task(
      self._run_loop(), name="bellhop-health-monitor"
    )

  async def stop(self) -> None:
    """Stop the background monitor task cleanly."""
    self._stop_event.set()
    task = self._task
    self._task = None
    if task is not None and not task.done():
      task.cancel()
      with contextlib.suppress(asyncio.CancelledError):
        await task

  def snapshot(
    self, *, cfg: AppConfig | None = None
  ) -> AdminUpstreamHealthDict:
    """Return secret-free upstream health & active alert status for `/admin`."""
    cur = cfg if cfg is not None else self._config_manager.get()
    services_copy: list[AdminUpstreamServiceHealthDict] = [
      {
        "id": s["id"],
        "kind": s["kind"],
        "name": s["name"],
        "target": s["target"],
        "status": s["status"],
        "summary": s["summary"],
        "detail": s["detail"],
        "checked_at": s["checked_at"],
      }
      for s in self._services
    ]
    return {
      "enabled": bool(cur.alerts.health_check.enabled),
      "alerts_enabled": bool(cur.alerts.enabled),
      "email_configured": self._alert_manager.is_email_configured(),
      "interval_minutes": float(cur.alerts.health_check.interval_minutes),
      "checking": self._checking_count > 0,
      "last_checked_at": self._last_checked_at,
      "services": services_copy,
      "active_alerts": self._alert_manager.active_incidents_snapshot(),
    }

  async def _safe_xtream_probe(
    self, cfg: AppConfig, server_url: str, acct: UserAccount
  ) -> XtreamAccountProbeResult:
    assert self._xtream_probe is not None
    try:
      return await self._xtream_probe(server_url, acct)
    except asyncio.CancelledError:
      raise
    except Exception as exc:
      safe_err = redact_url_secrets(
        f"{type(exc).__name__}: {exc}", secrets=cfg.all_secrets()
      )
      return XtreamAccountProbeResult(
        account_id=acct.account_id,
        reachable=False,
        error=safe_err,
      )

  async def _probe_xtream_accounts(
    self,
    cfg: AppConfig,
    *,
    precomputed: dict[str, XtreamAccountProbeResult] | None = None,
  ) -> tuple[list[XtreamAccountProbeResult], str]:
    server_url = cfg.xtream.server_url.strip()
    if not server_url or self._xtream_probe is None:
      return [], ""
    host_key = normalize_upstream_host_key(server_url) or _extract_host_label(
      server_url
    )
    results: list[XtreamAccountProbeResult] = []
    for acct in cfg.accounts:
      if not acct.upstream_username or not acct.upstream_password:
        continue
      if precomputed and acct.account_id in precomputed:
        results.append(precomputed[acct.account_id])
        continue
      results.append(await self._safe_xtream_probe(cfg, server_url, acct))
    return results, host_key

  async def _probe_sd(self, cfg: AppConfig) -> SdProbeResult | None:
    if self._sd_probe is None or not _has_sd_credentials(cfg):
      return None
    try:
      return await self._sd_probe(cfg)
    except asyncio.CancelledError:
      raise
    except Exception as exc:
      safe_err = redact_url_secrets(
        f"{type(exc).__name__}: {exc}", secrets=cfg.all_secrets()
      )
      return SdProbeResult(
        configured=True,
        reachable=False,
        online=False,
        system_status="Unreachable",
        error=safe_err,
      )

  async def _evaluate_expiry(
    self,
    *,
    key: str,
    label: str,
    exp_raw: str | None,
    thresholds: tuple[int, ...],
    now: float,
  ) -> tuple[str, ExpirySeverity]:
    """Evaluate expiry thresholds and dispatch/resolve alerts."""
    exp_ts = parse_expiry_epoch(exp_raw)
    if exp_ts is None:
      await self._alert_manager.resolve_incident(
        key=key, title=f"{label} expiration cleared"
      )
      return "", "ok"
    exp_date_str = _format_expiry_date(exp_ts)
    days_remaining = (exp_ts - now) / 86400.0
    if days_remaining <= 0.0:
      await self._alert_manager.report_incident(
        key=key,
        category="upstream",
        severity="error",
        title=f"{label} subscription expired",
        detail=f"{label} expired on {exp_date_str}.",
        threshold_tag="expired",
      )
      return f"expired {exp_date_str}", "error"
    matched = _match_expiry_threshold(days_remaining, thresholds)
    if matched is not None:
      rounded_days = max(1, int(days_remaining + 0.999))
      day_word = "day" if rounded_days == 1 else "days"
      await self._alert_manager.report_incident(
        key=key,
        category="upstream",
        severity="warning",
        title=f"{label} expires in {rounded_days} {day_word}",
        detail=(
          f"{label} expires on {exp_date_str} "
          f"(~{days_remaining:.1f} days remaining; threshold <= {matched}d)."
        ),
        threshold_tag=f"{matched}d",
      )
      return f"expires {exp_date_str} ({rounded_days}d)", "warning"
    await self._alert_manager.resolve_incident(
      key=key,
      title=f"{label} subscription renewed",
      detail=f"{label} now expires on {exp_date_str}.",
    )
    return f"expires {exp_date_str}", "ok"

  async def _reconcile_xtream_account(
    self,
    cfg: AppConfig,
    r: XtreamAccountProbeResult,
    *,
    provider_name: str,
    host_label: str,
    now: float,
  ) -> tuple[bool, str | None, str | None]:
    """Reconcile one account into `(active_ok, problem_note, warn_note)`."""
    acct_status_key = f"upstream:xtream_account:{r.account_id}:status"
    acct_expiry_key = f"upstream:xtream_account:{r.account_id}:expiry"
    acct_label = f"Xtream account '{r.account_id}' ({provider_name})"
    if not r.reachable:
      await self._alert_manager.report_incident(
        key=acct_status_key,
        category="upstream",
        severity="error",
        title=f"{acct_label} probe failed",
        detail=r.error or f"player_api.php lookup failed on {host_label}.",
      )
      return False, f"{r.account_id}: unreachable", None

    st_clean = r.status.strip() or "Active"
    if st_clean.lower() != "active":
      await self._alert_manager.resolve_incident(
        key=acct_expiry_key,
        title=f"{acct_label} expiry superseded by status {st_clean}",
      )
      await self._alert_manager.report_incident(
        key=acct_status_key,
        category="upstream",
        severity="error",
        title=f"{acct_label} status is {st_clean}",
        detail=(
          f"Upstream provider {host_label} reported status '{st_clean}' "
          f"for account '{r.account_id}'."
        ),
      )
      return False, f"{r.account_id}: {st_clean}", None

    await self._alert_manager.resolve_incident(
      key=acct_status_key,
      title=f"{acct_label} active again",
      detail=f"Upstream status returned to Active on {host_label}.",
    )
    exp_note, exp_sev = await self._evaluate_expiry(
      key=acct_expiry_key,
      label=acct_label,
      exp_raw=r.exp_date,
      thresholds=cfg.alerts.expiry_warning_days,
      now=now,
    )
    if exp_sev == "error":
      return False, f"{r.account_id}: {exp_note}", None
    if exp_sev == "warning":
      return True, None, f"{r.account_id}: {exp_note}"
    return True, None, None

  async def _reconcile_xtream(
    self,
    cfg: AppConfig,
    results: list[XtreamAccountProbeResult],
    *,
    host_key: str,
    now: float,
    checked_at: float,
  ) -> AdminUpstreamServiceHealthDict | None:
    if not results or not host_key:
      return None

    provider_name = (cfg.xtream.name or "").strip() or "Upstream Xtream"
    host_label = _extract_host_label(cfg.xtream.server_url) or host_key
    host_incident_key = f"upstream:xtream_host:{host_key}"
    reachable_rows = [r for r in results if r.reachable]
    unreachable_rows = [r for r in results if not r.reachable]

    if not reachable_rows:
      err_detail = (
        unreachable_rows[0].error
        or f"All {len(results)} account probe(s) failed against {host_label}."
      )
      await self._alert_manager.report_incident(
        key=host_incident_key,
        category="upstream",
        severity="error",
        title=f"{provider_name} unreachable ({host_label})",
        detail=(
          f"Upstream Xtream server {host_label} did not respond to "
          f"player_api.php ({len(unreachable_rows)}/{len(results)} account(s) "
          f"failed).\nLast error: {err_detail}"
        ),
      )
      return {
        "id": f"xtream:{host_key}",
        "kind": "xtream",
        "name": provider_name,
        "target": host_label,
        "status": "error",
        "summary": "Unreachable",
        "detail": err_detail,
        "checked_at": checked_at,
      }

    await self._alert_manager.resolve_incident(
      key=host_incident_key,
      title=f"{provider_name} reachable ({host_label})",
      detail=(
        f"Upstream Xtream server {host_label} responded "
        f"({len(reachable_rows)}/{len(results)} account(s) reachable)."
      ),
    )

    active_ok = 0
    problem_notes: list[str] = []
    warn_notes: list[str] = []
    for r in results:
      is_ok, prob, warn = await self._reconcile_xtream_account(
        cfg,
        r,
        provider_name=provider_name,
        host_label=host_label,
        now=now,
      )
      if is_ok:
        active_ok += 1
      if prob:
        problem_notes.append(prob)
      if warn:
        warn_notes.append(warn)

    svc_status: ServiceHealthStatus
    if problem_notes:
      svc_status = "error"
      summary = f"{active_ok}/{len(results)} active · " + ", ".join(
        problem_notes[:2]
      )
      detail = "; ".join(problem_notes + warn_notes)
    elif warn_notes:
      svc_status = "degraded"
      summary = f"{active_ok}/{len(results)} active · " + ", ".join(
        warn_notes[:2]
      )
      detail = "; ".join(warn_notes)
    else:
      svc_status = "ok"
      summary = f"{active_ok}/{len(results)} account(s) active"
      detail = f"player_api.php healthy on {host_label}"

    return {
      "id": f"xtream:{host_key}",
      "kind": "xtream",
      "name": provider_name,
      "target": host_label,
      "status": svc_status,
      "summary": summary,
      "detail": detail,
      "checked_at": checked_at,
    }

  async def _reconcile_sd(
    self,
    cfg: AppConfig,
    res: SdProbeResult | None,
    *,
    now: float,
    checked_at: float,
  ) -> AdminUpstreamServiceHealthDict | None:
    if res is None or not res.configured:
      return None

    sd_key = "upstream:schedules_direct"
    sd_exp_key = "upstream:schedules_direct:expiry"
    if not res.reachable or not res.online:
      err_detail = (
        res.error
        or res.system_message
        or f"Schedules Direct systemStatus={res.system_status or 'Offline'}."
      )
      await self._alert_manager.report_incident(
        key=sd_key,
        category="upstream",
        severity="error",
        title=(
          "Schedules Direct unreachable"
          if not res.reachable
          else f"Schedules Direct status: {res.system_status or 'Offline'}"
        ),
        detail=err_detail,
      )
      return {
        "id": "schedules_direct",
        "kind": "schedules_direct",
        "name": "Schedules Direct",
        "target": "json.schedulesdirect.org",
        "status": "error",
        "summary": "Unreachable"
        if not res.reachable
        else (res.system_status or "Offline"),
        "detail": err_detail,
        "checked_at": checked_at,
      }

    await self._alert_manager.resolve_incident(
      key=sd_key,
      title="Schedules Direct online",
      detail=res.system_message or "Schedules Direct /status reports Online.",
    )
    exp_note, exp_sev = await self._evaluate_expiry(
      key=sd_exp_key,
      label="Schedules Direct",
      exp_raw=res.account_expires,
      thresholds=cfg.alerts.expiry_warning_days,
      now=now,
    )
    svc_status: ServiceHealthStatus = (
      "error"
      if exp_sev == "error"
      else ("degraded" if exp_sev == "warning" else "ok")
    )
    summary_parts = [res.system_status or "Online"]
    if exp_note:
      summary_parts.append(exp_note)
    return {
      "id": "schedules_direct",
      "kind": "schedules_direct",
      "name": "Schedules Direct",
      "target": "json.schedulesdirect.org",
      "status": svc_status,
      "summary": " · ".join(summary_parts),
      "detail": res.system_message or f"{res.lineup_count} lineup(s) linked",
      "checked_at": checked_at,
    }

  def _find_unconfirmed_failures(
    self,
    xt_results: list[XtreamAccountProbeResult],
    host_key: str,
    sd_res: SdProbeResult | None,
  ) -> tuple[bool, set[str], bool]:
    """Identify newly failed targets not yet in active alerting state."""
    need_xt_host = bool(
      xt_results
      and host_key
      and all(not r.reachable for r in xt_results)
      and not self._alert_manager.is_incident_active(
        f"upstream:xtream_host:{host_key}"
      )
    )
    need_xt_accts: set[str] = set()
    if xt_results and not need_xt_host:
      for r in xt_results:
        is_bad = (not r.reachable) or (
          (r.status.strip() or "Active").lower() != "active"
        )
        if is_bad and not self._alert_manager.is_incident_active(
          f"upstream:xtream_account:{r.account_id}:status"
        ):
          need_xt_accts.add(r.account_id)

    need_sd = bool(
      sd_res is not None
      and sd_res.configured
      and (not sd_res.reachable or not sd_res.online)
      and not self._alert_manager.is_incident_active(
        "upstream:schedules_direct"
      )
    )
    return need_xt_host, need_xt_accts, need_sd

  async def _reprobe_unconfirmed(
    self,
    cfg: AppConfig,
    xt_results: list[XtreamAccountProbeResult],
    sd_res: SdProbeResult | None,
    *,
    need_xt_host: bool,
    need_xt_accts: set[str],
    need_sd: bool,
  ) -> tuple[list[XtreamAccountProbeResult], SdProbeResult | None]:
    updated_xt = list(xt_results)
    server_url = cfg.xtream.server_url.strip()
    if need_xt_host and self._xtream_probe is not None and server_url:
      rep = next(
        (
          a for a in cfg.accounts if a.upstream_username and a.upstream_password
        ),
        None,
      )
      if rep is not None:
        rep_res = await self._safe_xtream_probe(cfg, server_url, rep)
        if rep_res.reachable:
          updated_xt, _ = await self._probe_xtream_accounts(
            cfg, precomputed={rep.account_id: rep_res}
          )
    elif need_xt_accts and self._xtream_probe is not None and server_url:
      acct_map = {a.account_id: a for a in cfg.accounts}
      for idx, r in enumerate(updated_xt):
        if r.account_id in need_xt_accts and r.account_id in acct_map:
          updated_xt[idx] = await self._safe_xtream_probe(
            cfg, server_url, acct_map[r.account_id]
          )

    updated_sd = sd_res
    if need_sd:
      updated_sd = await self._probe_sd(cfg)
    return updated_xt, updated_sd

  async def _prune_orphaned_incidents(
    self, cfg: AppConfig, *, host_key: str
  ) -> None:
    keep_hosts = {f"upstream:xtream_host:{host_key}"} if host_key else set()
    await self._alert_manager.prune_incidents(
      "upstream:xtream_host:", keep_hosts
    )
    keep_accts: set[str] = set()
    for acct in cfg.accounts:
      if acct.upstream_username and acct.upstream_password:
        keep_accts.add(f"upstream:xtream_account:{acct.account_id}:status")
        keep_accts.add(f"upstream:xtream_account:{acct.account_id}:expiry")
    await self._alert_manager.prune_incidents(
      "upstream:xtream_account:", keep_accts
    )
    if not _has_sd_credentials(cfg):
      await self._alert_manager.prune_incidents(
        "upstream:schedules_direct", set()
      )

  async def run_check_now(
    self,
    *,
    trigger: str = "scheduled",
    allow_confirm_delay: bool = True,
  ) -> AdminUpstreamHealthDict:
    """Run one paced upstream health check cycle and return status snapshot."""
    self._checking_count += 1
    try:
      async with self._probe_lock:
        cfg = await asyncio.to_thread(self._config_manager.get)
        await self._alert_manager.flush_pending()
        xt_results, host_key = await self._probe_xtream_accounts(cfg)
        sd_res = await self._probe_sd(cfg)

      confirm_delay = float(cfg.alerts.health_check.confirm_delay_sec)
      need_xt_host, need_xt_accts, need_sd = self._find_unconfirmed_failures(
        xt_results, host_key, sd_res
      )
      if (
        allow_confirm_delay
        and confirm_delay > 0.0
        and (need_xt_host or need_xt_accts or need_sd)
      ):
        logger.info(
          "Upstream probe detected new failure; waiting %.0fs before "
          "confirmation re-check.",
          confirm_delay,
        )
        # Release `_probe_lock` during wait so manual checks don't stall.
        if await self._sleep_or_stop(confirm_delay):
          return self.snapshot(cfg=cfg)
        async with self._probe_lock:
          cfg = await asyncio.to_thread(self._config_manager.get)
          xt_results, sd_res = await self._reprobe_unconfirmed(
            cfg,
            xt_results,
            sd_res,
            need_xt_host=need_xt_host,
            need_xt_accts=need_xt_accts,
            need_sd=need_sd,
          )

      async with self._probe_lock:
        now = self._clock()
        services: list[AdminUpstreamServiceHealthDict] = []
        xt_svc = await self._reconcile_xtream(
          cfg, xt_results, host_key=host_key, now=now, checked_at=now
        )
        if xt_svc is not None:
          services.append(xt_svc)
        sd_svc = await self._reconcile_sd(cfg, sd_res, now=now, checked_at=now)
        if sd_svc is not None:
          services.append(sd_svc)
        await self._prune_orphaned_incidents(cfg, host_key=host_key)

        self._services = services
        self._last_checked_at = now
        logger.debug(
          "Upstream health check (%s) finished: %s",
          trigger,
          ", ".join(f"{s['name']}={s['status']}" for s in services) or "none",
        )
        return self.snapshot(cfg=cfg)
    finally:
      self._checking_count = max(0, self._checking_count - 1)

  async def _run_loop(self) -> None:
    try:
      await self._alert_manager.flush_pending()
    except asyncio.CancelledError:
      raise
    except Exception as exc:
      logger.warning(
        "Startup pending-alert flush error: %s", type(exc).__name__
      )

    if await self._sleep_or_stop(self._startup_delay_sec):
      return

    next_check_at = 0.0
    while not self._stop_event.is_set():
      wait_sec = self._pending_retry_sec
      try:
        cfg = await asyncio.to_thread(self._config_manager.get)
        now = self._clock()
        interval_sec = max(
          60.0, float(cfg.alerts.health_check.interval_minutes) * 60.0
        )
        if cfg.alerts.health_check.enabled:
          if next_check_at > 0.0:
            next_check_at = min(next_check_at, now + interval_sec)
          if now >= next_check_at:
            await self.run_check_now(
              trigger="scheduled", allow_confirm_delay=True
            )
            next_check_at = self._clock() + interval_sec
          wait_sec = max(1.0, next_check_at - self._clock())
        else:
          await self._alert_manager.flush_pending()
          next_check_at = 0.0
          wait_sec = self._pending_retry_sec
      except asyncio.CancelledError:
        raise
      except Exception as exc:
        logger.warning(
          "Upstream health monitor cycle error: %s", type(exc).__name__
        )
        next_check_at = self._clock() + 300.0
        wait_sec = 300.0

      if self._alert_manager.has_pending_deliveries():
        wait_sec = min(wait_sec, self._pending_retry_sec)
      if await self._sleep_or_stop(wait_sec):
        return

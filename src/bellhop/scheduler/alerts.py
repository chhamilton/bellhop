"""Persistent anomaly-only admin email alerting with delayed-delivery retry.

Tracks active incidents in an owner-only JSON store (`cache/alert_state.json`),
deduplicates alerts by stable incident key with configurable repeat cooldowns,
queues unsent notifications per failed recipient whenever SMTP or host DNS is
temporarily unreachable, and optionally emits a single `[RESOLVED]` email when
a previously alerted incident recovers.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from bellhop.common.accounts import select_pipeline_accounts
from bellhop.common.api_contracts import AdminActiveAlertDict
from bellhop.common.file_utils import read_json_mapping, write_private_json
from bellhop.common.http_utils import redact_url_secrets
from bellhop.common.mailer import (
  EmailSenderProtocol,
  MailerConfigError,
  MailerError,
)
from bellhop.common.schedule import resolve_schedule_tz
from bellhop.common.text_utils import safe_float, safe_int
from bellhop.config import AppConfig, ConfigManager

__all__ = [
  "ALERT_STATE_SCHEMA_VERSION",
  "MAX_PENDING_DELIVERY_ATTEMPTS",
  "AlertIncident",
  "AlertManager",
  "AlertSeverity",
]

logger = logging.getLogger("bellhop.alerts")

ALERT_STATE_SCHEMA_VERSION = 1
MAX_PENDING_DELIVERY_ATTEMPTS = 72
_SINGLE_LINE_UNSAFE_RE = re.compile(r"[\r\n\x00]+")

AlertSeverity = Literal["warning", "error"]
AlertPendingKind = Literal["", "alert", "recovery", "delayed_resolved"]
AlertStateKind = Literal["alerting", "resolved"]


def _sanitize_single_line(raw: str, *, fallback: str = "") -> str:
  cleaned = _SINGLE_LINE_UNSAFE_RE.sub(" ", raw or "").strip()
  return cleaned or fallback


def _opt_pos_float(raw: object) -> float | None:
  if raw is None:
    return None
  val = safe_float(raw, 0.0)
  return val if val > 0.0 else None


@dataclass(slots=True)
class AlertIncident:
  """Persisted state for one active or pending-delivery admin incident."""

  key: str
  category: str
  severity: AlertSeverity
  title: str
  detail: str
  state: AlertStateKind = "alerting"
  first_seen_at: float = 0.0
  last_seen_at: float = 0.0
  resolved_at: float | None = None
  resolved_title: str = ""
  resolved_detail: str = ""
  last_sent_at: float | None = None
  send_count: int = 0
  threshold_tag: str = ""
  pending_delivery: bool = False
  pending_kind: AlertPendingKind = ""
  pending_since: float | None = None
  pending_recipients: list[str] = field(default_factory=list)
  delivery_attempts: int = 0
  last_delivery_error: str | None = None

  def to_dict(self) -> dict[str, Any]:
    return {
      "key": self.key,
      "category": self.category,
      "severity": self.severity,
      "title": self.title,
      "detail": self.detail,
      "state": self.state,
      "first_seen_at": self.first_seen_at,
      "last_seen_at": self.last_seen_at,
      "resolved_at": self.resolved_at,
      "resolved_title": self.resolved_title,
      "resolved_detail": self.resolved_detail,
      "last_sent_at": self.last_sent_at,
      "send_count": self.send_count,
      "threshold_tag": self.threshold_tag,
      "pending_delivery": self.pending_delivery,
      "pending_kind": self.pending_kind,
      "pending_since": self.pending_since,
      "pending_recipients": list(self.pending_recipients),
      "delivery_attempts": self.delivery_attempts,
      "last_delivery_error": self.last_delivery_error,
    }

  @classmethod
  def from_dict(cls, raw: Mapping[str, Any]) -> AlertIncident | None:
    key = str(raw.get("key") or "").strip()
    if not key:
      return None
    raw_sev = str(raw.get("severity") or "error").strip().lower()
    sev: AlertSeverity = "warning" if raw_sev == "warning" else "error"
    raw_state = str(raw.get("state") or "alerting").strip().lower()
    state: AlertStateKind = (
      "resolved" if raw_state == "resolved" else "alerting"
    )
    raw_pk = str(raw.get("pending_kind") or "").strip().lower()
    pk: AlertPendingKind
    if raw_pk == "alert":
      pk = "alert"
    elif raw_pk == "recovery":
      pk = "recovery"
    elif raw_pk == "delayed_resolved":
      pk = "delayed_resolved"
    else:
      pk = ""
    raw_pend_r = raw.get("pending_recipients")
    pend_recips = (
      [str(r).strip() for r in raw_pend_r if str(r).strip()]
      if isinstance(raw_pend_r, list)
      else []
    )
    raw_err = raw.get("last_delivery_error")
    err_str = str(raw_err).strip() if raw_err is not None else ""
    return cls(
      key=key,
      category=str(raw.get("category") or "system").strip() or "system",
      severity=sev,
      title=_sanitize_single_line(str(raw.get("title") or ""), fallback=key),
      detail=str(raw.get("detail") or "").strip(),
      state=state,
      first_seen_at=safe_float(raw.get("first_seen_at"), 0.0),
      last_seen_at=safe_float(raw.get("last_seen_at"), 0.0),
      resolved_at=_opt_pos_float(raw.get("resolved_at")),
      resolved_title=_sanitize_single_line(
        str(raw.get("resolved_title") or "")
      ),
      resolved_detail=str(raw.get("resolved_detail") or "").strip(),
      last_sent_at=_opt_pos_float(raw.get("last_sent_at")),
      send_count=max(0, safe_int(raw.get("send_count"), 0)),
      threshold_tag=str(raw.get("threshold_tag") or "").strip(),
      pending_delivery=bool(raw.get("pending_delivery", False)),
      pending_kind=pk,
      pending_since=_opt_pos_float(raw.get("pending_since")),
      pending_recipients=pend_recips,
      delivery_attempts=max(0, safe_int(raw.get("delivery_attempts"), 0)),
      last_delivery_error=err_str or None,
    )

  def to_public_dict(self) -> AdminActiveAlertDict:
    return {
      "key": self.key,
      "category": self.category,
      "severity": self.severity,
      "title": self.title,
      "detail": self.detail,
      "first_seen_at": self.first_seen_at,
      "last_seen_at": self.last_seen_at,
      "last_sent_at": self.last_sent_at,
      "pending_delivery": self.pending_delivery,
    }


def _format_alert_timestamp(epoch: float, tz_name: str | None) -> str:
  if epoch <= 0.0:
    return "unknown"
  dt_utc = datetime.fromtimestamp(epoch, tz=timezone.utc)
  tz = resolve_schedule_tz(tz_name)
  dt_local = dt_utc.astimezone(tz)
  utc_str = dt_utc.strftime("%Y-%m-%d %H:%M:%S UTC")
  local_str = dt_local.strftime("%Y-%m-%d %H:%M:%S %Z")
  if local_str == utc_str:
    return utc_str
  return f"{local_str} ({utc_str})"


def _admin_console_url(cfg: AppConfig) -> str:
  for raw in cfg.serve.web.public_base_urls:
    cleaned = str(raw or "").strip().rstrip("/")
    if cleaned:
      return f"{cleaned}/admin"
  return ""


def _resolve_recipients(cfg: AppConfig) -> list[str]:
  if cfg.alerts.recipients:
    return list(cfg.alerts.recipients)
  seen: set[str] = set()
  out: list[str] = []
  for acct in select_pipeline_accounts(cfg.accounts):
    email = acct.email.strip()
    if email and email not in seen:
      seen.add(email)
      out.append(email)
  return out


def _alert_heading_and_badge(
  inc: AlertIncident, *, kind: AlertPendingKind
) -> tuple[str, str, str, str]:
  """Return `(subject, heading, badge_bg, badge_text)` for `inc` and `kind`."""
  if kind == "recovery":
    rec_title = _sanitize_single_line(
      inc.resolved_title or inc.title, fallback=inc.key
    )
    return (
      f"[Bellhop] [RESOLVED] {rec_title}",
      f"Resolved: {rec_title}",
      "#166534",
      "RESOLVED",
    )
  if kind == "delayed_resolved":
    clean_title = _sanitize_single_line(inc.title, fallback=inc.key)
    return (
      f"[Bellhop] [DELAYED — RESOLVED] {clean_title}",
      f"Delayed Alert (Now Resolved): {clean_title}",
      "#1d4ed8",
      "DELAYED · RESOLVED",
    )
  clean_title = _sanitize_single_line(inc.title, fallback=inc.key)
  sev_tag = "WARNING" if inc.severity == "warning" else "ALERT"
  badge_bg = "#b45309" if inc.severity == "warning" else "#b91c1c"
  return (
    f"[Bellhop] [{sev_tag}] {clean_title}",
    clean_title,
    badge_bg,
    sev_tag,
  )


def _build_alert_text(
  inc: AlertIncident,
  *,
  kind: AlertPendingKind,
  first_str: str,
  now_str: str,
  resolved_str: str,
  delayed_note: str,
  admin_url: str,
) -> str:
  if kind == "recovery":
    rec_title = inc.resolved_title or inc.title
    lines = [
      f"Bellhop incident resolved: {rec_title}",
      "",
      f"Incident:    {inc.key}",
      f"Category:    {inc.category}",
      f"Started:     {first_str}",
      f"Resolved:    {resolved_str}",
    ]
    if inc.resolved_detail:
      lines.extend(["", f"Details: {inc.resolved_detail}"])
    elif inc.detail:
      lines.extend(["", f"Prior issue: {inc.detail}"])
  elif kind == "delayed_resolved":
    lines = [
      "Bellhop detected an incident that could not be emailed immediately "
      f"and has since recovered: {inc.title}",
      "",
      f"Incident:    {inc.key}",
      f"Category:    {inc.category}",
      f"Started:     {first_str}",
      f"Resolved:    {resolved_str}",
      "",
      f"Original issue: {inc.detail or inc.title}",
    ]
    if inc.resolved_detail:
      lines.append(f"Resolution:     {inc.resolved_detail}")
  else:
    sev_tag = "warning" if inc.severity == "warning" else "alert"
    lines = [
      f"Bellhop {sev_tag}: {inc.title}",
      "",
      f"Incident:    {inc.key}",
      f"Category:    {inc.category}",
      f"Severity:    {inc.severity}",
      f"First seen:  {first_str}",
      f"Observed:    {now_str}",
      "",
      inc.detail or inc.title,
    ]

  if delayed_note:
    lines.extend(["", f"Note: {delayed_note}"])
  if admin_url:
    lines.extend(["", f"Admin Console: {admin_url}"])
  return "\n".join(lines) + "\n"


def _build_alert_html(
  inc: AlertIncident,
  *,
  kind: AlertPendingKind,
  heading: str,
  badge_bg: str,
  badge_text: str,
  first_str: str,
  now_str: str,
  resolved_str: str,
  delayed_note: str,
  admin_url: str,
) -> str:
  meta_rows = [
    ("Incident", inc.key),
    ("Category", inc.category),
    ("First seen", first_str),
    (
      ("Resolved", resolved_str)
      if kind in {"recovery", "delayed_resolved"}
      else ("Observed", now_str)
    ),
  ]
  meta_html = "".join(
    "<tr>"
    f'<td style="padding:4px 12px 4px 0;color:#64748b;font-size:13px;">'
    f"{html.escape(label)}</td>"
    f'<td style="padding:4px 0;color:#0f172a;font-size:13px;'
    f'font-family:monospace;">{html.escape(val)}</td>'
    "</tr>"
    for label, val in meta_rows
  )
  detail_block = (
    inc.resolved_detail
    if kind == "recovery" and inc.resolved_detail
    else (inc.detail or inc.title)
  )
  extra_res_html = (
    f'<p style="margin:8px 0 0;font-size:13px;color:#166534;">'
    f"<strong>Resolution:</strong> {html.escape(inc.resolved_detail)}</p>"
    if kind == "delayed_resolved" and inc.resolved_detail
    else ""
  )
  delayed_html = (
    f'<p style="margin:12px 0 0;padding:10px 12px;background:#eff6ff;'
    f'border-left:3px solid #2563eb;font-size:13px;color:#1e3a8a;">'
    f"{html.escape(delayed_note)}</p>"
    if delayed_note
    else ""
  )
  admin_link_html = (
    f'<p style="margin:16px 0 0;">'
    f'<a href="{html.escape(admin_url)}" style="display:inline-block;'
    f"padding:8px 14px;background:#0f172a;color:#ffffff;text-decoration:none;"
    f'border-radius:6px;font-size:13px;font-weight:600;">'
    f"Open Bellhop Admin Console</a></p>"
    if admin_url
    else ""
  )
  return (
    '<!DOCTYPE html><html><body style="font-family:-apple-system,'
    "BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;background:#f8fafc;"
    'padding:20px;color:#0f172a;">'
    '<div style="max-width:600px;margin:0 auto;background:#ffffff;'
    'border:1px solid #e2e8f0;border-radius:10px;padding:20px 24px;">'
    '<div style="margin-bottom:12px;">'
    f'<span style="display:inline-block;padding:3px 9px;border-radius:999px;'
    f"background:{badge_bg};color:#ffffff;font-size:11px;font-weight:700;"
    f'letter-spacing:0.04em;">{html.escape(badge_text)}</span></div>'
    f'<h2 style="margin:0 0 12px;font-size:18px;color:#0f172a;">'
    f"{html.escape(heading)}</h2>"
    f'<table style="border-collapse:collapse;margin-bottom:14px;">'
    f"{meta_html}</table>"
    f'<pre style="margin:0;padding:12px;background:#f1f5f9;border-radius:6px;'
    f"white-space:pre-wrap;word-break:break-word;font-size:13px;"
    f'color:#0f172a;">{html.escape(detail_block)}</pre>'
    f"{extra_res_html}{delayed_html}{admin_link_html}"
    "</div></body></html>"
  )


def _build_alert_email(
  cfg: AppConfig,
  inc: AlertIncident,
  *,
  kind: AlertPendingKind,
  now: float,
) -> tuple[str, str, str]:
  tz_name = cfg.schedule.timezone
  first_str = _format_alert_timestamp(inc.first_seen_at or now, tz_name)
  now_str = _format_alert_timestamp(now, tz_name)
  resolved_str = _format_alert_timestamp(inc.resolved_at or now, tz_name)
  delayed_note = ""
  if inc.pending_since is not None and (now - inc.pending_since) >= 60.0:
    pend_str = _format_alert_timestamp(inc.pending_since, tz_name)
    delayed_note = (
      f"Delivery was delayed (first queued at {pend_str}; "
      f"delivered at {now_str} once SMTP became reachable)."
    )
  admin_url = _admin_console_url(cfg)
  subject, heading, badge_bg, badge_text = _alert_heading_and_badge(
    inc, kind=kind
  )
  text_body = _build_alert_text(
    inc,
    kind=kind,
    first_str=first_str,
    now_str=now_str,
    resolved_str=resolved_str,
    delayed_note=delayed_note,
    admin_url=admin_url,
  )
  html_body = _build_alert_html(
    inc,
    kind=kind,
    heading=heading,
    badge_bg=badge_bg,
    badge_text=badge_text,
    first_str=first_str,
    now_str=now_str,
    resolved_str=resolved_str,
    delayed_note=delayed_note,
    admin_url=admin_url,
  )
  return subject, text_body, html_body


class AlertManager:
  """Deduplicated persistent admin alert dispatcher with SMTP failure retry."""

  def __init__(
    self,
    config_manager: ConfigManager,
    *,
    state_path: Path | None = None,
    email_sender: EmailSenderProtocol | None = None,
    email_sender_provider: Callable[[], EmailSenderProtocol | None]
    | None = None,
    clock: Callable[[], float] = time.time,
  ) -> None:
    self._config_manager = config_manager
    self._explicit_state_path = state_path
    self._email_sender = email_sender
    self._email_sender_provider = email_sender_provider
    self._clock = clock
    self._lock = asyncio.Lock()
    self._incidents: dict[str, AlertIncident] = {}
    self._loaded: bool = False

  def _state_path(self, cfg: AppConfig) -> Path:
    if self._explicit_state_path is not None:
      return self._explicit_state_path
    return cfg.alert_state_path()

  def _load_sync(self, path: Path) -> dict[str, AlertIncident]:
    raw = read_json_mapping(path)
    if not isinstance(raw, Mapping):
      return {}
    raw_items = raw.get("incidents")
    if not isinstance(raw_items, Mapping):
      return {}
    loaded: dict[str, AlertIncident] = {}
    for item in raw_items.values():
      if isinstance(item, Mapping):
        inc = AlertIncident.from_dict(item)
        if inc is not None:
          loaded[inc.key] = inc
    return loaded

  def _save_sync(
    self, path: Path, incidents: Mapping[str, AlertIncident]
  ) -> None:
    payload = {
      "schema_version": ALERT_STATE_SCHEMA_VERSION,
      "updated_at": self._clock(),
      "incidents": {k: inc.to_dict() for k, inc in sorted(incidents.items())},
    }
    try:
      write_private_json(path, payload)
    except OSError as exc:
      logger.warning("Failed writing alert state %s: %s", path, exc)

  def _ensure_loaded_sync(self, cfg: AppConfig | None = None) -> None:
    if self._loaded:
      return
    cur = cfg if cfg is not None else self._config_manager.get()
    self._incidents = self._load_sync(self._state_path(cur))
    self._loaded = True

  async def _ensure_loaded(self, cfg: AppConfig) -> None:
    if self._loaded:
      return
    path = self._state_path(cfg)
    self._incidents = await asyncio.to_thread(self._load_sync, path)
    self._loaded = True

  async def load(self) -> None:
    """Eagerly load persisted alert state from disk."""
    async with self._lock:
      cfg = await asyncio.to_thread(self._config_manager.get)
      await self._ensure_loaded(cfg)

  def _resolve_sender(self) -> EmailSenderProtocol | None:
    if self._email_sender is not None:
      return self._email_sender
    if self._email_sender_provider is not None:
      return self._email_sender_provider()
    return None

  def _resolve_delivery_target(
    self, cfg: AppConfig
  ) -> tuple[EmailSenderProtocol, list[str]] | None:
    if not cfg.alerts.enabled:
      return None
    sender = self._resolve_sender()
    if sender is None:
      return None
    recipients = _resolve_recipients(cfg)
    if not recipients:
      return None
    return sender, recipients

  def is_email_configured(self) -> bool:
    """Return `True` when outbound email delivery is currently available."""
    return self._resolve_sender() is not None

  def is_incident_active(self, key: str) -> bool:
    """Return `True` when `key` is currently in active `alerting` state."""
    self._ensure_loaded_sync()
    inc = self._incidents.get(key)
    return inc is not None and inc.state == "alerting"

  def has_pending_deliveries(self) -> bool:
    """Return `True` when any alert or recovery awaits SMTP retry."""
    self._ensure_loaded_sync()
    return any(inc.pending_delivery for inc in self._incidents.values())

  def active_incidents_snapshot(self) -> list[AdminActiveAlertDict]:
    """Return active alerting incidents (errors first, then newest-first)."""
    self._ensure_loaded_sync()
    rows = [
      inc.to_public_dict()
      for inc in self._incidents.values()
      if inc.state == "alerting"
    ]
    rows.sort(
      key=lambda r: (
        0 if r["severity"] == "error" else 1,
        -r["last_seen_at"],
        r["key"],
      )
    )
    return rows

  async def _deliver(
    self,
    cfg: AppConfig,
    inc: AlertIncident,
    *,
    kind: AlertPendingKind,
    now: float,
    target_recipients: Sequence[str] | None = None,
  ) -> tuple[list[str], list[str], str | None, bool]:
    """Deliver to `target_recipients`, returning `(ok, failed, err, fatal)`."""
    resolved = self._resolve_delivery_target(cfg)
    if resolved is None:
      return [], [], None, False
    sender, default_recipients = resolved
    recipients = (
      list(target_recipients) if target_recipients else default_recipients
    )
    if not recipients:
      return [], [], None, False

    subject, text_body, html_body = _build_alert_email(
      cfg, inc, kind=kind, now=now
    )
    secrets = cfg.all_secrets()
    succeeded: list[str] = []
    failed: list[str] = []
    failed_errors: list[str] = []
    fatal_config = False
    for recipient in recipients:
      try:
        await sender.send(
          to_address=recipient,
          subject=subject,
          text_body=text_body,
          html_body=html_body,
        )
        succeeded.append(recipient)
      except MailerConfigError as exc:
        safe_err = redact_url_secrets(str(exc), secrets=secrets)
        failed.append(recipient)
        failed_errors.append(f"{recipient}: {safe_err}")
        fatal_config = True
        logger.warning(
          "Permanent config error delivering admin alert %s (%s) to %s: %s",
          inc.key,
          kind,
          recipient,
          safe_err,
        )
      except (MailerError, OSError, RuntimeError) as exc:
        safe_err = redact_url_secrets(str(exc), secrets=secrets)
        failed.append(recipient)
        failed_errors.append(f"{recipient}: {safe_err}")
        logger.warning(
          "Failed delivering admin alert %s (%s) to %s: %s",
          inc.key,
          kind,
          recipient,
          safe_err,
        )
    if succeeded and not failed:
      logger.info(
        "Delivered admin alert %s (%s) to %d recipient(s).",
        inc.key,
        kind,
        len(succeeded),
      )
      return succeeded, [], None, False
    return (
      succeeded,
      failed,
      "; ".join(failed_errors)[:300] if failed_errors else None,
      fatal_config and not succeeded,
    )

  @staticmethod
  def _apply_delivery_outcome(
    inc: AlertIncident,
    *,
    kind: AlertPendingKind,
    now: float,
    succeeded: list[str],
    failed: list[str],
    err_msg: str | None,
    fatal_config: bool,
  ) -> bool:
    """Update incident delivery fields; return `True` when fully delivered."""
    if succeeded and kind == "alert":
      inc.send_count += 1
      inc.last_sent_at = now
    if not failed:
      inc.pending_delivery = False
      inc.pending_kind = ""
      inc.pending_since = None
      inc.pending_recipients = []
      inc.delivery_attempts = 0
      inc.last_delivery_error = None
      return True

    inc.delivery_attempts += 1
    inc.last_delivery_error = err_msg
    if fatal_config or inc.delivery_attempts >= MAX_PENDING_DELIVERY_ATTEMPTS:
      logger.warning(
        "Dropping pending delivery for %s (%s) after %d attempt(s): %s",
        inc.key,
        kind,
        inc.delivery_attempts,
        err_msg or "permanent failure",
      )
      inc.pending_delivery = False
      inc.pending_kind = ""
      inc.pending_since = None
      inc.pending_recipients = []
      return False

    inc.pending_delivery = True
    inc.pending_kind = kind
    if inc.pending_since is None:
      inc.pending_since = now
    inc.pending_recipients = list(failed)
    return False

  async def report_incident(
    self,
    *,
    key: str,
    category: str,
    title: str,
    detail: str,
    severity: AlertSeverity = "error",
    threshold_tag: str = "",
  ) -> bool:
    """Record an active anomaly and email admins subject to dedup/cooldown.

    Returns `True` when an email notification was delivered to at least one
    recipient on this call.
    """
    async with self._lock:
      cfg = await asyncio.to_thread(self._config_manager.get)
      await self._ensure_loaded(cfg)
      now = self._clock()
      secrets = cfg.all_secrets()
      safe_title = _sanitize_single_line(
        redact_url_secrets(title, secrets=secrets), fallback=key
      )
      safe_detail = redact_url_secrets(detail.strip(), secrets=secrets)

      existing = self._incidents.get(key)
      is_new_or_reopened = existing is None or existing.state != "alerting"
      threshold_changed = (
        existing is not None
        and existing.state == "alerting"
        and bool(threshold_tag)
        and threshold_tag != existing.threshold_tag
      )
      if is_new_or_reopened:
        inc = AlertIncident(
          key=key,
          category=category,
          severity=severity,
          title=safe_title,
          detail=safe_detail,
          state="alerting",
          first_seen_at=now,
          last_seen_at=now,
          threshold_tag=threshold_tag,
        )
        self._incidents[key] = inc
      else:
        assert existing is not None
        inc = existing
        inc.category = category
        inc.severity = severity
        inc.title = safe_title
        inc.detail = safe_detail
        inc.last_seen_at = now
        if threshold_tag:
          inc.threshold_tag = threshold_tag

      repeat_sec = max(3600.0, float(cfg.alerts.repeat_interval_hours) * 3600.0)
      due_repeat = (
        inc.last_sent_at is not None and (now - inc.last_sent_at) >= repeat_sec
      )
      never_sent = inc.send_count == 0
      should_send = bool(
        is_new_or_reopened
        or threshold_changed
        or due_repeat
        or never_sent
        or inc.pending_delivery
      )

      sent = False
      if should_send and self._resolve_delivery_target(cfg) is not None:
        # On threshold change or repeat reminder, notify all recipients; on
        # pending retry, notify only recipients that previously failed.
        retry_subset = (
          inc.pending_recipients
          if (
            inc.pending_delivery
            and inc.pending_recipients
            and not (is_new_or_reopened or threshold_changed or due_repeat)
          )
          else None
        )
        succeeded, failed, err_msg, fatal_cfg = await self._deliver(
          cfg,
          inc,
          kind="alert",
          now=now,
          target_recipients=retry_subset,
        )
        sent = bool(succeeded)
        self._apply_delivery_outcome(
          inc,
          kind="alert",
          now=now,
          succeeded=succeeded,
          failed=failed,
          err_msg=err_msg,
          fatal_config=fatal_cfg,
        )

      await asyncio.to_thread(
        self._save_sync, self._state_path(cfg), self._incidents
      )
      return sent

  async def resolve_incident(
    self,
    *,
    key: str,
    title: str,
    detail: str = "",
  ) -> bool:
    """Resolve an active incident, sending `[RESOLVED]` only if alerted.

    Returns `True` when a recovery or delayed-resolution email was delivered.
    """
    async with self._lock:
      cfg = await asyncio.to_thread(self._config_manager.get)
      await self._ensure_loaded(cfg)
      inc = self._incidents.get(key)
      if inc is None:
        return False

      can_email = self._resolve_delivery_target(cfg) is not None

      # Already resolved and queued for SMTP retry -> keep queued for
      # `flush_pending()` unless email/recovery alerts were disabled.
      if inc.state == "resolved":
        if inc.pending_delivery and can_email:
          if (
            inc.pending_kind == "recovery" and not cfg.alerts.notify_on_recovery
          ):
            self._incidents.pop(key, None)
            await asyncio.to_thread(
              self._save_sync, self._state_path(cfg), self._incidents
            )
          return False
        self._incidents.pop(key, None)
        await asyncio.to_thread(
          self._save_sync, self._state_path(cfg), self._incidents
        )
        return False

      now = self._clock()
      secrets = cfg.all_secrets()
      safe_title = _sanitize_single_line(
        redact_url_secrets(title, secrets=secrets), fallback=inc.title
      )
      safe_detail = redact_url_secrets(detail.strip(), secrets=secrets)

      kind: AlertPendingKind | None = None
      if inc.send_count > 0:
        if cfg.alerts.notify_on_recovery and can_email:
          kind = "recovery"
      elif inc.pending_delivery and inc.pending_kind == "alert" and can_email:
        kind = "delayed_resolved"

      if kind is None:
        self._incidents.pop(key, None)
        await asyncio.to_thread(
          self._save_sync, self._state_path(cfg), self._incidents
        )
        return False

      inc.state = "resolved"
      inc.resolved_at = inc.resolved_at or now
      inc.resolved_title = safe_title
      inc.resolved_detail = safe_detail
      inc.delivery_attempts = 0
      inc.pending_recipients = []
      succeeded, failed, err_msg, fatal_cfg = await self._deliver(
        cfg, inc, kind=kind, now=now
      )
      fully_done = self._apply_delivery_outcome(
        inc,
        kind=kind,
        now=now,
        succeeded=succeeded,
        failed=failed,
        err_msg=err_msg,
        fatal_config=fatal_cfg,
      )
      if fully_done or not inc.pending_delivery:
        self._incidents.pop(key, None)
      await asyncio.to_thread(
        self._save_sync, self._state_path(cfg), self._incidents
      )
      return bool(succeeded)

  async def prune_incidents(self, prefix: str, keep_keys: set[str]) -> int:
    """Prune orphaned `prefix` incidents absent from `keep_keys`."""
    async with self._lock:
      cfg = await asyncio.to_thread(self._config_manager.get)
      await self._ensure_loaded(cfg)
      stale = [
        k
        for k, inc in self._incidents.items()
        if k.startswith(prefix)
        and k not in keep_keys
        and not inc.pending_delivery
      ]
      if not stale:
        return 0
      for k in stale:
        self._incidents.pop(k, None)
      await asyncio.to_thread(
        self._save_sync, self._state_path(cfg), self._incidents
      )
      return len(stale)

  async def flush_pending(self) -> int:
    """Retry any queued alerts/recoveries that failed prior SMTP delivery."""
    async with self._lock:
      cfg = await asyncio.to_thread(self._config_manager.get)
      await self._ensure_loaded(cfg)
      pending_keys = [
        k for k, inc in self._incidents.items() if inc.pending_delivery
      ]
      if not pending_keys:
        return 0
      if self._resolve_delivery_target(cfg) is None:
        return 0

      now = self._clock()
      delivered = 0
      dirty = False
      for key in pending_keys:
        inc = self._incidents.get(key)
        if inc is None or not inc.pending_delivery:
          continue
        kind: AlertPendingKind = inc.pending_kind or (
          "recovery" if inc.state == "resolved" else "alert"
        )
        succeeded, failed, err_msg, fatal_cfg = await self._deliver(
          cfg,
          inc,
          kind=kind,
          now=now,
          target_recipients=inc.pending_recipients or None,
        )
        dirty = True
        fully_done = self._apply_delivery_outcome(
          inc,
          kind=kind,
          now=now,
          succeeded=succeeded,
          failed=failed,
          err_msg=err_msg,
          fatal_config=fatal_cfg,
        )
        if succeeded:
          delivered += 1
        if (
          kind in {"recovery", "delayed_resolved"} or inc.state == "resolved"
        ) and (fully_done or not inc.pending_delivery):
          self._incidents.pop(key, None)

      if dirty:
        await asyncio.to_thread(
          self._save_sync, self._state_path(cfg), self._incidents
        )
      return delivered

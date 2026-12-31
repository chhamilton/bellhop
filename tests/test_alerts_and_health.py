"""Tests for admin anomaly email alerts, upstream health checks, & `/admin`."""

from __future__ import annotations

import asyncio
import json
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from aiohttp import web

from bellhop.common.accounts import UserAccount, hash_web_password
from bellhop.common.api_contracts import (
  AdminHealthCheckResponseDict,
  AdminStatusResponseDict,
  AdminUpstreamHealthDict,
  validate_typed_dict_payload,
)
from bellhop.common.http_utils import start_site
from bellhop.common.ipc import build_last_run_record
from bellhop.common.mailer import (
  MailerConfigError,
  MailerError,
  SentEmailResult,
  SmtpConfig,
  build_email_message,
)
from bellhop.config import AppConfig, ConfigManager, load_config
from bellhop.config.model import (
  AlertsConfig,
  HealthCheckConfig,
  LineupConfig,
  OutputConfig,
  ScheduleConfig,
  SchedulesDirectConfig,
  ServeConfig,
  ServeWebConfig,
  ServeXtreamConfig,
  StateConfig,
  XtreamConfig,
)
from bellhop.epg.sd_client import (
  SchedulesDirectApiError,
  SchedulesDirectSession,
)
from bellhop.scheduler import (
  EXIT_PIPELINE_LOCK_BUSY,
  AlertManager,
  PipelineScheduler,
  SdProbeResult,
  UpstreamHealthMonitor,
  XtreamAccountProbeResult,
  parse_expiry_epoch,
)
from bellhop.serve import UnifiedServeServer


def new_test_session() -> aiohttp.ClientSession:
  return aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True))


@dataclass
class _SentMsg:
  to_address: str
  subject: str
  text_body: str
  html_body: str | None


class _FakeMailer:
  """In-memory `EmailSenderProtocol` with per-recipient failure injection."""

  def __init__(
    self,
    *,
    fail_error: str | None = None,
    fail_recipients: dict[str, Exception] | None = None,
  ) -> None:
    self.sent: list[_SentMsg] = []
    self.fail_error: str | None = fail_error
    self.fail_recipients: dict[str, Exception] = dict(fail_recipients or {})
    self.attempts: int = 0

  async def send(
    self,
    *,
    to_address: str,
    subject: str,
    text_body: str,
    html_body: str | None = None,
  ) -> SentEmailResult:
    self.attempts += 1
    # Validate RFC-compliant headers (catches CR/LF/NUL subject regressions).
    build_email_message(
      from_address="noreply@example.com",
      to_address=to_address,
      subject=subject,
      text_body=text_body,
      html_body=html_body,
    )
    if to_address in self.fail_recipients:
      raise self.fail_recipients[to_address]
    if self.fail_error is not None:
      raise MailerError(self.fail_error)
    self.sent.append(
      _SentMsg(
        to_address=to_address,
        subject=subject,
        text_body=text_body,
        html_body=html_body,
      )
    )
    return SentEmailResult(
      message_id=f"<msg-{self.attempts}@test.local>",
      from_header="Bellhop <noreply@example.com>",
      to_address=to_address,
      subject=subject,
      smtp_host="smtp.test.local",
      smtp_port=587,
      tls_mode="starttls",
    )


def _make_accounts() -> tuple[UserAccount, UserAccount]:
  pw_hash = hash_web_password("secret-pw")
  admin = UserAccount(
    account_id="admin",
    email="admin@example.com",
    web_password_hash=pw_hash,
    xtream_username="xtadmin1",
    xtream_password="xtadmin_secret_pw",
    upstream_username="up_admin",
    upstream_password="up_admin_secret_pw",
    pipeline=True,
  )
  viewer = UserAccount(
    account_id="viewer",
    email="viewer@example.com",
    web_password_hash=pw_hash,
    xtream_username="xtview01",
    xtream_password="xtview_secret_pw",
    upstream_username="up_viewer",
    upstream_password="up_viewer_secret_pw",
    pipeline=False,
  )
  return admin, viewer


def _make_config(
  tmp_path: Path,
  *,
  server_url: str = "http://provider.example:8080",
  sd_creds: bool = False,
  alerts: AlertsConfig | None = None,
  timezone_name: str | None = "UTC",
  public_base_urls: list[str] | None = None,
  email_password: str = "smtp_app_secret_pw",
) -> AppConfig:
  admin, viewer = _make_accounts()
  sd_cfg = (
    SchedulesDirectConfig(username="sd_user", password="sd_secret_pw")
    if sd_creds
    else SchedulesDirectConfig()
  )
  lu = LineupConfig(
    key="default",
    label="Test Lineup",
    lineup_id="CAN-0001-X",
    schedules_direct=sd_cfg,
  )
  return AppConfig(
    project_root=tmp_path,
    cache_dir=tmp_path / "cache",
    accounts=(admin, viewer),
    xtream=XtreamConfig(name="TestIPTV", server_url=server_url),
    lineup=lu,
    lineups={"default": lu},
    default_lineup="default",
    state=StateConfig(
      state_dir=tmp_path / "state",
      mapping_path=tmp_path / "state" / "channel_mapping.json",
    ),
    output=OutputConfig(
      report_path=tmp_path / "output" / "report.json",
      xtream_dir=tmp_path / "output" / "xtream",
    ),
    serve=ServeConfig(
      host="127.0.0.1",
      port=0,
      web=ServeWebConfig(
        enabled=True,
        public_base_urls=(
          ["https://tv.example.com"]
          if public_base_urls is None
          else public_base_urls
        ),
      ),
      xtream=ServeXtreamConfig(enabled=True),
    ),
    schedule=ScheduleConfig(enabled=True, time="04:00", timezone=timezone_name),
    alerts=alerts or AlertsConfig(),
    email=SmtpConfig(
      enabled=True,
      username="noreply@example.com",
      password=email_password,
    ),
  )


def test_alerts_config_parsing_and_strict_validation(tmp_path: Path) -> None:
  """Verify `alerts:` config parsing, defaults, `to_dict`, and validation."""
  creds_file = tmp_path / "credentials.yaml"
  creds_file.write_text(
    "accounts:\n"
    "  ops:\n"
    "    email: ops@example.com\n"
    f'    web_password_hash: "{hash_web_password("secret")}"\n'
    "    xtream_username: xtops001\n"
    "    xtream_password: xtopspw1\n"
    "    upstream_username: upops\n"
    "    upstream_password: uppw\n"
    "    pipeline: true\n",
    encoding="utf-8",
  )

  cfg_file = tmp_path / "config.yaml"
  cfg_file.write_text(
    "strict: true\n"
    "credentials_file: credentials.yaml\n"
    "alerts:\n"
    "  enabled: true\n"
    "  recipients: ['ops@example.com', 'oncall@example.com', 'ops@example.com']\n"
    "  notify_on_recovery: false\n"
    "  repeat_interval_hours: 12\n"
    "  expiry_warning_days: [1, 14, 3, 1]\n"
    "  epg_consecutive_failures: 3\n"
    "  health_check:\n"
    "    enabled: true\n"
    "    interval_minutes: 30\n"
    "    confirm_delay_sec: 45\n",
    encoding="utf-8",
  )
  loaded = load_config(cfg_file, persist_credential_updates=False)
  assert loaded.alerts.enabled is True
  assert loaded.alerts.recipients == ("ops@example.com", "oncall@example.com")
  assert loaded.alerts.notify_on_recovery is False
  assert loaded.alerts.repeat_interval_hours == 12.0
  assert loaded.alerts.expiry_warning_days == (14, 3, 1)
  assert loaded.alerts.epg_consecutive_failures == 3
  assert loaded.alerts.health_check.enabled is True
  assert loaded.alerts.health_check.interval_minutes == 30.0
  assert loaded.alerts.health_check.confirm_delay_sec == 45.0
  dumped = loaded.to_dict()
  assert dumped["alerts"]["health_check"]["interval_minutes"] == 30.0
  assert dumped["alerts"]["expiry_warning_days"] == [14, 3, 1]

  # Empty `expiry_warning_days: []` cleanly disables expiry warnings.
  empty_exp = tmp_path / "empty_exp.yaml"
  empty_exp.write_text(
    "credentials_file: credentials.yaml\nalerts:\n  expiry_warning_days: []\n",
    encoding="utf-8",
  )
  assert (
    load_config(
      empty_exp, persist_credential_updates=False
    ).alerts.expiry_warning_days
    == ()
  )

  bad_cases = [
    ("strict: true\nalerts:\n  bogus_option: 1\n", "alerts.bogus_option"),
    ("alerts: 'bad'\n", "`alerts` section"),
    ("alerts:\n  enabled: 'yes'\n", "alerts.enabled"),
    ("alerts:\n  recipients: 'ops@example.com'\n", "alerts.recipients"),
    ("alerts:\n  recipients: ['']\n", "alerts.recipients"),
    ("alerts:\n  repeat_interval_hours: true\n", "repeat_interval_hours"),
    ("alerts:\n  repeat_interval_hours: 0.5\n", "repeat_interval_hours"),
    ("alerts:\n  expiry_warning_days: '7'\n", "expiry_warning_days"),
    ("alerts:\n  expiry_warning_days: [0]\n", "expiry_warning_days"),
    ("alerts:\n  health_check: 'bad'\n", "alerts.health_check"),
    ("alerts:\n  health_check:\n    enabled: 1\n", "health_check.enabled"),
    ("alerts:\n  health_check:\n    interval_minutes: 0\n", "interval_minutes"),
    (
      "alerts:\n  health_check:\n    interval_minutes: 2000\n",
      "interval_minutes",
    ),
    (
      "alerts:\n  health_check:\n    confirm_delay_sec: -1\n",
      "confirm_delay_sec",
    ),
    (
      "alerts:\n  health_check:\n    confirm_delay_sec: 9999\n",
      "confirm_delay_sec",
    ),
  ]
  for idx, (snippet, match) in enumerate(bad_cases):
    p = tmp_path / f"bad_{idx}.yaml"
    p.write_text(
      f"credentials_file: credentials.yaml\n{snippet}", encoding="utf-8"
    )
    with pytest.raises(ValueError, match=match):
      load_config(p, persist_credential_updates=False)


async def test_alert_manager_dedup_cooldown_redaction_and_recovery(
  tmp_path: Path,
) -> None:
  """Verify admin targeting, dedup, redaction, CR/LF sanitization & recovery."""
  now = [1_700_000_000.0]
  cfg = _make_config(
    tmp_path,
    alerts=AlertsConfig(repeat_interval_hours=24.0, notify_on_recovery=True),
    timezone_name="America/New_York",
  )
  mgr = ConfigManager(None, initial_config=cfg)
  mailer = _FakeMailer()
  am = AlertManager(mgr, email_sender=mailer, clock=lambda: now[0])

  # Unalerted resolution sends nothing.
  assert (
    await am.resolve_incident(key="pipeline:scheduled_sync", title="Synced")
    is False
  )
  assert mailer.sent == []

  # First report sends to admin only, redacts ALL account/SMTP secrets, and
  # sanitizes CR/LF from subject/title.
  sent1 = await am.report_incident(
    key="pipeline:scheduled_sync",
    category="pipeline",
    title="Scheduled sync\r\nfailed",
    detail=(
      "Failed with up_admin_secret_pw, up_viewer_secret_pw, and "
      "smtp_app_secret_pw"
    ),
  )
  assert sent1 is True
  assert len(mailer.sent) == 1
  assert mailer.sent[0].to_address == "admin@example.com"
  assert "[ALERT]" in mailer.sent[0].subject
  assert "\n" not in mailer.sent[0].subject
  assert "up_admin_secret_pw" not in mailer.sent[0].text_body
  assert "up_viewer_secret_pw" not in mailer.sent[0].text_body
  assert "smtp_app_secret_pw" not in mailer.sent[0].text_body
  assert "https://tv.example.com/admin" in mailer.sent[0].text_body
  assert "EST" in mailer.sent[0].text_body or "EDT" in mailer.sent[0].text_body

  # State file is owner-only (0600).
  state_path = cfg.alert_state_path()
  assert state_path.is_file()
  assert stat.S_IMODE(state_path.stat().st_mode) == 0o600

  # Cold-start AlertManager reads persisted state synchronously on snapshot().
  am_cold = AlertManager(mgr, email_sender=mailer, clock=lambda: now[0])
  assert am_cold.is_incident_active("pipeline:scheduled_sync") is True
  assert len(am_cold.active_incidents_snapshot()) == 1

  # Duplicate within 24h is suppressed.
  now[0] += 3600.0
  assert (
    await am.report_incident(
      key="pipeline:scheduled_sync",
      category="pipeline",
      title="Scheduled sync failed",
      detail="Still failing",
    )
    is False
  )
  assert len(mailer.sent) == 1

  # After 24h cooldown, one reminder is sent.
  now[0] += 24.0 * 3600.0
  assert (
    await am.report_incident(
      key="pipeline:scheduled_sync",
      category="pipeline",
      title="Scheduled sync failed",
      detail="Still failing next day",
    )
    is True
  )
  assert len(mailer.sent) == 2

  # Threshold escalation fires immediately even inside repeat window.
  assert (
    await am.report_incident(
      key="upstream:xtream_account:admin:expiry",
      category="upstream",
      severity="warning",
      title="Expires in 7 days",
      detail="7d left",
      threshold_tag="7d",
    )
    is True
  )
  now[0] += 1800.0
  assert (
    await am.report_incident(
      key="upstream:xtream_account:admin:expiry",
      category="upstream",
      severity="warning",
      title="Expires in 3 days",
      detail="3d left",
      threshold_tag="3d",
    )
    is True
  )
  assert len(mailer.sent) == 4
  assert "[WARNING]" in mailer.sent[-1].subject

  # Resolution sends [RESOLVED] and prunes state.
  now[0] += 600.0
  assert (
    await am.resolve_incident(
      key="pipeline:scheduled_sync",
      title="Pipeline sync recovered",
      detail="Sync succeeded.",
    )
    is True
  )
  assert "[RESOLVED]" in mailer.sent[-1].subject
  assert not am.is_incident_active("pipeline:scheduled_sync")

  # With notify_on_recovery=False, resolving an alerted incident sends nothing.
  cfg.alerts.notify_on_recovery = False
  assert (
    await am.resolve_incident(
      key="upstream:xtream_account:admin:expiry",
      title="Renewed",
    )
    is False
  )
  assert len(mailer.sent) == 5
  assert not am.is_incident_active("upstream:xtream_account:admin:expiry")


async def test_alert_manager_queues_during_dns_outage_and_partial_failures(
  tmp_path: Path,
) -> None:
  """Verify DNS retry persistence, repeated resolve safety & partial recips."""
  now = [1_700_000_000.0]
  cfg = _make_config(
    tmp_path,
    alerts=AlertsConfig(recipients=("a@example.com", "b@example.com")),
    public_base_urls=[],
  )
  mgr = ConfigManager(None, initial_config=cfg)

  # Outage 1: SMTP fails with leaked email password -> redacted in state file.
  broken_mailer = _FakeMailer(fail_error="DNS error using smtp_app_secret_pw")
  am1 = AlertManager(mgr, email_sender=broken_mailer, clock=lambda: now[0])
  assert (
    await am1.report_incident(
      key="pipeline:scheduled_sync",
      category="pipeline",
      title="Scheduled pipeline sync failed",
      detail="DNS lookup timed out",
    )
    is False
  )
  assert am1.has_pending_deliveries() is True
  raw_state = cfg.alert_state_path().read_text(encoding="utf-8")
  assert "smtp_app_secret_pw" not in raw_state

  # Outage 2: transient outage resolves TWICE while SMTP is still down ->
  # second resolve must NOT drop the queued delayed_resolved notice.
  await am1.report_incident(
    key="upstream:schedules_direct",
    category="upstream",
    title="Schedules Direct unreachable",
    detail="DNS error",
  )
  now[0] += 3600.0
  await am1.resolve_incident(
    key="upstream:schedules_direct",
    title="Schedules Direct online",
    detail="Online again",
  )
  now[0] += 300.0
  await am1.resolve_incident(
    key="upstream:schedules_direct",
    title="Schedules Direct online",
    detail="Still online",
  )
  # Resolved-pending items must not masquerade as active alerting incidents.
  active_keys = [r["key"] for r in am1.active_incidents_snapshot()]
  assert active_keys == ["pipeline:scheduled_sync"]

  # Partial recipient recovery: a@ succeeds, b@ still fails -> flush retries
  # ONLY b@ once SMTP fully recovers (a@ is never spammed twice).
  now[0] += 600.0
  partial_mailer = _FakeMailer(
    fail_recipients={"b@example.com": MailerError("temp 451")}
  )
  am2 = AlertManager(mgr, email_sender=partial_mailer, clock=lambda: now[0])
  flushed_partial = await am2.flush_pending()
  assert flushed_partial == 2
  assert [m.to_address for m in partial_mailer.sent] == [
    "a@example.com",
    "a@example.com",
  ]
  assert am2.has_pending_deliveries() is True

  # b@ recovers -> only b@ receives the two pending messages.
  partial_mailer.fail_recipients.clear()
  now[0] += 600.0
  flushed_rest = await am2.flush_pending()
  assert flushed_rest == 2
  assert am2.has_pending_deliveries() is False
  b_msgs = [m for m in partial_mailer.sent if m.to_address == "b@example.com"]
  assert len(b_msgs) == 2
  assert any("DELAYED" in m.subject and "RESOLVED" in m.subject for m in b_msgs)
  assert all("Delivery was delayed" in m.text_body for m in b_msgs)
  assert am2.is_incident_active("pipeline:scheduled_sync")
  assert not am2.is_incident_active("upstream:schedules_direct")

  # Permanent MailerConfigError is dropped immediately (not retried forever).
  cfg_err_mailer = _FakeMailer(
    fail_recipients={
      "a@example.com": MailerConfigError("invalid from"),
      "b@example.com": MailerConfigError("invalid from"),
    }
  )
  am3 = AlertManager(mgr, email_sender=cfg_err_mailer, clock=lambda: now[0])
  await am3.report_incident(
    key="epg:refresh",
    category="epg",
    title="EPG failed",
    detail="err",
  )
  assert am3.has_pending_deliveries() is False

  # Incident recorded while SMTP disabled is sent once SMTP becomes enabled.
  sender_box: list[_FakeMailer | None] = [None]
  am4 = AlertManager(
    mgr,
    state_path=tmp_path / "cache" / "late_smtp.json",
    email_sender_provider=lambda: sender_box[0],
    clock=lambda: now[0],
  )
  assert (
    await am4.report_incident(
      key="epg:refresh", category="epg", title="EPG down", detail="err"
    )
    is False
  )
  assert am4.is_incident_active("epg:refresh")
  late_mailer = _FakeMailer()
  sender_box[0] = late_mailer
  assert (
    await am4.report_incident(
      key="epg:refresh", category="epg", title="EPG down", detail="err"
    )
    is True
  )
  assert len(late_mailer.sent) == 2


async def test_health_monitor_confirmation_collapsing_expiry_and_loop(
  tmp_path: Path,
) -> None:
  """Verify blip filtering, host collapsing, expiry, pruning & disabled loop."""
  now = [1_700_000_000.0]
  cfg = _make_config(
    tmp_path,
    sd_creds=True,
    alerts=AlertsConfig(
      expiry_warning_days=(7, 3, 1),
      health_check=HealthCheckConfig(
        enabled=True, interval_minutes=60.0, confirm_delay_sec=0.01
      ),
    ),
  )
  mgr = ConfigManager(None, initial_config=cfg)
  mailer = _FakeMailer()
  am = AlertManager(mgr, email_sender=mailer, clock=lambda: now[0])

  # Phase 1: Transient host blip (both fail initially, rep succeeds on confirm
  # -> reused without double-probing rep, 0 emails).
  probe_seq: list[str] = []
  host_down_first = [True]

  async def _xt_blip(
    _server_url: str, acct: UserAccount
  ) -> XtreamAccountProbeResult:
    probe_seq.append(acct.account_id)
    if host_down_first[0]:
      if len(probe_seq) >= 2:
        host_down_first[0] = False
      return XtreamAccountProbeResult(
        account_id=acct.account_id, reachable=False, error="timeout"
      )
    return XtreamAccountProbeResult(
      account_id=acct.account_id,
      reachable=True,
      status="Active",
      exp_date=str(int(now[0] + 60 * 86400)),
    )

  async def _sd_ok(_cur: AppConfig) -> SdProbeResult:
    return SdProbeResult(
      configured=True,
      reachable=True,
      online=True,
      system_status="Online",
      account_expires="2027-06-01T00:00:00Z",
      lineup_count=2,
    )

  mon = UpstreamHealthMonitor(
    mgr,
    am,
    xtream_probe=_xt_blip,
    sd_probe=_sd_ok,
    clock=lambda: now[0],
    startup_delay_sec=0.0,
  )
  snap1 = await mon.run_check_now(trigger="scheduled", allow_confirm_delay=True)
  assert mailer.sent == []
  assert len(snap1["services"]) == 2
  assert all(s["status"] == "ok" for s in snap1["services"])
  # Initial (admin, viewer) + confirm rep (admin) + remaining (viewer) = 4.
  assert probe_seq == ["admin", "viewer", "admin", "viewer"]

  # Phase 2: Full Xtream host outage with probe exception leaking viewer secret
  # -> collapsed to 1 host alert, secret redacted in email & snapshot.
  async def _xt_crash(
    _server_url: str, _acct: UserAccount
  ) -> XtreamAccountProbeResult:
    raise RuntimeError("boom up_viewer_secret_pw")

  mon._xtream_probe = _xt_crash
  snap2 = await mon.run_check_now(trigger="scheduled", allow_confirm_delay=True)
  assert len(mailer.sent) == 1
  assert "TestIPTV unreachable" in mailer.sent[0].subject
  assert "up_viewer_secret_pw" not in mailer.sent[0].text_body
  xt_svc = next(s for s in snap2["services"] if s["kind"] == "xtream")
  assert xt_svc["status"] == "error"
  assert "up_viewer_secret_pw" not in xt_svc["detail"]

  # Phase 3: Host recovers; admin expires in 2.5d (warning), viewer expired
  # (error) -> host [RESOLVED] + admin 3d warning + viewer expired error.
  async def _xt_expiry_states(
    _server_url: str, acct: UserAccount
  ) -> XtreamAccountProbeResult:
    exp = (
      str(int(now[0] + 2.5 * 86400))
      if acct.account_id == "admin"
      else str(int(now[0] - 86400))
    )
    return XtreamAccountProbeResult(
      account_id=acct.account_id,
      reachable=True,
      status="Active",
      exp_date=exp,
    )

  mon._xtream_probe = _xt_expiry_states
  snap3 = await mon.run_check_now(trigger="scheduled", allow_confirm_delay=True)
  xt_svc3 = next(s for s in snap3["services"] if s["kind"] == "xtream")
  assert xt_svc3["status"] == "error"
  assert any("expires in 3 days" in m.subject for m in mailer.sent)
  assert any("subscription expired" in m.subject for m in mailer.sent)

  # Phase 4: Admin transitions from Active (with 3d expiry warning) to Expired
  # -> clears stale expiry warning and alerts status=Expired; SD goes Offline.
  async def _xt_expired_status(
    _server_url: str, acct: UserAccount
  ) -> XtreamAccountProbeResult:
    return XtreamAccountProbeResult(
      account_id=acct.account_id,
      reachable=True,
      status="Expired" if acct.account_id == "admin" else "Active",
      exp_date=str(int(now[0] + 90 * 86400)),
    )

  async def _sd_offline(_cur: AppConfig) -> SdProbeResult:
    return SdProbeResult(
      configured=True,
      reachable=True,
      online=False,
      system_status="Offline",
      system_message="Maintenance outage",
    )

  mon._xtream_probe = _xt_expired_status
  mon._sd_probe = _sd_offline
  snap4 = await mon.run_check_now(trigger="scheduled", allow_confirm_delay=True)
  assert not am.is_incident_active("upstream:xtream_account:admin:expiry")
  assert am.is_incident_active("upstream:xtream_account:admin:status")
  sd_svc4 = next(
    s for s in snap4["services"] if s["kind"] == "schedules_direct"
  )
  assert sd_svc4["status"] == "error"

  # Phase 5: Stop during confirm_delay_sec aborts without sending false alerts.
  cfg.alerts.health_check.confirm_delay_sec = 60.0
  mailer.sent.clear()

  async def _sd_down_new(_cur: AppConfig) -> SdProbeResult:
    return SdProbeResult(
      configured=True, reachable=False, error="shutdown test"
    )

  await am.resolve_incident(key="upstream:schedules_direct", title="ok")
  mailer.sent.clear()
  mon._sd_probe = _sd_down_new
  task = asyncio.create_task(
    mon.run_check_now(trigger="scheduled", allow_confirm_delay=True)
  )
  await asyncio.sleep(0.05)
  mon._stop_event.set()
  await task
  assert mailer.sent == []

  # Phase 6: health_check.enabled=False sleeps pending_retry_sec (no 1s loop).
  cfg.alerts.health_check.enabled = False
  sleeps: list[float] = []

  class _SpyMonitor(UpstreamHealthMonitor):
    async def _sleep_or_stop(self, delay_sec: float) -> bool:
      sleeps.append(delay_sec)
      return len(sleeps) >= 2

  spy_mon = _SpyMonitor(
    mgr,
    am,
    clock=lambda: now[0],
    startup_delay_sec=0.0,
    pending_retry_sec=600.0,
  )
  await spy_mon._run_loop()
  assert sleeps[1] == 600.0

  # Phase 7: partial account unreachable, SD redaction, & enabled loop.
  cfg.alerts.health_check.enabled = True
  cfg.alerts.health_check.interval_minutes = 60.0
  cfg.alerts.health_check.confirm_delay_sec = 0.0
  mailer.sent.clear()

  async def _xt_partial(
    _url: str, acct: UserAccount
  ) -> XtreamAccountProbeResult:
    if acct.account_id == "viewer":
      return XtreamAccountProbeResult(
        account_id=acct.account_id,
        reachable=False,
        error="HTTP 502 bad gateway",
      )
    return XtreamAccountProbeResult(
      account_id=acct.account_id,
      reachable=True,
      status="Active",
      exp_date=None,
    )

  async def _sd_boom(_cfg: AppConfig) -> SdProbeResult:
    raise RuntimeError("sd failed with sd_secret_pw")

  loop_sleeps: list[float] = []
  loop_calls = [0]

  class _EnabledLoopMonitor(UpstreamHealthMonitor):
    async def _sleep_or_stop(self, delay_sec: float) -> bool:
      loop_sleeps.append(delay_sec)
      if len(loop_sleeps) == 2:
        # Shrink interval_minutes to test next_check_at clamping.
        cfg.alerts.health_check.interval_minutes = 10.0
        now[0] += 100.0
      elif len(loop_sleeps) == 3:
        now[0] += 700.0
      elif len(loop_sleeps) >= 4:
        return True
      return False

    async def run_check_now(
      self, *, trigger: str = "scheduled", allow_confirm_delay: bool = True
    ) -> AdminUpstreamHealthDict:
      loop_calls[0] += 1
      if loop_calls[0] == 1:
        return await super().run_check_now(
          trigger=trigger, allow_confirm_delay=allow_confirm_delay
        )
      raise RuntimeError("unexpected cycle failure")

  loop_mon = _EnabledLoopMonitor(
    mgr,
    am,
    xtream_probe=_xt_partial,
    sd_probe=_sd_boom,
    clock=lambda: now[0],
    startup_delay_sec=0.0,
    pending_retry_sec=300.0,
  )
  await loop_mon._run_loop()
  assert loop_calls[0] == 2
  assert loop_sleeps[1] == 3600.0
  # After shrinking interval to 10m (600s), wait_sec clamps to 600s.
  assert loop_sleeps[2] == 600.0
  # Unexpected cycle exception backs off to 300s.
  assert loop_sleeps[3] == 300.0
  snap_p7 = loop_mon.snapshot(cfg=cfg)
  xt_p7 = next(s for s in snap_p7["services"] if s["kind"] == "xtream")
  sd_p7 = next(
    s for s in snap_p7["services"] if s["kind"] == "schedules_direct"
  )
  assert xt_p7["status"] == "error"
  assert "viewer: unreachable" in xt_p7["detail"]
  assert sd_p7["status"] == "error"
  assert "sd_secret_pw" not in sd_p7["detail"]

  assert parse_expiry_epoch("0") is None
  assert parse_expiry_epoch("2026-12-31") is not None
  assert parse_expiry_epoch("not-a-date") is None


async def test_sd_client_fetch_status_endpoint(tmp_path: Path) -> None:
  """Verify `SchedulesDirectSession.fetch_status` parses list/dict & errors."""
  mode = ["list"]

  async def _handle_token(_request: web.Request) -> web.Response:
    return web.json_response({"code": 0, "token": "sd-tok-123"})

  async def _handle_status(request: web.Request) -> web.Response:
    assert request.headers.get("token") == "sd-tok-123"
    if mode[0] == "list":
      return web.json_response(
        {
          "account": {"expires": "2027-05-01T00:00:00Z"},
          "lineups": [{"lineup": "CAN-1"}, {"lineup": "USA-1"}],
          "systemStatus": [{"status": "Online", "message": "All systems OK"}],
        }
      )
    if mode[0] == "dict_blank":
      return web.json_response(
        {"systemStatus": {"status": "   ", "message": ""}}
      )
    return web.json_response(["not", "an", "object"])

  app = web.Application()
  app.router.add_post("/20141201/token", _handle_token)
  app.router.add_get("/20141201/status", _handle_status)
  runner, port = await start_site(app, host="127.0.0.1", port=0)
  try:
    sess = SchedulesDirectSession(
      username="u",
      password="p",
      base_url=f"http://127.0.0.1:{port}/20141201",
      token_cache_path=tmp_path / "sd_token.json",
    )
    async with aiohttp.ClientSession() as client:
      snap = await sess.fetch_status(client)
      assert snap.online is True
      assert snap.system_status == "Online"
      assert snap.account_expires == "2027-05-01T00:00:00Z"
      assert snap.lineup_count == 2

      mode[0] = "dict_blank"
      snap2 = await sess.fetch_status(client)
      assert snap2.online is False
      assert snap2.system_status == "Unknown"

      mode[0] = "bad_json_shape"
      with pytest.raises(SchedulesDirectApiError, match="non-object"):
        await sess.fetch_status(client)
  finally:
    await runner.cleanup()


async def test_serve_wiring_rate_limiting_sync_hooks_and_admin_endpoint(
  tmp_path: Path,
) -> None:
  """Verify `UnifiedServeServer` hooks, rate-limited probes, & HTTP routes."""
  xt_hits: list[str] = []
  sd_hits: list[str] = []
  xt_fail_mode = [False]

  async def _handle_player_api(request: web.Request) -> web.Response:
    user = request.query.get("username", "")
    xt_hits.append(user)
    if xt_fail_mode[0]:
      return web.Response(status=503, text="upstream down")
    return web.json_response(
      {
        "user_info": {
          "username": user,
          "auth": 1,
          "status": "Active",
          "exp_date": "1893456000",
          "is_trial": "0",
          "active_cons": "0",
          "max_connections": "1",
          "allowed_output_formats": ["ts", "m3u8"],
        }
      }
    )

  async def _handle_sd_token(_request: web.Request) -> web.Response:
    return web.json_response({"code": 0, "token": "tok-1"})

  async def _handle_sd_status(_request: web.Request) -> web.Response:
    sd_hits.append("status")
    return web.json_response(
      {
        "account": {"expires": "2028-01-01T00:00:00Z"},
        "lineups": [{"lineup": "CAN-0001-X"}],
        "systemStatus": [{"status": "Online", "message": "OK"}],
      }
    )

  mock_up = web.Application()
  mock_up.router.add_get("/player_api.php", _handle_player_api)
  mock_up.router.add_post("/20141201/token", _handle_sd_token)
  mock_up.router.add_get("/20141201/status", _handle_sd_status)
  up_runner, up_port = await start_site(mock_up, host="127.0.0.1", port=0)

  mailer = _FakeMailer()
  cfg = _make_config(
    tmp_path,
    server_url=f"http://127.0.0.1:{up_port}",
    sd_creds=True,
    alerts=AlertsConfig(
      health_check=HealthCheckConfig(
        enabled=True, interval_minutes=60.0, confirm_delay_sec=0.0
      )
    ),
  )
  (tmp_path / "output" / "xtream").mkdir(parents=True, exist_ok=True)
  (tmp_path / "state").mkdir(parents=True, exist_ok=True)

  srv = UnifiedServeServer.from_config(
    cfg,
    email_sender=mailer,
    sd_base_url=f"http://127.0.0.1:{up_port}/20141201",
  )
  assert srv.health_monitor is not None
  assert srv.alert_manager is not None
  assert srv.scheduler is not None
  assert srv.web_app is not None
  srv.health_monitor._startup_delay_sec = 3600.0

  await srv.start()
  base_url = f"http://127.0.0.1:{srv.bound_port}"
  try:
    # 1. Verify `/api/admin/health-check` auth + CSRF + cooldown + contract.
    async with (
      new_test_session() as anon,
      anon.post(f"{base_url}/api/admin/health-check", json={}) as r,
    ):
      assert r.status == 401

    async with new_test_session() as viewer:
      async with viewer.post(
        f"{base_url}/api/auth/login",
        json={"email": "viewer@example.com", "password": "secret-pw"},
      ) as r_login:
        assert r_login.status == 200
      async with viewer.post(
        f"{base_url}/api/admin/health-check", json={}
      ) as r:
        assert r.status == 403

    async with new_test_session() as admin:
      async with admin.post(
        f"{base_url}/api/auth/login",
        json={"email": "admin@example.com", "password": "secret-pw"},
      ) as r_login:
        assert r_login.status == 200
      async with admin.post(
        f"{base_url}/api/admin/health-check", data="x"
      ) as r_bad:
        assert r_bad.status == 415

      async with admin.post(
        f"{base_url}/api/admin/health-check", json={}
      ) as r_ok:
        assert r_ok.status == 200
        hc_payload: dict[str, Any] = await r_ok.json()
        validate_typed_dict_payload(hc_payload, AdminHealthCheckResponseDict)
        assert hc_payload["ok"] is True
        assert len(hc_payload["upstream_health"]["services"]) == 2
        assert all(
          s["status"] == "ok" for s in hc_payload["upstream_health"]["services"]
        )
        assert set(xt_hits) == {"up_admin", "up_viewer"}
        assert len(sd_hits) == 1
        assert mailer.sent == []

      # Immediate repeat hits 10s cooldown (429 Too Many Requests).
      async with admin.post(
        f"{base_url}/api/admin/health-check", json={}
      ) as r_429:
        assert r_429.status == 429

      # Clear cooldown for next test step.
      srv.web_app._last_admin_health_check_at.clear()

      async with admin.get(f"{base_url}/api/admin/status") as r_st:
        assert r_st.status == 200
        st_payload: dict[str, Any] = await r_st.json()
        validate_typed_dict_payload(st_payload, AdminStatusResponseDict)
        assert len(st_payload["upstream_health"]["services"]) == 2

      # Even when upstream Xtream fails, `/health` remains 200 OK.
      xt_fail_mode[0] = True
      async with admin.post(
        f"{base_url}/api/admin/health-check", json={}
      ) as r_down:
        assert r_down.status == 200
        down_payload = await r_down.json()
        assert len(down_payload["upstream_health"]["active_alerts"]) == 1
        assert len(mailer.sent) == 1

      async with admin.get(f"{base_url}/health") as r_liveness:
        assert r_liveness.status == 200
        assert (await r_liveness.json())["status"] == "ok"

    # 2. PipelineScheduler outcome hook: rescan_failed must NOT clear
    #    pipeline:scheduled_sync; manual/lock_busy must NOT alert.
    mailer.sent.clear()
    last_path = cfg.last_run_path()
    last_path.write_text(
      json.dumps(
        build_last_run_record(
          status="error",
          trigger="scheduled",
          started_at="2026-12-30T09:00:00Z",
          finished_at="2026-12-30T09:00:15Z",
          duration_sec=15.0,
          error="XtreamError: DNS resolution failed",
        )
      ),
      encoding="utf-8",
    )
    sched: PipelineScheduler = srv.scheduler
    await sched._notify_sync_outcome(cfg, trigger="manual", rc=1, err_tail="x")
    await sched._notify_sync_outcome(
      cfg, trigger="scheduled", rc=EXIT_PIPELINE_LOCK_BUSY, err_tail="busy"
    )
    assert mailer.sent == []

    await sched._notify_sync_outcome(
      cfg, trigger="scheduled", rc=1, err_tail="stderr"
    )
    assert len(mailer.sent) == 1
    assert "Scheduled pipeline sync failed" in mailer.sent[0].subject
    assert "DNS resolution failed" in mailer.sent[0].text_body

    # rescan_failed success must NOT clear a broken scheduled sync alert.
    await sched._notify_sync_outcome(
      cfg, trigger="rescan_failed", rc=0, err_tail=""
    )
    assert len(mailer.sent) == 1
    assert srv.alert_manager.is_incident_active("pipeline:scheduled_sync")

    # Full sync success resolves cleanly.
    await sched._notify_sync_outcome(
      cfg, trigger="scheduled", rc=0, err_tail=""
    )
    assert len(mailer.sent) == 2
    assert "[RESOLVED]" in mailer.sent[1].subject
    await sched._notify_sync_outcome(
      cfg, trigger="scheduled", rc=0, err_tail=""
    )
    assert len(mailer.sent) == 2

    # 3. EPG refresh outcome hook: alerts on 2nd failure or low coverage (<6h).
    assert srv.epg_refresher is not None
    epg_cb = srv.epg_refresher._on_refresh_outcome
    assert epg_cb is not None
    mailer.sent.clear()
    epg_st = srv.epg_refresher.status_dict()
    await epg_cb(False, "SD timeout #1", 1, epg_st)
    assert mailer.sent == []
    await epg_cb(False, "SD timeout #2", 2, epg_st)
    assert len(mailer.sent) == 1
    assert "EPG guide refresh failing" in mailer.sent[0].subject
    await epg_cb(True, None, 0, epg_st)
    assert len(mailer.sent) == 2
    assert "[RESOLVED]" in mailer.sent[1].subject

    # Low coverage (< 6h remaining) alerts immediately on 1st failure.
    low_cov_st = epg_st.copy()
    low_cov_st["max_stop_timestamp"] = int(
      srv.epg_refresher.current_epoch() + 3600
    )
    await epg_cb(False, "SD error", 1, low_cov_st)
    assert len(mailer.sent) == 3
    assert "under 6h" in mailer.sent[2].text_body

    # 4. Verify per-host pacing recorded timestamps for upstream hosts.
    assert srv._tuner_usage is not None
    assert len(srv._tuner_usage._host_last_finished_at) >= 1
  finally:
    await srv.stop()
    await up_runner.cleanup()

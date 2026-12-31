"""Typed configuration dataclasses for Bellhop's file-based settings model."""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from bellhop.common.accounts import (
  UserAccount,
  normalize_upstream_host_key,
  select_pipeline_accounts,
  validate_accounts_collection,
)
from bellhop.common.export_bundle import LineupBundleSpec
from bellhop.common.http_utils import DEFAULT_TRUSTED_PROXY_IPS
from bellhop.common.ipc import (
  LAST_RUN_FILENAME,
  PIPELINE_LOCK_FILENAME,
  SERVE_SOCKET_FILENAME,
)
from bellhop.common.logging_utils import LoggingConfig
from bellhop.common.mailer import SmtpConfig
from bellhop.common.schedule import (
  DEFAULT_SCHEDULE_TIME,
  ScheduleWindow,
  compute_schedule_window,
)
from bellhop.common.tuner_usage import (
  BELLHOP_TUNER_STATE_ENV,
  TUNER_USAGE_FILENAME,
)

DEFAULT_SD_BASE_URL = "https://json.schedulesdirect.org/20141201"
LINEUP_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_SAFE_LINEUP_FILENAME_RE = re.compile(r"[^A-Za-z0-9_-]+")


def sanitize_lineup_filename(lineup_id: str) -> str:
  """Normalize an SD lineup ID into a filesystem-safe stem."""
  return _SAFE_LINEUP_FILENAME_RE.sub("_", lineup_id.strip())


def catalog_snapshot_path_for(
  state_dir: Path, server_url: str, username: str
) -> Path:
  """Return expected Phase (2) provider catalog snapshot path."""
  norm = normalize_upstream_host_key(server_url)
  ident = f"{norm}|{username}" if (norm or username) else "local_catalog"
  digest = hashlib.sha256(ident.encode("utf-8")).hexdigest()[:16]
  return state_dir / "catalogs" / f"iptv_catalog_{digest}.json"


def _mask(secret: str, redact: bool) -> str:
  return "***" if (redact and secret) else secret


@dataclass(slots=True)
class XtreamConfig:
  """Upstream Xtream Codes IPTV host and catalog cache settings."""

  name: str = ""
  server_url: str = ""
  stream_format: str = "ts"
  request_timeout_sec: float = 90.0
  cache_dir: Path = Path("cache")
  cache_ttl_hours: float = 24.0
  seed_json: Path | None = None
  preprocess_file: Path | None = None
  overrides_file: Path | None = None


@dataclass(slots=True)
class ValidationAgePolicy:
  """Age bounds (`min_age_hours`, `max_age_hours`) for stream revalidation."""

  min_age_hours: float
  max_age_hours: float | None


@dataclass(slots=True)
class ValidationConfig:
  """Phase (4) live stream validation schedule and tuner cap settings."""

  enabled: bool = True
  max_tuner_count: int = 1
  unchanged: ValidationAgePolicy = field(
    default_factory=lambda: ValidationAgePolicy(
      min_age_hours=18.0, max_age_hours=42.0
    )
  )
  failed: ValidationAgePolicy = field(
    default_factory=lambda: ValidationAgePolicy(
      min_age_hours=1.0, max_age_hours=22.0
    )
  )


@dataclass(slots=True)
class SchedulesDirectConfig:
  """Schedules Direct JSON API credentials and lineup auto-add toggle."""

  username: str = ""
  password: str = ""
  auto_add_lineup: bool = False
  overrides_file: Path | None = None

  @property
  def has_credentials(self) -> bool:
    """Return `True` when Schedules Direct username and password are set."""
    return bool(self.username.strip() and self.password.strip())


@dataclass(slots=True)
class LineupConfig:
  """Phase (1) Schedules Direct lineup retrieval and filtering settings."""

  lineup_id: str = ""
  postal_code: str = ""
  refresh_days: float = 30.0
  exclude_audio: bool = False
  excluded_channels: set[int] = field(default_factory=set)
  schedules_direct: SchedulesDirectConfig = field(
    default_factory=SchedulesDirectConfig
  )
  key: str = "default"
  label: str = ""


@dataclass(slots=True)
class StateConfig:
  """Phase (3) persistent incremental mapping state settings."""

  state_dir: Path = Path("state")
  mapping_path: Path = Path("state/channel_mapping.json")


@dataclass(slots=True)
class EpgConfig:
  """Passthrough XMLTV EPG verification and Web Guide refresh cadence."""

  verify: bool = True
  refresh_hours: float = 6.0
  xmltv_file: Path | None = None


@dataclass(slots=True)
class OutputConfig:
  """Phase (5) diagnostics report and Xtream JSON bundle export settings."""

  report_path: Path = Path("output/lineup_report.json")
  xtream_dir: Path = Path("output/xtream")


@dataclass(slots=True)
class LogoConfig:
  """Phase (5) self-hosted logo cache, inspection, & SVG rendering settings."""

  enabled: bool = True
  refresh_days: float = 30.0
  retry_failed_hours: float = 24.0
  concurrency: int = 6
  per_host_concurrency: int = 2
  timeout_sec: float = 10.0
  max_dimension: int = 512
  svg_rasterize: bool = True


@dataclass(slots=True)
class ServeWebConfig:
  """Web TV Guide server, cookie session, and reverse-proxy settings."""

  enabled: bool = True
  host: str | None = None
  port: int | None = None
  settle_ms: int = 180
  session_ttl_hours: float = 168.0
  public_base_urls: list[str] = field(default_factory=list)
  trust_proxy_headers: bool = False
  trusted_proxy_ips: list[str] = field(
    default_factory=lambda: list(DEFAULT_TRUSTED_PROXY_IPS)
  )


@dataclass(slots=True)
class ServeXtreamConfig:
  """Passthrough Xtream Codes API listener and public URL settings."""

  enabled: bool = True
  host: str | None = None
  port: int | None = None
  public_host: str | None = None
  public_port: int | None = None
  server_protocol: str = "http"


@dataclass(slots=True)
class ServeConfig:
  """Unified `bellhop serve` bind and co-hosted service settings."""

  host: str = "0.0.0.0"
  port: int = 8080
  web: ServeWebConfig = field(default_factory=ServeWebConfig)
  xtream: ServeXtreamConfig = field(default_factory=ServeXtreamConfig)

  @property
  def web_host(self) -> str:
    return self.web.host or self.host

  @property
  def web_port(self) -> int:
    return self.port if self.web.port is None else self.web.port

  @property
  def xtream_host(self) -> str:
    return self.xtream.host or self.host

  @property
  def xtream_port(self) -> int:
    return self.port if self.xtream.port is None else self.xtream.port


EmailConfig = SmtpConfig


@dataclass(slots=True)
class ScheduleConfig:
  """Daily background pipeline refresh schedule for `bellhop serve`."""

  enabled: bool = True
  time: str = DEFAULT_SCHEDULE_TIME
  timezone: str | None = None


@dataclass(slots=True)
class HealthCheckConfig:
  """Periodic upstream service health probe settings for `bellhop serve`."""

  enabled: bool = True
  interval_minutes: float = 60.0
  confirm_delay_sec: float = 120.0


@dataclass(slots=True)
class AlertsConfig:
  """Admin anomaly email alert & upstream health monitoring settings."""

  enabled: bool = True
  recipients: tuple[str, ...] = ()
  notify_on_recovery: bool = True
  repeat_interval_hours: float = 24.0
  expiry_warning_days: tuple[int, ...] = (7, 3, 1)
  epg_consecutive_failures: int = 2
  health_check: HealthCheckConfig = field(default_factory=HealthCheckConfig)


@dataclass(slots=True)
class AppConfig:
  """Complete validated application configuration for `bellhop`."""

  project_root: Path = field(default_factory=Path.cwd)
  config_file: Path | None = None
  credentials_file: Path = Path("credentials.yaml")
  strict: bool = False
  config_warnings: tuple[str, ...] = ()
  cache_dir: Path = Path("cache")
  accounts: tuple[UserAccount, ...] = ()
  xtream: XtreamConfig = field(default_factory=XtreamConfig)
  validation: ValidationConfig = field(default_factory=ValidationConfig)
  lineup: LineupConfig = field(default_factory=LineupConfig)
  default_lineup: str = "default"
  lineups: dict[str, LineupConfig] = field(default_factory=dict)
  state: StateConfig = field(default_factory=StateConfig)
  logos: LogoConfig = field(default_factory=LogoConfig)
  epg: EpgConfig = field(default_factory=EpgConfig)
  output: OutputConfig = field(default_factory=OutputConfig)
  serve: ServeConfig = field(default_factory=ServeConfig)
  schedule: ScheduleConfig = field(default_factory=ScheduleConfig)
  alerts: AlertsConfig = field(default_factory=AlertsConfig)
  email: EmailConfig = field(default_factory=EmailConfig)
  log_dir: Path = Path("logs")
  logging: LoggingConfig = field(default_factory=LoggingConfig)

  def __post_init__(self) -> None:
    if self.cache_dir == Path("cache") and self.xtream.cache_dir != Path(
      "cache"
    ):
      self.cache_dir = self.xtream.cache_dir
    else:
      self.xtream.cache_dir = self.cache_dir
    if not self.lineups:
      clean_k = self.lineup.key.strip().lower() or "default"
      if not LINEUP_KEY_RE.match(clean_k):
        raise ValueError(f"Invalid lineup key {self.lineup.key!r}.")
      if self.lineup.key != clean_k:
        self.lineup = replace(self.lineup, key=clean_k)
      self.lineups = {clean_k: self.lineup}
      self.default_lineup = clean_k
    else:
      normalized_lus: dict[str, LineupConfig] = {}
      for raw_k, lu in self.lineups.items():
        clean_k = str(raw_k).strip().lower()
        if not LINEUP_KEY_RE.match(clean_k):
          raise ValueError(f"Invalid lineup key {raw_k!r}.")
        normalized_lus[clean_k] = (
          replace(lu, key=clean_k) if lu.key != clean_k else lu
        )
      self.lineups = normalized_lus
      clean_def = self.default_lineup.strip().lower()
      if clean_def == "default" and "default" not in self.lineups:
        clean_def = next(iter(self.lineups))
      elif clean_def not in self.lineups:
        raise ValueError(
          f"pipeline.default_lineup {self.default_lineup!r} not found in "
          f"configured lineups ({', '.join(self.lineups)})."
        )
      self.default_lineup = clean_def
      self.lineup = self.lineups[clean_def]
    if self.accounts:
      self.accounts = validate_accounts_collection(self.accounts)

  @property
  def is_multi_lineup_layout(self) -> bool:
    """Return `True` when named or multiple lineup profiles are active."""
    return len(self.lineups) > 1 or (
      bool(self.lineups) and next(iter(self.lineups)) != "default"
    )

  def resolve_lineup_key(self, requested: str | None = None) -> str:
    """Resolve `requested` lineup key or Gracenote ID, else default key."""
    cleaned = (requested or "").strip().lower()
    if cleaned:
      if cleaned in self.lineups:
        return cleaned
      for key, lu in self.lineups.items():
        if lu.lineup_id.strip().lower() == cleaned:
          return key
    return self.default_lineup

  def mapping_path_for(self, key: str | None = None) -> Path:
    """Return global channel mapping path (`state/channel_mapping.json`)."""
    _ = key
    return self.resolve_path(self.state.mapping_path)

  def stream_probes_path(self) -> Path:
    """Return shared intrinsic probe cache path (`state/stream_probes.json`)."""
    return self.resolve_path(self.state.state_dir) / "stream_probes.json"

  def side_a_cache_path(self) -> Path:
    """Return Side A lineup match cache (`match_lineup_cache.json`)."""
    return self.resolve_path(self.state.state_dir) / "match_lineup_cache.json"

  def side_b_cache_path(self) -> Path:
    """Return Side B provider match cache (`match_provider_cache.json`)."""
    return self.resolve_path(self.state.state_dir) / "match_provider_cache.json"

  def logos_dir(self) -> Path:
    """Return self-hosted inspected logo cache root (`cache/logos`)."""
    return self.resolve_path(self.cache_dir) / "logos"

  def lineup_snapshot_path(self, lineup_id: str) -> Path:
    """Return Phase (1) raw SD snapshot path under `state/lineups/`."""
    state_dir = self.resolve_path(self.state.state_dir)
    return state_dir / "lineups" / f"{sanitize_lineup_filename(lineup_id)}.json"

  def catalog_snapshot_path(self) -> Path:
    """Return expected Phase (2) provider catalog snapshot path."""
    pipe_acct = self.pipeline_account
    return catalog_snapshot_path_for(
      self.resolve_path(self.state.state_dir),
      self.xtream.server_url,
      pipe_acct.upstream_username if pipe_acct is not None else "",
    )

  def pipeline_lock_path(self) -> Path:
    """Return cross-process `bellhop run` writer lock path."""
    return self.resolve_path(self.state.state_dir) / PIPELINE_LOCK_FILENAME

  def last_run_path(self) -> Path:
    """Return persisted summary JSON path for the latest pipeline run."""
    return self.resolve_path(self.state.state_dir) / LAST_RUN_FILENAME

  def serve_socket_path(self) -> Path:
    """Return `bellhop serve` Unix-domain IPC reload socket path."""
    return self.resolve_path(self.cache_dir) / SERVE_SOCKET_FILENAME

  def tuner_usage_path(self) -> Path:
    """Return shared cross-process `tuner_usage.json` rendezvous path."""
    override = os.environ.get(BELLHOP_TUNER_STATE_ENV, "").strip()
    if override:
      candidate = Path(os.path.abspath(os.path.expanduser(override)))
      if not candidate.name or candidate.is_symlink() or candidate.is_dir():
        raise ValueError(
          f"Invalid {BELLHOP_TUNER_STATE_ENV} path: {override!r}"
        )
      return candidate
    return self.resolve_path(self.cache_dir) / TUNER_USAGE_FILENAME

  def alert_state_path(self) -> Path:
    """Return owner-only alert state path (`cache/alert_state.json`)."""
    return self.resolve_path(self.cache_dir) / "alert_state.json"

  def report_path_for(self, key: str | None = None) -> Path:
    """Return diagnostics JSON report path for `key`."""
    target = self.resolve_lineup_key(key)
    base_report = self.resolve_path(self.output.report_path)
    if not self.is_multi_lineup_layout and target == "default":
      return base_report
    return base_report.parent / "reports" / f"{target}.json"

  def xtream_dir_for(self, key: str | None = None) -> Path:
    """Return Xtream JSON export directory for `key`."""
    target = self.resolve_lineup_key(key)
    base_dir = self.resolve_path(self.output.xtream_dir)
    if not self.is_multi_lineup_layout and target == "default":
      return base_dir
    return base_dir / target

  def for_lineup(self, key: str) -> AppConfig:
    """Return an `AppConfig` view scoped to configured lineup `key`."""
    target = self.resolve_lineup_key(key)
    lu = self.lineups[target]
    return replace(
      self,
      default_lineup=target,
      lineup=lu,
      state=replace(self.state, mapping_path=self.mapping_path_for(target)),
      output=replace(
        self.output,
        report_path=self.report_path_for(target),
        xtream_dir=self.xtream_dir_for(target),
      ),
    )

  def lineup_bundle_specs(self) -> tuple[LineupBundleSpec, ...]:
    """Return ordered `LineupBundleSpec` entries for export readers."""
    return tuple(
      LineupBundleSpec(
        key=key,
        label=lu.label,
        lineup_id=lu.lineup_id,
        xtream_dir=self.resolve_path(self.xtream_dir_for(key)),
        is_default=(key == self.default_lineup),
      )
      for key, lu in self.lineups.items()
    )

  @property
  def pipeline_accounts(self) -> tuple[UserAccount, ...]:
    """Return accounts marked `pipeline: true` (defaulting to the first)."""
    return select_pipeline_accounts(self.accounts)

  @property
  def pipeline_account(self) -> UserAccount | None:
    """Return the primary account used for `bellhop run` catalog/validation."""
    selected = self.pipeline_accounts
    return selected[0] if selected else None

  def pipeline_secrets(self) -> tuple[str, ...]:
    """Return non-empty pipeline upstream & Schedules Direct secrets."""
    secrets: list[str] = []
    for acct in self.pipeline_accounts:
      if acct.upstream_password:
        secrets.append(acct.upstream_password)
    if self.lineup.schedules_direct.password:
      secrets.append(self.lineup.schedules_direct.password)
    for lu in self.lineups.values():
      if lu.schedules_direct.password:
        secrets.append(lu.schedules_direct.password)
    return tuple(dict.fromkeys(secrets))

  def all_secrets(self) -> tuple[str, ...]:
    """Return all configured account, Schedules Direct, and SMTP secrets."""
    secrets: list[str] = list(self.pipeline_secrets())
    for acct in self.accounts:
      if acct.upstream_password:
        secrets.append(acct.upstream_password)
      if acct.xtream_password:
        secrets.append(acct.xtream_password)
    if self.email.password:
      secrets.append(self.email.password)
    eff_email_pw = self.email.effective_password
    if eff_email_pw:
      secrets.append(eff_email_pw)
    return tuple(dict.fromkeys(secrets))

  def account_by_id(self, account_id: str) -> UserAccount | None:
    """Look up an account by `account_id`."""
    cleaned = account_id.strip()
    for acct in self.accounts:
      if acct.account_id == cleaned:
        return acct
    return None

  def resolve_path(self, path: Path | str) -> Path:
    """Resolve `path` relative to `project_root` when not already absolute."""
    p = Path(path)
    return p if p.is_absolute() else (self.project_root / p).resolve()

  def schedule_window(
    self, *, now: float | None = None
  ) -> ScheduleWindow | None:
    """Return active daily schedule window (`None` if scheduler disabled)."""
    if not self.schedule.enabled:
      return None
    return compute_schedule_window(
      self.schedule.time,
      tz_name=self.schedule.timezone,
      now=now,
    )

  def _serialize_lineup_dict(
    self, lu: LineupConfig, *, redact_secrets: bool
  ) -> dict[str, Any]:
    return {
      "key": lu.key,
      "label": lu.label,
      "lineup_id": lu.lineup_id,
      "postal_code": lu.postal_code,
      "refresh_days": lu.refresh_days,
      "exclude_audio": lu.exclude_audio,
      "excluded_channels": sorted(lu.excluded_channels),
      "schedules_direct": {
        "username": lu.schedules_direct.username,
        "password": _mask(lu.schedules_direct.password, redact_secrets),
        "auto_add_lineup": lu.schedules_direct.auto_add_lineup,
        "overrides_file": str(lu.schedules_direct.overrides_file)
        if lu.schedules_direct.overrides_file
        else None,
      },
    }

  def to_dict(self, *, redact_secrets: bool = True) -> dict[str, Any]:
    """Serialize full config for diagnostics, redacting secrets by default."""
    return {
      "credentials_file": str(self.credentials_file),
      "strict": self.strict,
      "accounts": {
        acct.account_id: {
          "email": acct.email,
          "pipeline": acct.pipeline,
          "lineup_id": acct.lineup_id,
          "logo_theme": acct.logo_theme,
          "prefix_channel_numbers": acct.prefix_channel_numbers,
          "web_password_hash": _mask(acct.web_password_hash, redact_secrets),
          "xtream_username": acct.xtream_username,
          "xtream_password": _mask(acct.xtream_password, redact_secrets),
          "upstream_username": acct.upstream_username,
          "upstream_password": _mask(acct.upstream_password, redact_secrets),
        }
        for acct in self.accounts
      },
      "xtream": {
        "name": self.xtream.name,
        "server_url": self.xtream.server_url,
        "stream_format": self.xtream.stream_format,
        "request_timeout_sec": self.xtream.request_timeout_sec,
        "refresh_hours": self.xtream.cache_ttl_hours,
        "cache_dir": str(self.cache_dir),
        "seed_json": str(self.xtream.seed_json)
        if self.xtream.seed_json
        else None,
        "preprocess_file": str(self.xtream.preprocess_file)
        if self.xtream.preprocess_file
        else None,
        "overrides_file": str(self.xtream.overrides_file)
        if self.xtream.overrides_file
        else None,
      },
      "default_lineup": self.default_lineup,
      "lineups": {
        k: self._serialize_lineup_dict(lu, redact_secrets=redact_secrets)
        for k, lu in self.lineups.items()
      },
      "lineup": self._serialize_lineup_dict(
        self.lineup, redact_secrets=redact_secrets
      ),
      "state": {
        "state_dir": str(self.state.state_dir),
        "mapping_path": str(self.state.mapping_path),
      },
      "validation": asdict(self.validation),
      "logos": asdict(self.logos),
      "epg": {
        "verify": self.epg.verify,
        "refresh_hours": self.epg.refresh_hours,
        "xmltv_file": str(self.epg.xmltv_file) if self.epg.xmltv_file else None,
      },
      "output": {
        "report_path": str(self.output.report_path),
        "xtream_dir": str(self.output.xtream_dir),
      },
      "serve": {
        "host": self.serve.host,
        "port": self.serve.port,
        "web": asdict(self.serve.web),
        "xtream": asdict(self.serve.xtream),
      },
      "schedule": asdict(self.schedule),
      "alerts": {
        "enabled": self.alerts.enabled,
        "recipients": list(self.alerts.recipients),
        "notify_on_recovery": self.alerts.notify_on_recovery,
        "repeat_interval_hours": self.alerts.repeat_interval_hours,
        "expiry_warning_days": list(self.alerts.expiry_warning_days),
        "epg_consecutive_failures": self.alerts.epg_consecutive_failures,
        "health_check": asdict(self.alerts.health_check),
      },
      "email": {
        "enabled": self.email.enabled,
        "smtp_host": self.email.smtp_host,
        "smtp_port": self.email.smtp_port,
        "tls_mode": self.email.tls_mode,
        "username": self.email.username,
        "password": _mask(self.email.password, redact_secrets),
        "from_name": self.email.from_name,
        "from_address": self.email.effective_envelope_address,
        "send_as": self.email.send_as.strip(),
        "timeout_sec": self.email.timeout_sec,
      },
      "logging": {
        "log_dir": str(self.log_dir),
        "level": self.logging.level,
        "access_verbosity": self.logging.access_verbosity,
        "audit_verbosity": self.logging.audit_verbosity,
        "error": self.logging.error,
        "access": self.logging.access,
        "audit": self.logging.audit,
      },
    }

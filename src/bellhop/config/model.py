"""Typed configuration dataclasses for Bellhop's file-based settings model."""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from bellhop.common.accounts import (
  UserAccount,
  select_pipeline_accounts,
  validate_accounts_collection,
)
from bellhop.common.export_bundle import LineupBundleSpec
from bellhop.common.http_utils import DEFAULT_TRUSTED_PROXY_IPS
from bellhop.common.logging_utils import LoggingConfig
from bellhop.common.mailer import SmtpConfig

DEFAULT_BELL_FIBE_MTL_LINEUP_ID = "CAN-BELLFIBE-MTL-X"
DEFAULT_SD_BASE_URL = "https://json.schedulesdirect.org/20141201"
LINEUP_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
VALID_LINEUP_BACKENDS = frozenset({"auto", "schedules_direct", "sd", "yaml"})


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
class ValidationConfig:
  """Phase (4) live stream HTTP/MPEG-TS/HLS/ffprobe validation settings."""

  enabled: bool = True
  only_changed: bool = True
  concurrency: int = 2
  ignore_account_limit: bool = False
  inter_probe_delay_sec: float = 0.35
  http_timeout_sec: float = 8.0
  min_bytes_to_read: int = 8192
  use_ffprobe: bool = True
  ffprobe_timeout_sec: float = 12.0
  detect_black_screen: bool = True
  black_sample_sec: float = 1.5
  check_audio_language: bool = True
  max_candidates_per_channel: int = 5


@dataclass(slots=True)
class SchedulesDirectConfig:
  """Schedules Direct JSON API credentials and lineup auto-add toggle."""

  username: str = ""
  password: str = ""
  auto_add_lineup: bool = False
  overrides_file: Path | None = None


@dataclass(slots=True)
class IptvOrgConfig:
  """Phase (1) static pinned `iptv-org` channel/feed enrichment toggle."""

  enabled: bool = True


@dataclass(slots=True)
class LineupConfig:
  """Phase (1) official cable/fiber lineup retrieval and numbering settings."""

  backend: str = "auto"
  lineup_id: str = DEFAULT_BELL_FIBE_MTL_LINEUP_ID
  postal_code: str = ""
  refresh_days: float = 30.0
  file: Path = Path("data/lineups/bell_fibe_montreal.yaml")
  numbering_mode: str = "both"  # "both", "hd", or "sd"
  collapse_sd_dupes: bool = False
  exclude_audio: bool = False
  pinned_streams: dict[int, int] = field(default_factory=dict)
  pinned_channel_streams: dict[str, int] = field(default_factory=dict)
  excluded_channels: set[int] = field(default_factory=set)
  schedules_direct: SchedulesDirectConfig = field(
    default_factory=SchedulesDirectConfig
  )
  iptv_org: IptvOrgConfig = field(default_factory=IptvOrgConfig)
  key: str = "default"
  label: str = ""


@dataclass(slots=True)
class StateConfig:
  """Phase (3) persistent incremental mapping state & hysteresis settings."""

  state_dir: Path = Path("state")
  mapping_path: Path = Path("state/channel_mapping.json")
  upgrade_hysteresis_score: float = 5.0
  pinned_channel_streams: dict[str, int] = field(default_factory=dict)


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
class AppConfig:
  """Complete validated application configuration for `bellhop`."""

  project_root: Path = field(default_factory=Path.cwd)
  config_file: Path | None = None
  credentials_file: Path = Path("credentials.yaml")
  cache_dir: Path = Path("cache")
  accounts: tuple[UserAccount, ...] = ()
  xtream: XtreamConfig = field(default_factory=XtreamConfig)
  validation: ValidationConfig = field(default_factory=ValidationConfig)
  lineup: LineupConfig = field(default_factory=LineupConfig)
  default_lineup: str = "default"
  lineups: dict[str, LineupConfig] = field(default_factory=dict)
  state: StateConfig = field(default_factory=StateConfig)
  epg: EpgConfig = field(default_factory=EpgConfig)
  output: OutputConfig = field(default_factory=OutputConfig)
  serve: ServeConfig = field(default_factory=ServeConfig)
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

  def _serialize_lineup_dict(
    self, lu: LineupConfig, *, redact_secrets: bool
  ) -> dict[str, Any]:
    return {
      "key": lu.key,
      "label": lu.label,
      "backend": lu.backend,
      "lineup_id": lu.lineup_id,
      "postal_code": lu.postal_code,
      "refresh_days": lu.refresh_days,
      "file": str(lu.file),
      "numbering_mode": lu.numbering_mode,
      "collapse_sd_dupes": lu.collapse_sd_dupes,
      "exclude_audio": lu.exclude_audio,
      "pinned_streams": lu.pinned_streams,
      "pinned_channel_streams": lu.pinned_channel_streams,
      "excluded_channels": sorted(lu.excluded_channels),
      "schedules_direct": {
        "username": lu.schedules_direct.username,
        "password": _mask(lu.schedules_direct.password, redact_secrets),
        "auto_add_lineup": lu.schedules_direct.auto_add_lineup,
        "overrides_file": str(lu.schedules_direct.overrides_file)
        if lu.schedules_direct.overrides_file
        else None,
      },
      "iptv_org": {
        "enabled": lu.iptv_org.enabled,
      },
    }

  def to_dict(self, *, redact_secrets: bool = True) -> dict[str, Any]:
    """Serialize full config for diagnostics, redacting secrets by default."""
    return {
      "credentials_file": str(self.credentials_file),
      "accounts": {
        acct.account_id: {
          "email": acct.email,
          "pipeline": acct.pipeline,
          "lineup_id": acct.lineup_id,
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
        "upgrade_hysteresis_score": self.state.upgrade_hysteresis_score,
        "pinned_channel_streams": self.state.pinned_channel_streams,
      },
      "validation": {
        "enabled": self.validation.enabled,
        "only_changed": self.validation.only_changed,
        "concurrency": self.validation.concurrency,
        "ignore_account_limit": self.validation.ignore_account_limit,
        "inter_probe_delay_sec": self.validation.inter_probe_delay_sec,
        "http_timeout_sec": self.validation.http_timeout_sec,
        "min_bytes_to_read": self.validation.min_bytes_to_read,
        "use_ffprobe": self.validation.use_ffprobe,
        "ffprobe_timeout_sec": self.validation.ffprobe_timeout_sec,
        "detect_black_screen": self.validation.detect_black_screen,
        "black_sample_sec": self.validation.black_sample_sec,
        "check_audio_language": self.validation.check_audio_language,
        "max_candidates_per_channel": self.validation.max_candidates_per_channel,
      },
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
        "web": {
          "enabled": self.serve.web.enabled,
          "host": self.serve.web.host,
          "port": self.serve.web.port,
          "settle_ms": self.serve.web.settle_ms,
          "session_ttl_hours": self.serve.web.session_ttl_hours,
          "public_base_urls": list(self.serve.web.public_base_urls),
          "trust_proxy_headers": self.serve.web.trust_proxy_headers,
          "trusted_proxy_ips": list(self.serve.web.trusted_proxy_ips),
        },
        "xtream": {
          "enabled": self.serve.xtream.enabled,
          "host": self.serve.xtream.host,
          "port": self.serve.xtream.port,
          "public_host": self.serve.xtream.public_host,
          "public_port": self.serve.xtream.public_port,
          "server_protocol": self.serve.xtream.server_protocol,
        },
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

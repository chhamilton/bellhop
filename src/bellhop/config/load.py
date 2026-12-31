"""File-backed YAML loader for `config.yaml` and `credentials.yaml`."""

from __future__ import annotations

import logging
import math
import os
from collections.abc import Callable, Mapping, MutableMapping
from io import StringIO
from pathlib import Path
from typing import Any

import yaml
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap
from ruamel.yaml.scalarstring import DoubleQuotedScalarString

from bellhop.common.accounts import (
  UserAccount,
  generate_stream_credential,
  hash_web_password,
  validate_accounts_collection,
  validate_email,
  validate_logo_theme,
  validate_prefix_channel_numbers,
)
from bellhop.common.dial import parse_dial_spec
from bellhop.common.file_utils import write_private_text
from bellhop.common.http_utils import (
  DEFAULT_TRUSTED_PROXY_IPS,
  normalize_public_base_urls,
  normalize_public_host,
  parse_trusted_proxy_networks,
)
from bellhop.common.logging_utils import LoggingConfig
from bellhop.common.mailer import (
  DEFAULT_SMTP_HOST,
  DEFAULT_SMTP_PORT,
  DEFAULT_SMTP_TIMEOUT_SEC,
  VALID_TLS_MODES,
  MailerConfigError,
  SmtpConfig,
)
from bellhop.common.schedule import (
  DEFAULT_SCHEDULE_TIME,
  normalize_time_of_day,
  resolve_schedule_tz,
)
from bellhop.config.model import (
  LINEUP_KEY_RE,
  AlertsConfig,
  AppConfig,
  EpgConfig,
  HealthCheckConfig,
  LineupConfig,
  LogoConfig,
  OutputConfig,
  ScheduleConfig,
  SchedulesDirectConfig,
  ServeConfig,
  ServeWebConfig,
  ServeXtreamConfig,
  StateConfig,
  ValidationAgePolicy,
  ValidationConfig,
  XtreamConfig,
)

logger = logging.getLogger("bellhop.config")


def _subdict(mapping: Mapping[str, Any], *keys: str) -> dict[str, Any]:
  for key in keys:
    val = mapping.get(key)
    if isinstance(val, dict):
      return val
  return {}


def _first_str(*values: Any, default: str = "") -> str:
  for val in values:
    if val is not None:
      s = str(val).strip()
      if s:
        return s
  return default


def _opt_str(val: Any) -> str | None:
  if val is None:
    return None
  s = str(val).strip()
  return s if s else None


def _make_ruamel() -> YAML:
  ryaml = YAML()
  ryaml.preserve_quotes = True
  ryaml.indent(mapping=2, sequence=4, offset=2)
  ryaml.width = 4096
  return ryaml


def _load_yaml_dict(path: Path) -> dict[str, Any]:
  if not path.is_file():
    raise FileNotFoundError(f"Configuration file not found: {path}")
  with path.open("r", encoding="utf-8") as fh:
    loaded = yaml.safe_load(fh)
  if loaded is None:
    return {}
  if not isinstance(loaded, dict):
    raise ValueError(f"Expected a YAML mapping in {path}.")
  return loaded


def _has_project_markers(candidate: Path) -> bool:
  """Return True if ``candidate`` holds workspace markers."""
  if candidate == candidate.parent:
    return False
  try:
    return (candidate / "pyproject.toml").is_file() or (
      candidate / "src" / "bellhop"
    ).is_dir()
  except OSError:
    return False


def find_project_root(config_path: Path | None = None) -> Path:
  """Locate the workspace/project root directory."""
  if config_path is not None:
    cfg_dir = config_path.resolve().parent
    for candidate in (cfg_dir, *cfg_dir.parents):
      if _has_project_markers(candidate):
        return candidate
    return cfg_dir

  cwd = Path.cwd().resolve()
  for candidate in (cwd, *cwd.parents):
    if _has_project_markers(candidate):
      return candidate
  pkg_root = Path(__file__).resolve().parents[3]
  try:
    if _has_project_markers(pkg_root):
      return pkg_root
  except OSError:
    pass
  return cwd


def resolve_config_targets(
  config_path: Path | str | None = None,
) -> tuple[Path, Path | None, Path, Path]:
  """Resolve `(root, explicit_cfg, yaml_target, base_dir)` for config loading.

  Raises:
    FileNotFoundError: When `config.yaml` (explicit or default) does not exist.
  """
  raw_cfg_path = config_path or os.environ.get("BELLHOP_CONFIG") or None
  explicit_cfg = Path(raw_cfg_path).resolve() if raw_cfg_path else None
  if explicit_cfg is not None and not explicit_cfg.is_file():
    raise FileNotFoundError(f"Configuration file not found: {explicit_cfg}")

  root = find_project_root(explicit_cfg)
  yaml_target = (
    explicit_cfg if explicit_cfg is not None else (root / "config.yaml")
  )
  if not yaml_target.is_file():
    raise FileNotFoundError(f"Configuration file not found: {yaml_target}")
  base_dir = yaml_target.parent
  return root, explicit_cfg, yaml_target, base_dir


def resolve_credentials_path(
  pre_raw: Mapping[str, Any],
  *,
  root: Path,
  base_dir: Path,
  credentials_path: Path | str | None = None,
) -> Path:
  """Resolve the backing `credentials.yaml` path from `config.yaml`."""
  if credentials_path is not None:
    return Path(credentials_path)
  raw_creds_val = str(
    pre_raw.get("credentials_file") or "credentials.yaml"
  ).strip()
  cfg_creds_ref = Path(raw_creds_val or "credentials.yaml")
  creds_target = (
    cfg_creds_ref if cfg_creds_ref.is_absolute() else (base_dir / cfg_creds_ref)
  )
  if not creds_target.is_file() and not cfg_creds_ref.is_absolute():
    alt_target = root / cfg_creds_ref
    if alt_target.is_file():
      return alt_target
  return creds_target


def _parse_and_normalize_account_entry(
  raw_id: str,
  entry: MutableMapping[str, Any],
  *,
  reserved_xt_users: set[str],
) -> tuple[UserAccount, bool]:
  dirty = False
  aid = str(raw_id).strip()
  if not aid:
    raise ValueError("Account key under `accounts:` cannot be empty.")

  raw_plain = entry.get("web_password")
  if raw_plain is None and "password" in entry:
    raw_plain = entry.get("password")
  plain_pw = str(raw_plain) if raw_plain is not None else ""
  if plain_pw.strip():
    pw_hash = hash_web_password(plain_pw)
    entry["web_password_hash"] = DoubleQuotedScalarString(pw_hash)
    entry.pop("web_password", None)
    entry.pop("password", None)
    dirty = True
  else:
    if "web_password" in entry:
      entry.pop("web_password", None)
      dirty = True
    if "password" in entry:
      entry.pop("password", None)
      dirty = True
    pw_hash = str(entry.get("web_password_hash") or "").strip()

  xt_user = str(entry.get("xtream_username") or "").strip()
  if not xt_user:
    xt_user = generate_stream_credential(exclude=reserved_xt_users)
    reserved_xt_users.add(xt_user)
    entry["xtream_username"] = DoubleQuotedScalarString(xt_user)
    dirty = True

  xt_pass = str(entry.get("xtream_password") or "").strip()
  if not xt_pass:
    xt_pass = generate_stream_credential()
    entry["xtream_password"] = DoubleQuotedScalarString(xt_pass)
    dirty = True

  raw_email = str(entry.get("email") or "").strip()
  norm_email = validate_email(raw_email, account_id=aid)
  if raw_email != norm_email:
    entry["email"] = DoubleQuotedScalarString(norm_email)
    dirty = True

  raw_lineup = entry.get("lineup_id")
  lineup_id = _opt_str(raw_lineup)
  raw_logo_theme = _opt_str(entry.get("logo_theme"))
  logo_theme = validate_logo_theme(raw_logo_theme, account_id=aid)
  prefix_chno = validate_prefix_channel_numbers(
    entry.get("prefix_channel_numbers"), account_id=aid
  )
  return (
    UserAccount(
      account_id=aid,
      email=norm_email,
      web_password_hash=pw_hash,
      xtream_username=xt_user,
      xtream_password=xt_pass,
      upstream_username=str(entry.get("upstream_username") or "").strip(),
      upstream_password=str(entry.get("upstream_password") or ""),
      pipeline=bool(entry.get("pipeline", False)),
      lineup_id=lineup_id,
      logo_theme=logo_theme,
      prefix_channel_numbers=prefix_chno,
    ),
    dirty,
  )


def load_and_normalize_credentials(
  creds_path: Path, *, persist_updates: bool = True
) -> tuple[dict[str, Any], tuple[UserAccount, ...]]:
  """Load `credentials.yaml`, auto-hashing passwords & filling stream creds.

  Any plaintext `web_password` field is hashed into `web_password_hash` and
  deleted cleanly while preserving YAML comments and unrelated keys. Missing
  `xtream_username` or `xtream_password` fields are auto-populated with fresh
  8-character lowercase alphanumeric credentials. All uniqueness/collision
  checks run before persisting updates back to `creds_path` (`0600`).

  Args:
    creds_path: Path to `credentials.yaml`.
    persist_updates: When `True`, rewrite `creds_path` atomically if normalized.

  Returns:
    Tuple `(raw_creds_dict, validated_accounts)`.

  Raises:
    FileNotFoundError: When `creds_path` does not exist.
    ValueError: On malformed YAML, missing required fields, or account
      collisions (`email`, `xtream_username`, `upstream_username`).
  """
  if not creds_path.is_file():
    raise FileNotFoundError(f"Credentials file not found: {creds_path}")

  ryaml = _make_ruamel()
  raw_text = creds_path.read_text(encoding="utf-8")
  doc = ryaml.load(raw_text)
  if doc is None:
    doc = CommentedMap()
  if not isinstance(doc, MutableMapping):
    raise ValueError(f"Expected a YAML mapping in {creds_path}.")

  raw_accounts = doc.get("accounts")
  if not isinstance(raw_accounts, MutableMapping) or not raw_accounts:
    raise ValueError(
      f"{creds_path}: missing required non-empty `accounts:` mapping."
    )

  reserved_xt_users: set[str] = {
    str(entry.get("xtream_username") or "").strip()
    for entry in raw_accounts.values()
    if isinstance(entry, Mapping) and str(entry.get("xtream_username") or "")
  }

  dirty = False
  parsed_accounts: list[UserAccount] = []
  for raw_id, raw_entry in raw_accounts.items():
    if not isinstance(raw_entry, MutableMapping):
      raise ValueError(
        f"{creds_path}: account {raw_id!r} must be a YAML mapping."
      )
    acct, entry_dirty = _parse_and_normalize_account_entry(
      str(raw_id), raw_entry, reserved_xt_users=reserved_xt_users
    )
    dirty = dirty or entry_dirty
    parsed_accounts.append(acct)

  validated = validate_accounts_collection(
    parsed_accounts, require_non_empty=True
  )

  dumped_text: str | None = None
  if dirty:
    buf = StringIO()
    ryaml.dump(doc, buf)
    dumped_text = buf.getvalue()
    if persist_updates:
      write_private_text(creds_path, dumped_text)

  plain_dict = (
    yaml.safe_load(dumped_text if dumped_text is not None else raw_text) or {}
  )
  if not isinstance(plain_dict, dict):
    plain_dict = {}
  return plain_dict, validated


_FORBIDDEN_INLINE_XTREAM_KEYS: tuple[str, ...] = (
  "preprocess",
  "preprocessor",
  "overrides",
)


def _parse_optional_include_file(
  mapping: Mapping[str, Any],
  key: str,
  *,
  section: str,
) -> Path | None:
  if key not in mapping or mapping[key] is None:
    return None
  val = mapping[key]
  if not isinstance(val, str):
    raise ValueError(
      f"`{section}.{key}` must be a file path string, not {type(val).__name__}."
    )
  cleaned = val.strip()
  return Path(cleaned) if cleaned else None


def _parse_positive_int(raw_val: object, *, path: str) -> int:
  if isinstance(raw_val, bool) or not isinstance(raw_val, int):
    raise ValueError(f"`{path}` must be an integer >= 1, got {raw_val!r}.")
  if raw_val < 1:
    raise ValueError(f"`{path}` must be >= 1, got {raw_val!r}.")
  return int(raw_val)


def _parse_validation_age_policy(
  val_raw: Mapping[str, Any],
  key: str,
  *,
  default_min: float,
  default_max: float | None,
) -> ValidationAgePolicy:
  raw_policy = val_raw.get(key)
  if raw_policy is None:
    policy_map: Mapping[str, Any] = {}
  elif isinstance(raw_policy, Mapping):
    policy_map = raw_policy
  else:
    raise ValueError(f"`pipeline.validation.{key}` must be a YAML mapping.")

  min_path = f"pipeline.validation.{key}.min_age_hours"
  if "min_age_hours" not in policy_map:
    min_age = float(default_min)
  else:
    raw_min = policy_map["min_age_hours"]
    if raw_min is None:
      raise ValueError(
        f"`{min_path}` cannot be null; use `max_age_hours: null` to disable "
        "revalidation."
      )
    if isinstance(raw_min, bool) or not isinstance(raw_min, (int, float)):
      raise ValueError(
        f"`{min_path}` must be a finite number >= 0, got {raw_min!r}."
      )
    min_age = float(raw_min)
    if not math.isfinite(min_age) or min_age < 0.0:
      raise ValueError(
        f"`{min_path}` must be a finite number >= 0, got {raw_min!r}."
      )

  max_path = f"pipeline.validation.{key}.max_age_hours"
  if "max_age_hours" not in policy_map:
    max_age = default_max
  else:
    raw_max = policy_map["max_age_hours"]
    if raw_max is None:
      max_age = None
    elif isinstance(raw_max, bool) or not isinstance(raw_max, (int, float)):
      raise ValueError(
        f"`{max_path}` must be a number >= 0 or null (infinity), got "
        f"{raw_max!r}."
      )
    else:
      max_f = float(raw_max)
      if math.isnan(max_f) or max_f < 0.0:
        raise ValueError(
          f"`{max_path}` must be >= 0 or null (infinity), got {raw_max!r}."
        )
      max_age = None if math.isinf(max_f) else max_f

  if max_age is not None and min_age > max_age:
    raise ValueError(
      f"`{min_path}` ({min_age:g}) cannot exceed `{max_path}` ({max_age:g})."
    )
  return ValidationAgePolicy(min_age_hours=min_age, max_age_hours=max_age)


def _build_xtream_and_validation_cfg(
  paths_raw: Mapping[str, Any],
  xt_raw: Mapping[str, Any],
  val_raw: Mapping[str, Any],
) -> tuple[Path, XtreamConfig, ValidationConfig]:
  for inline_key in _FORBIDDEN_INLINE_XTREAM_KEYS:
    if inline_key in xt_raw and xt_raw[inline_key] is not None:
      raise ValueError(
        f"`upstream_xtream.{inline_key}` cannot be inlined; reference a "
        f"separate YAML file via `upstream_xtream.preprocess_file` or "
        f"`upstream_xtream.overrides_file`."
      )

  cache_dir_path = Path(_first_str(paths_raw.get("cache_dir"), default="cache"))
  seed_json_raw = paths_raw.get("seed_json")
  xtream = XtreamConfig(
    name=_first_str(xt_raw.get("name")),
    server_url=_first_str(xt_raw.get("server_url")),
    stream_format=_first_str(
      xt_raw.get("stream_format"),
      default="ts",
    ).lstrip("."),
    request_timeout_sec=float(xt_raw.get("request_timeout_sec", 90.0)),
    cache_dir=cache_dir_path,
    cache_ttl_hours=float(xt_raw.get("refresh_hours", 24.0)),
    seed_json=Path(str(seed_json_raw)) if seed_json_raw else None,
    preprocess_file=_parse_optional_include_file(
      xt_raw, "preprocess_file", section="upstream_xtream"
    ),
    overrides_file=_parse_optional_include_file(
      xt_raw, "overrides_file", section="upstream_xtream"
    ),
  )

  if "enabled" in val_raw and not isinstance(val_raw["enabled"], bool):
    raise ValueError("`pipeline.validation.enabled` must be a boolean.")
  enabled_val = bool(val_raw.get("enabled", True))
  max_tuner_count = (
    _parse_positive_int(
      val_raw["max_tuner_count"],
      path="pipeline.validation.max_tuner_count",
    )
    if "max_tuner_count" in val_raw
    else 1
  )
  unchanged_policy = _parse_validation_age_policy(
    val_raw, "unchanged", default_min=18.0, default_max=42.0
  )
  failed_policy = _parse_validation_age_policy(
    val_raw, "failed", default_min=1.0, default_max=22.0
  )
  validation = ValidationConfig(
    enabled=enabled_val,
    max_tuner_count=max_tuner_count,
    unchanged=unchanged_policy,
    failed=failed_policy,
  )
  return cache_dir_path, xtream, validation


def _leaf_schema(*keys: str) -> dict[str, None]:
  return dict.fromkeys(keys, None)


_VALIDATION_AGE_SCHEMA = _leaf_schema("min_age_hours", "max_age_hours")
_SD_SCHEMA = _leaf_schema(
  "username", "password", "auto_add_lineup", "overrides_file"
)
_LINEUP_SCHEMA: dict[str, Any] = {
  "label": None,
  "lineup_id": None,
  "postal_code": None,
  "refresh_days": None,
  "exclude_audio": None,
  "excluded_channels": None,
  "schedules_direct": _SD_SCHEMA,
}
_CONFIG_SCHEMA: dict[str, Any] = {
  "strict": None,
  "credentials_file": None,
  "paths": _leaf_schema(
    "cache_dir",
    "state_dir",
    "log_dir",
    "mapping_path",
    "report_path",
    "xtream_output_dir",
    "seed_json",
    "xmltv_file",
  ),
  "web_server": _leaf_schema(
    "enabled",
    "host",
    "port",
    "settle_ms",
    "session_ttl_hours",
    "public_base_urls",
    "trust_proxy_headers",
    "trusted_proxy_ips",
  ),
  "xtream_server": _leaf_schema(
    "enabled",
    "host",
    "port",
    "public_host",
    "public_port",
    "server_protocol",
  ),
  "upstream_xtream": _leaf_schema(
    "name",
    "server_url",
    "stream_format",
    "request_timeout_sec",
    "refresh_hours",
    "preprocess_file",
    "overrides_file",
  ),
  "pipeline": {
    "lineup": _LINEUP_SCHEMA,
    "lineups": {"*": _LINEUP_SCHEMA},
    "default_lineup": None,
    "lineup_refresh_days": None,
    "schedules_direct": _SD_SCHEMA,
    "validation": {
      "enabled": None,
      "max_tuner_count": None,
      "unchanged": _VALIDATION_AGE_SCHEMA,
      "failed": _VALIDATION_AGE_SCHEMA,
    },
    "logos": _leaf_schema(
      "enabled",
      "refresh_days",
      "retry_failed_hours",
      "concurrency",
      "per_host_concurrency",
      "timeout_sec",
      "max_dimension",
      "svg_rasterize",
    ),
    "epg": _leaf_schema("verify", "refresh_hours"),
  },
  "email": _leaf_schema(
    "enabled",
    "smtp_host",
    "smtp_port",
    "tls_mode",
    "from_name",
    "from_address",
    "send_as",
    "timeout_sec",
  ),
  "logging": _leaf_schema(
    "level",
    "access_verbosity",
    "audit_verbosity",
    "error",
    "access",
    "audit",
  ),
  "schedule": _leaf_schema("enabled", "time", "timezone"),
  "alerts": {
    "enabled": None,
    "recipients": None,
    "notify_on_recovery": None,
    "repeat_interval_hours": None,
    "expiry_warning_days": None,
    "epg_consecutive_failures": None,
    "health_check": _leaf_schema(
      "enabled", "interval_minutes", "confirm_delay_sec"
    ),
  },
}

# Keys below already raise dedicated explicit errors elsewhere.
_IGNORED_UNKNOWN_KEYS = frozenset(
  {
    "web_server.public_base_url",
    "upstream_xtream.preprocess",
    "upstream_xtream.preprocessor",
    "upstream_xtream.overrides",
    "pipeline.schedules_direct.overrides",
    "pipeline.lineup.schedules_direct.overrides",
  }
)


def _walk_unknown_keys(
  mapping: Mapping[str, Any],
  schema: Mapping[str, Any],
  prefix: str,
  out: list[str],
) -> None:
  wildcard = schema.get("*")
  for raw_key, val in mapping.items():
    key = str(raw_key)
    path = f"{prefix}.{key}" if prefix else key
    if wildcard is not None:
      if isinstance(val, Mapping) and isinstance(wildcard, Mapping):
        _walk_unknown_keys(val, wildcard, path, out)
      continue
    if key not in schema:
      out.append(path)
      continue
    child_schema = schema[key]
    if isinstance(val, Mapping) and isinstance(child_schema, Mapping):
      _walk_unknown_keys(val, child_schema, path, out)


def _collect_unknown_config_keys(raw: Mapping[str, Any]) -> list[str]:
  """Collect dotted paths for any unrecognized configuration keys."""
  unknown_paths: list[str] = []
  _walk_unknown_keys(raw, _CONFIG_SCHEMA, "", unknown_paths)
  return [
    p
    for p in unknown_paths
    if p not in _IGNORED_UNKNOWN_KEYS
    and not p.endswith(".schedules_direct.overrides")
  ]


def _resolve_include_file(
  file_path: Path,
  *,
  effective_root: Path,
  root: Path,
  pkg_root: Path,
) -> Path:
  if file_path.is_absolute() or (effective_root / file_path).is_file():
    return file_path
  for fallback_root in (root, Path.cwd().resolve(), pkg_root):
    if (fallback_root / file_path).is_file():
      return (fallback_root / file_path).resolve()
  return file_path


def _build_lineup_cfg(
  lu_raw: Mapping[str, Any],
  sd_creds: Mapping[str, Any],
  *,
  key: str = "default",
  shared_sd_raw: Mapping[str, Any] = {},
  shared_refresh_days: float | None = None,
) -> LineupConfig:
  clean_key = key.strip().lower()
  if not LINEUP_KEY_RE.match(clean_key):
    raise ValueError(
      f"Invalid lineup key {key!r}: use 1-64 chars of [a-z0-9_-]."
    )
  sd_cfg_raw = _subdict(lu_raw, "schedules_direct")
  for sd_sec, sd_map in (
    ("schedules_direct", sd_cfg_raw),
    ("pipeline.schedules_direct", shared_sd_raw),
  ):
    if "overrides" in sd_map and sd_map["overrides"] is not None:
      raise ValueError(
        f"`{sd_sec}.overrides` cannot be inlined; reference a separate "
        f"YAML file via `{sd_sec}.overrides_file`."
      )
  sd_overrides_file = _parse_optional_include_file(
    sd_cfg_raw, "overrides_file", section="schedules_direct"
  ) or _parse_optional_include_file(
    shared_sd_raw, "overrides_file", section="pipeline.schedules_direct"
  )

  default_refresh = (
    shared_refresh_days if shared_refresh_days is not None else 30.0
  )

  raw_excl = lu_raw.get("excluded_channels") or []
  if not isinstance(raw_excl, list):
    raise ValueError(
      f"`excluded_channels` for lineup {clean_key!r} must be a YAML list."
    )
  excluded_channels: set[int] = set()
  for ch in raw_excl:
    if isinstance(ch, bool):
      raise ValueError(
        f"`excluded_channels` entry for lineup {clean_key!r} cannot be boolean."
      )
    excluded_channels.add(
      parse_dial_spec(ch if isinstance(ch, int) else str(ch)).chno
    )

  auto_add = sd_cfg_raw.get(
    "auto_add_lineup",
    shared_sd_raw.get(
      "auto_add_lineup",
      sd_creds.get("auto_add_lineup", False),
    ),
  )

  return LineupConfig(
    key=clean_key,
    label=str(lu_raw.get("label", "")).strip(),
    lineup_id=str(lu_raw.get("lineup_id") or "").strip(),
    postal_code=str(lu_raw.get("postal_code", "")).strip(),
    refresh_days=float(lu_raw.get("refresh_days", default_refresh)),
    exclude_audio=bool(lu_raw.get("exclude_audio", False)),
    excluded_channels=excluded_channels,
    schedules_direct=SchedulesDirectConfig(
      username=_first_str(
        sd_creds.get("username"),
        sd_cfg_raw.get("username"),
        shared_sd_raw.get("username"),
      ),
      password=_first_str(
        sd_creds.get("password"),
        sd_cfg_raw.get("password"),
        shared_sd_raw.get("password"),
      ),
      auto_add_lineup=bool(auto_add),
      overrides_file=sd_overrides_file,
    ),
  )


def _parse_port(raw: object, *, field: str) -> int:
  if isinstance(raw, bool) or not isinstance(raw, (int, str)):
    raise ValueError(f"`{field}` must be an integer port.")
  try:
    port = int(raw)
  except ValueError as exc:
    raise ValueError(f"`{field}` must be an integer port.") from exc
  if not (1 <= port <= 65535):
    raise ValueError(f"`{field}` must be between 1 and 65535 (got {port}).")
  return port


def _build_serve_cfg(
  web_srv_raw: Mapping[str, Any],
  xt_srv_raw: Mapping[str, Any],
) -> ServeConfig:
  web_host_raw = _opt_str(web_srv_raw.get("host"))
  web_port_raw = web_srv_raw.get("port")
  default_serve_host = web_host_raw or "0.0.0.0"
  default_serve_port = int(web_port_raw) if web_port_raw is not None else 8080
  default_settle_ms = max(0, int(web_srv_raw.get("settle_ms", 180)))

  raw_proxy_ips = web_srv_raw.get("trusted_proxy_ips")
  if raw_proxy_ips is None:
    web_trusted_proxy_ips = list(DEFAULT_TRUSTED_PROXY_IPS)
  elif isinstance(raw_proxy_ips, list):
    web_trusted_proxy_ips = [
      str(item).strip() for item in raw_proxy_ips if str(item).strip()
    ]
  elif isinstance(raw_proxy_ips, str):
    web_trusted_proxy_ips = [
      part.strip() for part in raw_proxy_ips.split(",") if part.strip()
    ]
  else:
    raise ValueError(
      "web_server.trusted_proxy_ips must be a list of IP addresses or CIDRs."
    )
  parse_trusted_proxy_networks(web_trusted_proxy_ips)

  if "public_base_url" in web_srv_raw:
    raise ValueError(
      "Use `web_server.public_base_urls` (a YAML list) instead of "
      "`public_base_url`."
    )
  raw_public_base_urls = web_srv_raw.get("public_base_urls")
  if raw_public_base_urls is None:
    public_base_urls: list[str] = []
  elif isinstance(raw_public_base_urls, list):
    for item in raw_public_base_urls:
      if not isinstance(item, str):
        raise ValueError(
          "Each entry in `web_server.public_base_urls` must be a URL string."
        )
    public_base_urls = list(normalize_public_base_urls(raw_public_base_urls))
  else:
    raise ValueError(
      "web_server.public_base_urls must be a list of http(s) base URLs."
    )

  xt_port_raw = xt_srv_raw.get("port")
  pub_host_raw = _opt_str(xt_srv_raw.get("public_host"))
  pub_host = normalize_public_host(pub_host_raw) if pub_host_raw else None
  pub_port_raw = xt_srv_raw.get("public_port")
  pub_port = (
    _parse_port(pub_port_raw, field="xtream_server.public_port")
    if pub_port_raw is not None
    else None
  )

  server_protocol = _first_str(
    xt_srv_raw.get("server_protocol"),
    default="http",
  ).lower()
  if server_protocol not in {"http", "https"}:
    raise ValueError(
      "`xtream_server.server_protocol` must be 'http' or 'https' "
      f"(got {server_protocol!r})."
    )

  return ServeConfig(
    host=default_serve_host,
    port=default_serve_port,
    web=ServeWebConfig(
      enabled=bool(web_srv_raw.get("enabled", True)),
      host=web_host_raw,
      port=int(web_port_raw) if web_port_raw is not None else None,
      settle_ms=default_settle_ms,
      session_ttl_hours=float(web_srv_raw.get("session_ttl_hours", 168.0)),
      public_base_urls=public_base_urls,
      trust_proxy_headers=bool(web_srv_raw.get("trust_proxy_headers", False)),
      trusted_proxy_ips=list(web_trusted_proxy_ips),
    ),
    xtream=ServeXtreamConfig(
      enabled=bool(xt_srv_raw.get("enabled", True)),
      host=_opt_str(xt_srv_raw.get("host")),
      port=int(xt_port_raw) if xt_port_raw is not None else None,
      public_host=pub_host,
      public_port=pub_port,
      server_protocol=server_protocol,
    ),
  )


def _build_email_cfg(
  email_raw: Mapping[str, Any],
  email_creds: Mapping[str, Any],
) -> SmtpConfig:
  raw_port = email_raw.get("smtp_port")
  smtp_port = (
    _parse_port(raw_port, field="email.smtp_port")
    if raw_port is not None
    else DEFAULT_SMTP_PORT
  )
  tls_mode = _first_str(email_raw.get("tls_mode"), default="starttls").lower()
  raw_pw = email_creds.get("password")
  if raw_pw is None or str(raw_pw) == "":
    raw_pw = email_creds.get("app_password")
  pw = str(raw_pw) if raw_pw is not None else ""
  raw_from_name = email_raw.get("from_name")
  from_name = "Bellhop" if raw_from_name is None else str(raw_from_name).strip()
  cfg = SmtpConfig(
    enabled=bool(email_raw.get("enabled", False)),
    smtp_host=_first_str(email_raw.get("smtp_host"), default=DEFAULT_SMTP_HOST),
    smtp_port=smtp_port,
    tls_mode=tls_mode,
    username=_first_str(email_creds.get("username")),
    password=pw,
    from_name=from_name,
    from_address=_first_str(email_raw.get("from_address")),
    send_as=_first_str(email_raw.get("send_as")),
    timeout_sec=float(email_raw.get("timeout_sec", DEFAULT_SMTP_TIMEOUT_SEC)),
  )
  if cfg.tls_mode not in VALID_TLS_MODES:
    allowed = ", ".join(sorted(VALID_TLS_MODES))
    raise ValueError(f"`email.tls_mode` must be one of {allowed}.")
  if cfg.enabled:
    try:
      cfg.validate(require_enabled=True)
    except MailerConfigError as exc:
      raise ValueError(str(exc)) from exc
  return cfg


def _build_logging_cfg(logging_raw: Mapping[str, Any]) -> LoggingConfig:
  def _dest_val(key: str, default: str) -> str:
    if key not in logging_raw:
      return default
    raw_val = logging_raw.get(key)
    if raw_val is None:
      return "none"
    if isinstance(raw_val, bool):
      if not raw_val:
        return "none"
      raise ValueError(
        f"`logging.{key}` must be 'stderr', 'stdout', 'none', 'file', "
        "or a file path (got boolean true)."
      )
    cleaned = str(raw_val).strip()
    return cleaned or "none"

  cfg = LoggingConfig(
    level=_first_str(logging_raw.get("level"), default="info").lower(),
    access_verbosity=_first_str(
      logging_raw.get("access_verbosity"), default="normal"
    ).lower(),
    audit_verbosity=_first_str(
      logging_raw.get("audit_verbosity"), default="failures"
    ).lower(),
    error=_dest_val("error", "stderr"),
    access=_dest_val("access", "none"),
    audit=_dest_val("audit", "stderr"),
  )
  cfg.validate()
  return cfg


def _build_schedule_cfg(sched_raw: Mapping[str, Any]) -> ScheduleConfig:
  enabled_raw = sched_raw.get("enabled", True)
  if "enabled" in sched_raw and not isinstance(enabled_raw, bool):
    raise ValueError("`schedule.enabled` must be a boolean.")
  raw_time = sched_raw.get("time")
  time_str = normalize_time_of_day(
    DEFAULT_SCHEDULE_TIME if raw_time is None else raw_time
  )
  raw_tz = sched_raw.get("timezone")
  if raw_tz is not None and not isinstance(raw_tz, str):
    raise ValueError("`schedule.timezone` must be a string or null.")
  tz_str = _opt_str(raw_tz)
  if tz_str is not None:
    resolve_schedule_tz(tz_str)
  return ScheduleConfig(
    enabled=bool(enabled_raw),
    time=time_str,
    timezone=tz_str,
  )


def _parse_bool_opt(
  mapping: Mapping[str, Any], key: str, *, default: bool, path: str
) -> bool:
  raw = mapping.get(key, default)
  if key in mapping and not isinstance(raw, bool):
    raise ValueError(f"`{path}` must be a boolean.")
  return bool(raw)


def _parse_bounded_float(
  mapping: Mapping[str, Any],
  key: str,
  *,
  default: float,
  path: str,
  min_val: float,
  max_val: float | None = None,
) -> float:
  raw = mapping.get(key, default)
  bounds = (
    f"between {min_val:g} and {max_val:g}"
    if max_val is not None
    else f">= {min_val:g}"
  )
  if isinstance(raw, bool) or not isinstance(raw, (int, float)):
    raise ValueError(f"`{path}` must be a number {bounds}.")
  val = float(raw)
  if (
    not math.isfinite(val)
    or val < min_val
    or (max_val is not None and val > max_val)
  ):
    raise ValueError(f"`{path}` must be a number {bounds}.")
  return val


def _build_alerts_cfg(alerts_raw: Mapping[str, Any]) -> AlertsConfig:
  enabled = _parse_bool_opt(
    alerts_raw, "enabled", default=True, path="alerts.enabled"
  )
  notify_rec = _parse_bool_opt(
    alerts_raw,
    "notify_on_recovery",
    default=True,
    path="alerts.notify_on_recovery",
  )

  raw_recips = alerts_raw.get("recipients")
  recipients: list[str] = []
  if raw_recips is not None:
    if not isinstance(raw_recips, list):
      raise ValueError("`alerts.recipients` must be a list of email addresses.")
    seen_r: set[str] = set()
    for entry in raw_recips:
      if not isinstance(entry, str) or not entry.strip():
        raise ValueError(
          "`alerts.recipients` entries must be non-empty email strings."
        )
      norm = validate_email(entry.strip(), account_id="alerts.recipients")
      if norm not in seen_r:
        seen_r.add(norm)
        recipients.append(norm)

  repeat_hours = _parse_bounded_float(
    alerts_raw,
    "repeat_interval_hours",
    default=24.0,
    path="alerts.repeat_interval_hours",
    min_val=1.0,
  )

  raw_exp_days = alerts_raw.get("expiry_warning_days")
  if raw_exp_days is None:
    expiry_days: tuple[int, ...] = (7, 3, 1)
  else:
    if not isinstance(raw_exp_days, list):
      raise ValueError(
        "`alerts.expiry_warning_days` must be a list of positive integers."
      )
    parsed_days = {
      _parse_positive_int(raw_d, path="alerts.expiry_warning_days")
      for raw_d in raw_exp_days
    }
    expiry_days = tuple(sorted(parsed_days, reverse=True))

  epg_fail = _parse_positive_int(
    alerts_raw.get("epg_consecutive_failures", 2),
    path="alerts.epg_consecutive_failures",
  )

  raw_hc = alerts_raw.get("health_check")
  if raw_hc is not None and not isinstance(raw_hc, Mapping):
    raise ValueError("`alerts.health_check` must be a YAML mapping.")
  hc_map: Mapping[str, Any] = raw_hc if isinstance(raw_hc, Mapping) else {}

  hc_enabled = _parse_bool_opt(
    hc_map, "enabled", default=True, path="alerts.health_check.enabled"
  )
  interval_min = _parse_bounded_float(
    hc_map,
    "interval_minutes",
    default=60.0,
    path="alerts.health_check.interval_minutes",
    min_val=1.0,
    max_val=1440.0,
  )
  confirm_sec = _parse_bounded_float(
    hc_map,
    "confirm_delay_sec",
    default=120.0,
    path="alerts.health_check.confirm_delay_sec",
    min_val=0.0,
    max_val=1800.0,
  )

  return AlertsConfig(
    enabled=enabled,
    recipients=tuple(recipients),
    notify_on_recovery=notify_rec,
    repeat_interval_hours=repeat_hours,
    expiry_warning_days=expiry_days,
    epg_consecutive_failures=epg_fail,
    health_check=HealthCheckConfig(
      enabled=hc_enabled,
      interval_minutes=interval_min,
      confirm_delay_sec=confirm_sec,
    ),
  )


def _build_lineups_map(
  pipe_raw: Mapping[str, Any],
  lu_raw: Mapping[str, Any],
  sd_creds: Mapping[str, Any],
  *,
  shared_sd_raw: Mapping[str, Any],
  shared_refresh_days: float | None,
  resolve_include: Callable[[Path | None], Path | None],
) -> tuple[dict[str, LineupConfig], str, LineupConfig]:
  if "lineups" not in pipe_raw:
    lineup = _build_lineup_cfg(
      lu_raw,
      sd_creds,
      key="default",
      shared_sd_raw=shared_sd_raw,
      shared_refresh_days=shared_refresh_days,
    )
    lineup.schedules_direct.overrides_file = resolve_include(
      lineup.schedules_direct.overrides_file
    )
    return {"default": lineup}, "default", lineup

  if lu_raw:
    raise ValueError(
      "Use either `pipeline.lineups` or `pipeline.lineup`, not both."
    )
  raw_lus = pipe_raw.get("lineups")
  if not isinstance(raw_lus, Mapping) or not raw_lus:
    raise ValueError("`pipeline.lineups` must be a non-empty YAML mapping.")

  lineups_map: dict[str, LineupConfig] = {}
  for raw_key, raw_entry in raw_lus.items():
    if not isinstance(raw_entry, Mapping):
      raise ValueError(f"`pipeline.lineups.{raw_key}` must be a YAML mapping.")
    lu_obj = _build_lineup_cfg(
      raw_entry,
      sd_creds,
      key=str(raw_key),
      shared_sd_raw=shared_sd_raw,
      shared_refresh_days=shared_refresh_days,
    )
    lu_obj.schedules_direct.overrides_file = resolve_include(
      lu_obj.schedules_direct.overrides_file
    )
    if lu_obj.key in lineups_map:
      raise ValueError(
        f"Duplicate lineup key {lu_obj.key!r} in `pipeline.lineups`."
      )
    lineups_map[lu_obj.key] = lu_obj

  explicit_default = _opt_str(pipe_raw.get("default_lineup"))
  if explicit_default is None:
    default_key = next(iter(lineups_map))
  else:
    default_key = explicit_default.lower()
    if default_key not in lineups_map:
      valid_lus = ", ".join(lineups_map)
      raise ValueError(
        f"pipeline.default_lineup {explicit_default!r} not found in "
        f"`pipeline.lineups` ({valid_lus})."
      )
  return lineups_map, default_key, lineups_map[default_key]


def _build_logos_cfg(pipe_raw: Mapping[str, Any]) -> LogoConfig:
  logos_raw = _subdict(pipe_raw, "logos")
  return LogoConfig(
    enabled=bool(logos_raw.get("enabled", True)),
    refresh_days=max(0.0, float(logos_raw.get("refresh_days", 30.0))),
    retry_failed_hours=max(
      0.0, float(logos_raw.get("retry_failed_hours", 24.0))
    ),
    concurrency=max(1, int(logos_raw.get("concurrency", 6))),
    per_host_concurrency=max(1, int(logos_raw.get("per_host_concurrency", 2))),
    timeout_sec=max(1.0, float(logos_raw.get("timeout_sec", 10.0))),
    max_dimension=max(16, int(logos_raw.get("max_dimension", 512))),
    svg_rasterize=bool(logos_raw.get("svg_rasterize", True)),
  )


def build_config_from_raw_dict(
  pre_raw: Mapping[str, Any],
  *,
  root: Path,
  base_dir: Path,
  config_file: Path | None,
  is_explicit: bool = False,
  credentials_path: Path | str | None = None,
  persist_credential_updates: bool = True,
) -> AppConfig:
  """Validate and construct an `AppConfig` from a parsed `config.yaml` dict."""
  raw = dict(pre_raw)
  strict_raw = raw.get("strict", False)
  if "strict" in raw and not isinstance(strict_raw, bool):
    raise ValueError("`strict` must be a boolean.")
  strict_mode = bool(strict_raw)

  unknown_paths = _collect_unknown_config_keys(raw)
  config_warnings: list[str] = []
  for u_path in unknown_paths:
    msg = f"Unknown config option '{u_path}'"
    config_warnings.append(msg)
    logger.warning(msg)
  if strict_mode and unknown_paths:
    raise ValueError(
      "Strict mode enabled; unknown configuration option(s): "
      + ", ".join(unknown_paths)
    )

  creds_target = resolve_credentials_path(
    raw,
    root=root,
    base_dir=base_dir,
    credentials_path=credentials_path,
  )
  loaded_creds, accounts = load_and_normalize_credentials(
    creds_target, persist_updates=persist_credential_updates
  )
  sd_creds = _subdict(loaded_creds, "schedules_direct")
  email_creds = _subdict(loaded_creds, "email")

  paths_raw = _subdict(raw, "paths")
  web_srv_raw = _subdict(raw, "web_server")
  xt_raw = _subdict(raw, "upstream_xtream")
  xt_srv_raw = _subdict(raw, "xtream_server")
  email_raw = _subdict(raw, "email")
  if (
    "logging" in raw
    and raw["logging"] is not None
    and not isinstance(raw["logging"], Mapping)
  ):
    raise ValueError("`logging` section in config.yaml must be a mapping.")
  logging_raw = _subdict(raw, "logging")
  if (
    "schedule" in raw
    and raw["schedule"] is not None
    and not isinstance(raw["schedule"], Mapping)
  ):
    raise ValueError("`schedule` section in config.yaml must be a mapping.")
  schedule_cfg = _build_schedule_cfg(_subdict(raw, "schedule"))
  if (
    "alerts" in raw
    and raw["alerts"] is not None
    and not isinstance(raw["alerts"], Mapping)
  ):
    raise ValueError("`alerts` section in config.yaml must be a mapping.")
  alerts_cfg = _build_alerts_cfg(_subdict(raw, "alerts"))
  pipe_raw = _subdict(raw, "pipeline")
  lu_raw = _subdict(pipe_raw, "lineup")
  shared_sd_raw = _subdict(pipe_raw, "schedules_direct")
  shared_refresh_raw = pipe_raw.get("lineup_refresh_days")
  shared_refresh_days = (
    float(shared_refresh_raw) if shared_refresh_raw is not None else None
  )
  if (
    "validation" in pipe_raw
    and pipe_raw["validation"] is not None
    and not isinstance(pipe_raw["validation"], Mapping)
  ):
    raise ValueError(
      "`pipeline.validation` section in config.yaml must be a mapping."
    )
  val_raw = _subdict(pipe_raw, "validation")
  epg_raw = _subdict(pipe_raw, "epg")

  cache_dir_path, xtream, validation = _build_xtream_and_validation_cfg(
    paths_raw, xt_raw, val_raw
  )

  pkg_root = Path(__file__).resolve().parents[3]
  effective_root = (
    base_dir if (is_explicit and not (base_dir / "src").is_dir()) else root
  )

  def _resolve_opt_include(path: Path | None) -> Path | None:
    if path is None:
      return None
    return _resolve_include_file(
      path,
      effective_root=effective_root,
      root=root,
      pkg_root=pkg_root,
    )

  xtream.preprocess_file = _resolve_opt_include(xtream.preprocess_file)
  xtream.overrides_file = _resolve_opt_include(xtream.overrides_file)

  lineups_map, default_key, lineup = _build_lineups_map(
    pipe_raw,
    lu_raw,
    sd_creds,
    shared_sd_raw=shared_sd_raw,
    shared_refresh_days=shared_refresh_days,
    resolve_include=_resolve_opt_include,
  )

  serve = _build_serve_cfg(web_srv_raw, xt_srv_raw)
  email = _build_email_cfg(email_raw, email_creds)
  logging_cfg = _build_logging_cfg(logging_raw)

  state_dir_path = Path(_first_str(paths_raw.get("state_dir"), default="state"))
  state = StateConfig(
    state_dir=state_dir_path,
    mapping_path=Path(
      _first_str(
        paths_raw.get("mapping_path"),
        default=str(state_dir_path / "channel_mapping.json"),
      )
    ),
  )

  epg_xml_raw = paths_raw.get("xmltv_file")
  epg = EpgConfig(
    verify=bool(epg_raw.get("verify", True)),
    refresh_hours=float(epg_raw.get("refresh_hours", 6.0)),
    xmltv_file=Path(str(epg_xml_raw)) if epg_xml_raw else None,
  )

  logos = _build_logos_cfg(pipe_raw)

  log_dir_path = Path(_first_str(paths_raw.get("log_dir"), default="logs"))
  output = OutputConfig(
    report_path=Path(
      _first_str(
        paths_raw.get("report_path"),
        default="output/lineup_report.json",
      )
    ),
    xtream_dir=Path(
      _first_str(
        paths_raw.get("xtream_output_dir"),
        default="output/xtream",
      )
    ),
  )

  return AppConfig(
    project_root=effective_root,
    config_file=config_file,
    credentials_file=creds_target,
    strict=strict_mode,
    config_warnings=tuple(config_warnings),
    cache_dir=cache_dir_path,
    accounts=accounts,
    xtream=xtream,
    validation=validation,
    lineup=lineup,
    default_lineup=default_key,
    lineups=lineups_map,
    state=state,
    logos=logos,
    epg=epg,
    output=output,
    serve=serve,
    schedule=schedule_cfg,
    alerts=alerts_cfg,
    email=email,
    log_dir=log_dir_path,
    logging=logging_cfg,
  )


def load_config(
  config_path: Path | str | None = None,
  *,
  credentials_path: Path | str | None = None,
  persist_credential_updates: bool = True,
) -> AppConfig:
  """Load configuration and accounts from `config.yaml` and `credentials.yaml`.

  Args:
    config_path: Explicit `config.yaml` path (defaults to `$BELLHOP_CONFIG` or
      `<project_root>/config.yaml`).
    credentials_path: Optional explicit `credentials.yaml` override path.
    persist_credential_updates: When `True`, hash any plaintext `web_password`
      entries and generate missing 8-char Xtream credentials on disk.

  Returns:
    Validated `AppConfig` instance.

  Raises:
    FileNotFoundError: When `config.yaml` or `credentials.yaml` does not exist.
    ValueError: On invalid YAML values or account collisions.
  """
  root, explicit_cfg, yaml_target, base_dir = resolve_config_targets(
    config_path
  )
  pre_raw = _load_yaml_dict(yaml_target)
  return build_config_from_raw_dict(
    pre_raw,
    root=root,
    base_dir=base_dir,
    config_file=yaml_target,
    is_explicit=explicit_cfg is not None,
    credentials_path=credentials_path,
    persist_credential_updates=persist_credential_updates,
  )

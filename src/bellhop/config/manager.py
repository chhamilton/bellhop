"""Mtime-aware `ConfigManager` caching `config.yaml` & `credentials.yaml`.

Avoids reparsing YAML across HTTP requests while automatically reloading when
either backing file changes on disk, and provides thread-safe self-service
mutations for an account's web password and Bellhop Xtream credentials.
"""

from __future__ import annotations

import hmac
import threading
from collections.abc import MutableMapping
from io import StringIO
from pathlib import Path

from ruamel.yaml import YAML
from ruamel.yaml.scalarstring import DoubleQuotedScalarString

from bellhop.common.accounts import (
  UserAccount,
  generate_stream_credential,
  hash_web_password,
  validate_logo_theme,
  validate_new_web_password,
  validate_prefix_channel_numbers,
  verify_web_password,
)
from bellhop.common.file_utils import write_private_text
from bellhop.config.load import (
  _load_yaml_dict,
  _make_ruamel,
  build_config_from_raw_dict,
  resolve_config_targets,
  resolve_credentials_path,
)
from bellhop.config.model import AppConfig

__all__ = ["ConfigManager"]


def _stat_sig(path: Path) -> tuple[str, int, int]:
  resolved = path.resolve()
  try:
    st = resolved.stat()
    return (str(resolved), int(st.st_mtime_ns), int(st.st_size))
  except OSError:
    return (str(resolved), -1, -1)


class ConfigManager:
  """Thread-safe mtime-cached loader & account mutator for `AppConfig`."""

  def __init__(
    self,
    config_path: Path | str | None = None,
    *,
    credentials_path: Path | str | None = None,
    initial_config: AppConfig | None = None,
    persist_credential_updates: bool = True,
  ) -> None:
    self._config_path = config_path
    self._credentials_path = credentials_path
    self._persist_credential_updates = persist_credential_updates
    self._lock = threading.Lock()
    self._cached_config: AppConfig | None = None
    self._cached_sig: tuple[tuple[str, int, int], ...] = ()
    self._watched_paths: tuple[Path, ...] = ()
    self._target_yaml: Path | None = None
    self._creds_yaml: Path | None = None

    if initial_config is not None:
      self._prime_initial(initial_config)

  def _prime_initial(self, cfg: AppConfig) -> None:
    if cfg.config_file is not None:
      yaml_target = cfg.config_file.resolve()
    elif self._config_path is not None:
      yaml_target = Path(self._config_path).resolve()
    else:
      yaml_target = (cfg.project_root / "config.yaml").resolve()

    creds_target = cfg.resolve_path(cfg.credentials_file)
    watched = (yaml_target, creds_target)
    self._target_yaml = yaml_target
    self._creds_yaml = creds_target
    self._watched_paths = watched
    self._cached_config = cfg
    self._cached_sig = tuple(_stat_sig(p) for p in watched)

  @property
  def target_path(self) -> Path:
    """Return the primary `config.yaml` path managed by this instance."""
    with self._lock:
      if self._target_yaml is not None:
        return self._target_yaml
    _root, _explicit, yaml_target, _base_dir = resolve_config_targets(
      self._config_path
    )
    return yaml_target

  def _reload_locked(self) -> AppConfig:
    root, explicit_cfg, yaml_target, base_dir = resolve_config_targets(
      self._config_path
    )
    pre_raw = _load_yaml_dict(yaml_target)
    creds_target = resolve_credentials_path(
      pre_raw,
      root=root,
      base_dir=base_dir,
      credentials_path=self._credentials_path,
    )
    cfg = build_config_from_raw_dict(
      pre_raw,
      root=root,
      base_dir=base_dir,
      config_file=yaml_target,
      is_explicit=explicit_cfg is not None,
      credentials_path=self._credentials_path,
      persist_credential_updates=self._persist_credential_updates,
    )
    watched = (yaml_target, creds_target)
    self._target_yaml = yaml_target
    self._creds_yaml = creds_target
    self._watched_paths = watched
    self._cached_config = cfg
    self._cached_sig = tuple(_stat_sig(p) for p in watched)
    return cfg

  def _get_locked(self, *, force_reload: bool = False) -> AppConfig:
    if not force_reload and self._cached_config is not None:
      cur_sig = tuple(_stat_sig(p) for p in self._watched_paths)
      if cur_sig == self._cached_sig:
        return self._cached_config
    return self._reload_locked()

  def get(self, *, force_reload: bool = False) -> AppConfig:
    """Return cached `AppConfig`, reloading only when disk files change."""
    with self._lock:
      return self._get_locked(force_reload=force_reload)

  def _require_account_and_creds_path(
    self, account_id: str
  ) -> tuple[AppConfig, UserAccount, Path]:
    cfg = self._get_locked()
    acct = cfg.account_by_id(account_id)
    if acct is None:
      raise KeyError(f"Unknown account {account_id!r}.")
    creds_path = self._creds_yaml or cfg.resolve_path(cfg.credentials_file)
    if not creds_path.is_file():
      raise FileNotFoundError(f"Credentials file not found: {creds_path}")
    return cfg, acct, creds_path

  @staticmethod
  def _load_account_entry(
    creds_path: Path, account_id: str
  ) -> tuple[YAML, MutableMapping[str, object], MutableMapping[str, object]]:
    ryaml = _make_ruamel()
    doc = ryaml.load(creds_path.read_text(encoding="utf-8"))
    if not isinstance(doc, MutableMapping):
      raise ValueError(f"Expected YAML mapping in {creds_path}.")
    accounts_map = doc.get("accounts")
    if not isinstance(accounts_map, MutableMapping):
      raise ValueError(f"{creds_path}: missing `accounts:` mapping.")
    entry = accounts_map.get(account_id)
    if not isinstance(entry, MutableMapping):
      raise KeyError(f"Account {account_id!r} not found in {creds_path}.")
    return ryaml, doc, entry

  @staticmethod
  def _write_ruamel(ryaml: YAML, doc: object, path: Path) -> None:
    buf = StringIO()
    ryaml.dump(doc, buf)
    write_private_text(path, buf.getvalue())

  def _persist_account_web_password_locked(
    self, account_id: str, creds_path: Path, new_hash: str
  ) -> UserAccount:
    ryaml, doc, entry = self._load_account_entry(creds_path, account_id)
    entry["web_password_hash"] = DoubleQuotedScalarString(new_hash)
    entry.pop("web_password", None)
    entry.pop("password", None)
    self._write_ruamel(ryaml, doc, creds_path)
    reloaded = self._reload_locked()
    updated = reloaded.account_by_id(account_id)
    assert updated is not None
    return updated

  def change_account_web_password(
    self, account_id: str, current_password: str, new_password: str
  ) -> UserAccount:
    """Verify current password and store a new `scrypt$` hash.

    Checks the current password, validates length, and updates credentials.

    Raises:
      PermissionError: If `current_password` fails verification.
      ValueError: If `new_password` fails length rules or matches current.
      KeyError: If `account_id` does not exist.
    """
    with self._lock:
      _cfg, acct, _creds_path = self._require_account_and_creds_path(account_id)
      expected_old_hash = acct.web_password_hash

    if not verify_web_password(current_password, expected_old_hash):
      raise PermissionError("Current password is incorrect.")
    validate_new_web_password(new_password)
    if hmac.compare_digest(
      new_password.encode("utf-8"), current_password.encode("utf-8")
    ):
      raise ValueError(
        "New password must be different from your current password."
      )
    new_hash = hash_web_password(new_password)

    with self._lock:
      _cfg2, cur_acct, creds_path = self._require_account_and_creds_path(
        account_id
      )
      if cur_acct.web_password_hash != expected_old_hash:
        raise RuntimeError(
          "Account password changed concurrently; please retry."
        )
      return self._persist_account_web_password_locked(
        account_id, creds_path, new_hash
      )

  def set_account_web_password(
    self, account_id: str, new_password: str
  ) -> UserAccount:
    """Validate and store a new `scrypt$` hash after reset verification.

    Raises:
      ValueError: If `new_password` fails length rules.
      KeyError: If `account_id` does not exist.
    """
    validate_new_web_password(new_password)
    with self._lock:
      _cfg, acct, _creds_path = self._require_account_and_creds_path(account_id)
      expected_old_hash = acct.web_password_hash

    new_hash = hash_web_password(new_password)

    with self._lock:
      _cfg2, cur_acct, creds_path = self._require_account_and_creds_path(
        account_id
      )
      if cur_acct.web_password_hash != expected_old_hash:
        raise RuntimeError(
          "Account password changed concurrently; please retry."
        )
      return self._persist_account_web_password_locked(
        account_id, creds_path, new_hash
      )

  def regenerate_account_stream_credentials(
    self, account_id: str
  ) -> UserAccount:
    """Rotate both 8-char `xtream_username` and `xtream_password` atomically."""
    with self._lock:
      cfg, acct, creds_path = self._require_account_and_creds_path(account_id)
      used_users = {a.xtream_username for a in cfg.accounts}
      new_user = generate_stream_credential(exclude=used_users)
      new_pass = generate_stream_credential(exclude={acct.xtream_password})
      ryaml, doc, entry = self._load_account_entry(creds_path, account_id)
      entry["xtream_username"] = DoubleQuotedScalarString(new_user)
      entry["xtream_password"] = DoubleQuotedScalarString(new_pass)
      self._write_ruamel(ryaml, doc, creds_path)
      reloaded = self._reload_locked()
      updated = reloaded.account_by_id(account_id)
      assert updated is not None
      return updated

  def _update_account_field_locked(
    self, account_id: str, field_name: str, value: str | bool | None
  ) -> UserAccount:
    _cfg, _acct, creds_path = self._require_account_and_creds_path(account_id)
    ryaml, doc, entry = self._load_account_entry(creds_path, account_id)
    if isinstance(value, bool):
      entry[field_name] = value
    elif value:
      entry[field_name] = DoubleQuotedScalarString(value)
    else:
      entry.pop(field_name, None)
    self._write_ruamel(ryaml, doc, creds_path)
    reloaded = self._reload_locked()
    updated = reloaded.account_by_id(account_id)
    assert updated is not None
    return updated

  def set_account_xtream_lineup(
    self, account_id: str, lineup_key: str | None
  ) -> UserAccount:
    """Persist an account's preferred Xtream API lineup in `credentials.yaml`.

    Passing `None` or an empty string clears any account override so the account
    tracks `pipeline.default_lineup`.

    Raises:
      KeyError: If `account_id` does not exist.
      ValueError: If `lineup_key` does not match any configured lineup.
    """
    with self._lock:
      cfg, _acct, _creds_path = self._require_account_and_creds_path(account_id)
      cleaned = (lineup_key or "").strip().lower()
      if cleaned and cleaned not in cfg.lineups:
        valid = ", ".join(cfg.lineups)
        raise ValueError(
          f"Unknown lineup {lineup_key!r}. Configured lineups: {valid}."
        )
      return self._update_account_field_locked(
        account_id, "lineup_id", cleaned or None
      )

  def set_account_logo_theme(
    self, account_id: str, logo_theme: str | None
  ) -> UserAccount:
    """Persist an account's preferred Xtream/XMLTV logo theme in YAML.

    Passing `None` or an empty string restores the server default (`dark`).
    """
    with self._lock:
      normalized = validate_logo_theme(logo_theme, account_id=account_id)
      return self._update_account_field_locked(
        account_id, "logo_theme", normalized
      )

  def set_account_prefix_channel_numbers(
    self, account_id: str, prefix_channel_numbers: bool | None
  ) -> UserAccount:
    """Persist an account's Xtream/M3U channel-number prefix flag in YAML.

    Passing `None` clears any override so it tracks the default (`true`).
    """
    with self._lock:
      normalized = validate_prefix_channel_numbers(
        prefix_channel_numbers, account_id=account_id
      )
      return self._update_account_field_locked(
        account_id, "prefix_channel_numbers", normalized
      )

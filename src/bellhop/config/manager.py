"""Mtime-aware `ConfigManager` caching `config.yaml` & `credentials.yaml`.

Avoids reparsing YAML across HTTP requests while automatically reloading when
either backing file changes on disk, and provides thread-safe mutations for
self-service account credentials and admin account CRUD/invite operations.
"""

from __future__ import annotations

import hmac
import threading
from collections.abc import MutableMapping
from dataclasses import replace
from io import StringIO
from pathlib import Path

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap
from ruamel.yaml.scalarstring import DoubleQuotedScalarString

from bellhop.common.accounts import (
  UserAccount,
  generate_locked_web_password_hash,
  generate_stream_credential,
  hash_web_password,
  is_last_admin,
  validate_account_id,
  validate_accounts_collection,
  validate_email,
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

_UNSET: object = object()
_CONCURRENT_PW_MSG = "Account password changed concurrently; please retry."


def _stat_sig(path: Path) -> tuple[str, int, int, int]:
  resolved = path.resolve()
  try:
    st = resolved.stat()
    return (
      str(resolved),
      int(st.st_ino),
      int(st.st_mtime_ns),
      int(st.st_size),
    )
  except OSError:
    return (str(resolved), -1, -1, -1)


def _parse_str(value: object, *, field_name: str, default: str) -> str:
  if value is _UNSET:
    return default
  if isinstance(value, str):
    return value
  raise ValueError(f"`{field_name}` must be a string.")


def _parse_opt_str(
  value: object, *, field_name: str, default: str | None
) -> str | None:
  if value is _UNSET:
    return default
  if value is None or isinstance(value, str):
    return value
  raise ValueError(f"`{field_name}` must be a string or null.")


def _apply_account_fields_to_entry(
  entry: MutableMapping[str, object],
  candidate: UserAccount,
  *,
  include_auth_fields: bool = False,
) -> None:
  entry["email"] = DoubleQuotedScalarString(candidate.email)
  if include_auth_fields:
    entry["web_password_hash"] = DoubleQuotedScalarString(
      candidate.web_password_hash
    )
    entry["xtream_username"] = DoubleQuotedScalarString(
      candidate.xtream_username
    )
    entry["xtream_password"] = DoubleQuotedScalarString(
      candidate.xtream_password
    )
  entry["upstream_username"] = DoubleQuotedScalarString(
    candidate.upstream_username
  )
  entry["upstream_password"] = DoubleQuotedScalarString(
    candidate.upstream_password
  )
  if candidate.pipeline:
    entry["pipeline"] = True
  else:
    entry.pop("pipeline", None)
  if candidate.lineup_id:
    entry["lineup_id"] = DoubleQuotedScalarString(candidate.lineup_id)
  else:
    entry.pop("lineup_id", None)
  if candidate.logo_theme:
    entry["logo_theme"] = DoubleQuotedScalarString(candidate.logo_theme)
  else:
    entry.pop("logo_theme", None)
  if candidate.prefix_channel_numbers is not None:
    entry["prefix_channel_numbers"] = candidate.prefix_channel_numbers
  else:
    entry.pop("prefix_channel_numbers", None)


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
    self._cached_sig: tuple[tuple[str, int, int, int], ...] = ()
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

  def _require_creds_path_locked(self, cfg: AppConfig) -> Path:
    creds_path = self._creds_yaml or cfg.resolve_path(cfg.credentials_file)
    if not creds_path.is_file():
      raise FileNotFoundError(f"Credentials file not found: {creds_path}")
    return creds_path

  def _require_account_and_creds_path(
    self, account_id: str
  ) -> tuple[AppConfig, UserAccount, Path]:
    cfg = self._get_locked()
    acct = cfg.account_by_id(account_id)
    if acct is None:
      raise KeyError(f"Unknown account {account_id!r}.")
    return cfg, acct, self._require_creds_path_locked(cfg)

  @staticmethod
  def _load_credentials_doc(
    creds_path: Path,
  ) -> tuple[YAML, MutableMapping[str, object], MutableMapping[str, object]]:
    ryaml = _make_ruamel()
    doc = ryaml.load(creds_path.read_text(encoding="utf-8"))
    if not isinstance(doc, MutableMapping):
      raise ValueError(f"Expected YAML mapping in {creds_path}.")
    accounts_map = doc.get("accounts")
    if not isinstance(accounts_map, MutableMapping):
      raise ValueError(f"{creds_path}: missing `accounts:` mapping.")
    return ryaml, doc, accounts_map

  @classmethod
  def _load_account_entry(
    cls, creds_path: Path, account_id: str
  ) -> tuple[
    YAML,
    MutableMapping[str, object],
    MutableMapping[str, object],
    MutableMapping[str, object],
  ]:
    ryaml, doc, accounts_map = cls._load_credentials_doc(creds_path)
    entry = accounts_map.get(account_id)
    if not isinstance(entry, MutableMapping):
      raise KeyError(f"Account {account_id!r} not found in {creds_path}.")
    return ryaml, doc, accounts_map, entry

  @staticmethod
  def _write_ruamel(ryaml: YAML, doc: object, path: Path) -> None:
    buf = StringIO()
    ryaml.dump(doc, buf)
    write_private_text(path, buf.getvalue())

  def _commit_account_locked(
    self, ryaml: YAML, doc: object, creds_path: Path, account_id: str
  ) -> UserAccount:
    self._write_ruamel(ryaml, doc, creds_path)
    reloaded = self._reload_locked()
    updated = reloaded.account_by_id(account_id)
    assert updated is not None
    return updated

  @staticmethod
  def _materialize_implicit_admin(
    cfg: AppConfig,
    accounts_map: MutableMapping[str, object],
    *,
    exclude_account_id: str,
  ) -> None:
    """Persist `pipeline: true` on `accounts[0]` before first explicit admin."""
    if not cfg.accounts or any(a.pipeline for a in cfg.accounts):
      return
    implicit_id = cfg.accounts[0].account_id
    if implicit_id == exclude_account_id:
      return
    implicit_entry = accounts_map.get(implicit_id)
    if isinstance(implicit_entry, MutableMapping):
      implicit_entry["pipeline"] = True

  def _persist_account_web_password_locked(
    self, account_id: str, creds_path: Path, new_hash: str
  ) -> UserAccount:
    ryaml, doc, _accounts_map, entry = self._load_account_entry(
      creds_path, account_id
    )
    entry["web_password_hash"] = DoubleQuotedScalarString(new_hash)
    entry.pop("web_password", None)
    entry.pop("password", None)
    return self._commit_account_locked(ryaml, doc, creds_path, account_id)

  def change_account_web_password(
    self, account_id: str, current_password: str, new_password: str
  ) -> UserAccount:
    """Verify current password and store a new `scrypt$` hash.

    Checks the current password, validates length, and updates credentials.

    Raises:
      PermissionError: If `current_password` fails verification.
      ValueError: If `new_password` fails length rules or matches current.
      KeyError: If `account_id` does not exist.
      RuntimeError: If the stored password hash changed concurrently.
    """
    with self._lock:
      _cfg, acct, _creds_path = self._require_account_and_creds_path(account_id)
      expected_old_hash = acct.web_password_hash
      canonical_id = acct.account_id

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
        canonical_id
      )
      if cur_acct.web_password_hash != expected_old_hash:
        raise RuntimeError(_CONCURRENT_PW_MSG)
      return self._persist_account_web_password_locked(
        cur_acct.account_id, creds_path, new_hash
      )

  def set_account_web_password(
    self, account_id: str, new_password: str
  ) -> UserAccount:
    """Validate and store a new `scrypt$` hash after reset verification.

    Raises:
      ValueError: If `new_password` fails length rules.
      KeyError: If `account_id` does not exist.
      RuntimeError: If the stored password hash changed concurrently.
    """
    validate_new_web_password(new_password)
    with self._lock:
      _cfg, acct, _creds_path = self._require_account_and_creds_path(account_id)
      expected_old_hash = acct.web_password_hash
      canonical_id = acct.account_id

    new_hash = hash_web_password(new_password)

    with self._lock:
      _cfg2, cur_acct, creds_path = self._require_account_and_creds_path(
        canonical_id
      )
      if cur_acct.web_password_hash != expected_old_hash:
        raise RuntimeError(_CONCURRENT_PW_MSG)
      return self._persist_account_web_password_locked(
        cur_acct.account_id, creds_path, new_hash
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
      ryaml, doc, _accounts_map, entry = self._load_account_entry(
        creds_path, acct.account_id
      )
      entry["xtream_username"] = DoubleQuotedScalarString(new_user)
      entry["xtream_password"] = DoubleQuotedScalarString(new_pass)
      return self._commit_account_locked(
        ryaml, doc, creds_path, acct.account_id
      )

  def _update_account_field_locked(
    self, account_id: str, field_name: str, value: str | bool | None
  ) -> UserAccount:
    _cfg, acct, creds_path = self._require_account_and_creds_path(account_id)
    ryaml, doc, _accounts_map, entry = self._load_account_entry(
      creds_path, acct.account_id
    )
    if isinstance(value, bool):
      entry[field_name] = value
    elif value:
      entry[field_name] = DoubleQuotedScalarString(value)
    else:
      entry.pop(field_name, None)
    return self._commit_account_locked(ryaml, doc, creds_path, acct.account_id)

  @staticmethod
  def _validate_lineup_override(cfg: AppConfig, raw: str | None) -> str | None:
    cleaned = (raw or "").strip().lower()
    if cleaned and cleaned not in cfg.lineups:
      valid = ", ".join(cfg.lineups)
      raise ValueError(f"Unknown lineup {raw!r}. Configured lineups: {valid}.")
    return cleaned or None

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
      cfg, acct, creds_path = self._require_account_and_creds_path(account_id)
      normalized = self._validate_lineup_override(cfg, lineup_key)
      ryaml, doc, _accounts_map, entry = self._load_account_entry(
        creds_path, acct.account_id
      )
      if normalized:
        entry["lineup_id"] = DoubleQuotedScalarString(normalized)
      else:
        entry.pop("lineup_id", None)
      return self._commit_account_locked(
        ryaml, doc, creds_path, acct.account_id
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

  def create_account(
    self,
    *,
    account_id: str,
    email: str,
    upstream_username: str,
    upstream_password: str,
    pipeline: bool = False,
    lineup_id: str | None = None,
    logo_theme: str | None = None,
    prefix_channel_numbers: bool | None = None,
    web_password_hash: str | None = None,
  ) -> UserAccount:
    """Create and persist a new account in `credentials.yaml`.

    Validates the entire resulting account collection before writing disk.
    """
    aid = validate_account_id(account_id)
    norm_email = validate_email(email, account_id=aid)
    norm_logo = validate_logo_theme(logo_theme, account_id=aid)
    norm_prefix = validate_prefix_channel_numbers(
      prefix_channel_numbers, account_id=aid
    )
    pw_hash = web_password_hash or generate_locked_web_password_hash()

    with self._lock:
      cfg = self._get_locked()
      creds_path = self._require_creds_path_locked(cfg)
      norm_lineup = self._validate_lineup_override(cfg, lineup_id)
      used_xt_users = {a.xtream_username for a in cfg.accounts}
      xt_user = generate_stream_credential(exclude=used_xt_users)
      xt_pass = generate_stream_credential(exclude={xt_user})

      candidate = UserAccount(
        account_id=aid,
        email=norm_email,
        web_password_hash=pw_hash,
        xtream_username=xt_user,
        xtream_password=xt_pass,
        upstream_username=upstream_username.strip(),
        upstream_password=upstream_password,
        pipeline=bool(pipeline),
        lineup_id=norm_lineup,
        logo_theme=norm_logo,
        prefix_channel_numbers=norm_prefix,
      )
      validate_accounts_collection(
        [*cfg.accounts, candidate], require_non_empty=True
      )

      ryaml, doc, accounts_map = self._load_credentials_doc(creds_path)
      if candidate.pipeline:
        self._materialize_implicit_admin(
          cfg, accounts_map, exclude_account_id=aid
        )
      entry = CommentedMap()
      _apply_account_fields_to_entry(entry, candidate, include_auth_fields=True)
      accounts_map[aid] = entry
      return self._commit_account_locked(ryaml, doc, creds_path, aid)

  def update_account(
    self,
    account_id: str,
    *,
    email: str | object = _UNSET,
    upstream_username: str | object = _UNSET,
    upstream_password: str | None | object = _UNSET,
    pipeline: bool | object = _UNSET,
    lineup_id: str | None | object = _UNSET,
    logo_theme: str | None | object = _UNSET,
    prefix_channel_numbers: bool | None | object = _UNSET,
  ) -> tuple[UserAccount, bool]:
    """Update account fields atomically; return `(updated, upstream_changed)`.

    Blank or `None` `upstream_password` retains the stored password.
    """
    with self._lock:
      cfg, acct, creds_path = self._require_account_and_creds_path(account_id)
      raw_email = _parse_str(email, field_name="email", default=acct.email)
      new_email = (
        validate_email(raw_email, account_id=acct.account_id)
        if email is not _UNSET
        else acct.email
      )
      new_up_user = _parse_str(
        upstream_username,
        field_name="upstream_username",
        default=acct.upstream_username,
      ).strip()
      raw_up_pass = _parse_opt_str(
        upstream_password,
        field_name="upstream_password",
        default=acct.upstream_password,
      )
      new_up_pass = raw_up_pass or acct.upstream_password

      if pipeline is _UNSET:
        new_pipeline = acct.pipeline
      elif isinstance(pipeline, bool):
        new_pipeline = pipeline
      else:
        raise ValueError("`pipeline` must be a boolean.")

      if (
        pipeline is not _UNSET
        and not new_pipeline
        and is_last_admin(acct, cfg.accounts)
      ):
        raise ValueError(
          "Cannot remove Admin / Pipeline role from the last admin account."
        )

      raw_lineup = _parse_opt_str(
        lineup_id, field_name="lineup_id", default=acct.lineup_id
      )
      new_lineup = (
        self._validate_lineup_override(cfg, raw_lineup)
        if lineup_id is not _UNSET
        else acct.lineup_id
      )
      raw_logo = _parse_opt_str(
        logo_theme, field_name="logo_theme", default=acct.logo_theme
      )
      new_logo = (
        validate_logo_theme(raw_logo, account_id=acct.account_id)
        if logo_theme is not _UNSET
        else acct.logo_theme
      )
      new_prefix = (
        acct.prefix_channel_numbers
        if prefix_channel_numbers is _UNSET
        else validate_prefix_channel_numbers(
          prefix_channel_numbers, account_id=acct.account_id
        )
      )

      candidate = replace(
        acct,
        email=new_email,
        upstream_username=new_up_user,
        upstream_password=new_up_pass,
        pipeline=new_pipeline,
        lineup_id=new_lineup,
        logo_theme=new_logo,
        prefix_channel_numbers=new_prefix,
      )
      candidate_all = [
        candidate if a.account_id == acct.account_id else a
        for a in cfg.accounts
      ]
      validate_accounts_collection(candidate_all, require_non_empty=True)

      upstream_changed = (
        candidate.upstream_username != acct.upstream_username
        or candidate.upstream_password != acct.upstream_password
      )

      ryaml, doc, accounts_map, entry = self._load_account_entry(
        creds_path, acct.account_id
      )
      if pipeline is True:
        self._materialize_implicit_admin(
          cfg, accounts_map, exclude_account_id=acct.account_id
        )
      _apply_account_fields_to_entry(entry, candidate)
      updated = self._commit_account_locked(
        ryaml, doc, creds_path, acct.account_id
      )
      return updated, upstream_changed

  def rotate_invite_lock_password(
    self,
    account_id: str,
    *,
    expected_old_hash: str | None = None,
  ) -> UserAccount:
    """Replace an account's hash with a random value, invalidating invites."""
    new_hash = generate_locked_web_password_hash()
    with self._lock:
      _cfg, acct, creds_path = self._require_account_and_creds_path(account_id)
      if (
        expected_old_hash is not None
        and acct.web_password_hash != expected_old_hash
      ):
        raise RuntimeError(_CONCURRENT_PW_MSG)
      return self._persist_account_web_password_locked(
        acct.account_id, creds_path, new_hash
      )

  def delete_account(
    self, account_id: str, *, acting_account_id: str | None = None
  ) -> UserAccount:
    """Delete an account from `credentials.yaml`, enforcing safety guards."""
    with self._lock:
      cfg, acct, creds_path = self._require_account_and_creds_path(account_id)
      if acting_account_id and acct.account_id == acting_account_id:
        raise ValueError("Cannot delete your own active account.")
      if len(cfg.accounts) <= 1:
        raise ValueError("Cannot delete the last remaining account.")
      if is_last_admin(acct, cfg.accounts):
        raise ValueError("Cannot delete the last admin account.")
      remaining = [a for a in cfg.accounts if a.account_id != acct.account_id]
      validate_accounts_collection(remaining, require_non_empty=True)

      ryaml, doc, accounts_map = self._load_credentials_doc(creds_path)
      accounts_map.pop(acct.account_id, None)
      self._write_ruamel(ryaml, doc, creds_path)
      self._reload_locked()
      return acct

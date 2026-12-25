"""Runtime account activity and pending-invite persistence store.

Stores ephemeral login, invite-lifecycle, and last-redirected-channel telemetry
in owner-only `cache/account_activity.json` so high-churn runtime metadata
never modifies declarative `credentials.yaml` or triggers config reloads.
"""

from __future__ import annotations

import contextlib
import json
import os
import stat
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from bellhop.common.file_utils import chmod_private_file, write_private_text
from bellhop.common.text_utils import opt_int

__all__ = [
  "ACCOUNT_ACTIVITY_FILENAME",
  "AccountActivityRecord",
  "AccountActivityStore",
]

ACCOUNT_ACTIVITY_FILENAME = "account_activity.json"
_MAX_CHANNEL_LABEL_LEN = 120
_MAX_ACTIVITY_FILE_BYTES = 256 * 1024


@dataclass(slots=True, frozen=True)
class AccountActivityRecord:
  """Runtime login, pending-invite, and last-redirect snapshot per account."""

  last_login_at: int | None = None
  invite_pending: bool = False
  invite_sent_at: int | None = None
  invite_expires_at: int | None = None
  last_xtream_channel: str | None = None
  last_xtream_at: int | None = None

  def to_dict(self) -> dict[str, Any]:
    return {
      "last_login_at": self.last_login_at,
      "invite_pending": self.invite_pending,
      "invite_sent_at": self.invite_sent_at,
      "invite_expires_at": self.invite_expires_at,
      "last_xtream_channel": self.last_xtream_channel,
      "last_xtream_at": self.last_xtream_at,
    }

  @classmethod
  def from_dict(cls, raw: object) -> AccountActivityRecord:
    if not isinstance(raw, dict):
      return cls()
    last_login = opt_int(raw.get("last_login_at"))
    inv_sent = opt_int(raw.get("invite_sent_at"))
    inv_exp = opt_int(raw.get("invite_expires_at"))
    last_xt_at = opt_int(raw.get("last_xtream_at"))
    raw_ch = raw.get("last_xtream_channel")
    last_ch = (
      raw_ch.strip()[:_MAX_CHANNEL_LABEL_LEN] or None
      if isinstance(raw_ch, str)
      else None
    )
    return cls(
      last_login_at=last_login if last_login and last_login > 0 else None,
      invite_pending=bool(raw.get("invite_pending", False)),
      invite_sent_at=inv_sent if inv_sent and inv_sent > 0 else None,
      invite_expires_at=inv_exp if inv_exp and inv_exp > 0 else None,
      last_xtream_channel=last_ch,
      last_xtream_at=last_xt_at if last_xt_at and last_xt_at > 0 else None,
    )

  def is_empty(self) -> bool:
    return (
      self.last_login_at is None
      and not self.invite_pending
      and self.invite_sent_at is None
      and self.invite_expires_at is None
      and self.last_xtream_channel is None
      and self.last_xtream_at is None
    )


def _read_regular_private_json(path: Path) -> object | None:
  flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
  fd = os.open(str(path), flags)
  try:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_ACTIVITY_FILE_BYTES:
      return None
    chunks: list[bytes] = []
    remaining = _MAX_ACTIVITY_FILE_BYTES + 1
    while remaining > 0:
      buf = os.read(fd, min(65536, remaining))
      if not buf:
        break
      chunks.append(buf)
      remaining -= len(buf)
    raw_bytes = b"".join(chunks)
    if len(raw_bytes) > _MAX_ACTIVITY_FILE_BYTES:
      return None
    loaded_obj: object = json.loads(raw_bytes.decode("utf-8"))
    return loaded_obj
  finally:
    os.close(fd)


class AccountActivityStore:
  """Thread-safe JSON store backing login, invite, and redirect telemetry."""

  def __init__(
    self,
    path: Path | None = None,
    *,
    max_accounts: int = 512,
  ) -> None:
    self.path = path
    self._max_accounts = max(1, int(max_accounts))
    self._lock = threading.RLock()
    self._entries: dict[str, AccountActivityRecord] = {}
    self._sig: tuple[int, int, int] | None = None

  def _sync_from_disk_locked(self) -> None:
    path = self.path
    if path is None:
      return
    try:
      st = path.lstat()
    except FileNotFoundError:
      self._entries = {}
      self._sig = None
      return
    except OSError:
      return
    if not stat.S_ISREG(st.st_mode):
      return
    sig = (int(st.st_ino), int(st.st_mtime_ns), int(st.st_size))
    if self._sig == sig:
      return
    try:
      chmod_private_file(path)
      raw = _read_regular_private_json(path)
    except (OSError, ValueError):
      self._sig = sig
      return
    if isinstance(raw, dict):
      acct_map = raw.get("accounts")
      if isinstance(acct_map, dict):
        loaded: dict[str, AccountActivityRecord] = {}
        for aid, val in acct_map.items():
          if isinstance(aid, str) and aid.strip():
            rec = AccountActivityRecord.from_dict(val)
            if not rec.is_empty():
              loaded[aid.strip()] = rec
        self._entries = loaded
    self._sig = sig

  def _prune_locked(self) -> None:
    while len(self._entries) > self._max_accounts:
      oldest = next(iter(self._entries))
      self._entries.pop(oldest, None)

  def _save_locked(self) -> None:
    path = self.path
    if path is None:
      return
    payload = {
      "v": 1,
      "accounts": {aid: rec.to_dict() for aid, rec in self._entries.items()},
    }
    with contextlib.suppress(OSError):
      write_private_text(
        path, json.dumps(payload, separators=(",", ":"), ensure_ascii=True)
      )
      st = path.lstat()
      self._sig = (int(st.st_ino), int(st.st_mtime_ns), int(st.st_size))

  def _update(
    self,
    account_id: str,
    updater: Callable[[AccountActivityRecord], AccountActivityRecord],
  ) -> AccountActivityRecord:
    aid = account_id.strip()
    if not aid:
      return AccountActivityRecord()
    with self._lock:
      self._sync_from_disk_locked()
      prev = self._entries.pop(aid, AccountActivityRecord())
      updated = updater(prev)
      self._entries[aid] = updated
      self._prune_locked()
      self._save_locked()
      return updated

  def get(self, account_id: str) -> AccountActivityRecord:
    """Return the current activity record for `account_id`."""
    aid = account_id.strip()
    if not aid:
      return AccountActivityRecord()
    with self._lock:
      self._sync_from_disk_locked()
      return self._entries.get(aid, AccountActivityRecord())

  def snapshot(self) -> dict[str, AccountActivityRecord]:
    """Return a shallow copy of all tracked account activity records."""
    with self._lock:
      self._sync_from_disk_locked()
      return dict(self._entries)

  def record_login(
    self, account_id: str, *, now_ts: int
  ) -> AccountActivityRecord:
    """Record a successful Web Guide login and clear any pending invite."""
    return self._update(
      account_id,
      lambda prev: replace(
        prev,
        last_login_at=int(now_ts),
        invite_pending=False,
        invite_sent_at=None,
        invite_expires_at=None,
      ),
    )

  def record_invite(
    self, account_id: str, *, sent_at: int, expires_at: int
  ) -> AccountActivityRecord:
    """Mark `account_id` as pending invite acceptance with timestamps."""
    return self._update(
      account_id,
      lambda prev: replace(
        prev,
        invite_pending=True,
        invite_sent_at=int(sent_at),
        invite_expires_at=int(expires_at),
      ),
    )

  def record_xtream_redirect(
    self, account_id: str, channel_label: str, *, now_ts: int
  ) -> None:
    """Record the latest redirected Xtream channel hint for `account_id`."""
    cleaned = channel_label.strip()[:_MAX_CHANNEL_LABEL_LEN] or None
    if cleaned is None:
      return
    self._update(
      account_id,
      lambda prev: replace(
        prev,
        last_xtream_channel=cleaned,
        last_xtream_at=int(now_ts),
      ),
    )

  def delete(self, account_id: str) -> None:
    """Remove persisted activity state for a deleted account."""
    aid = account_id.strip()
    if not aid:
      return
    with self._lock:
      self._sync_from_disk_locked()
      if aid in self._entries:
        self._entries.pop(aid, None)
        self._save_locked()

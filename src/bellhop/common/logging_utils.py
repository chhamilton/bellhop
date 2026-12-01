"""Structured error, access, and security audit logging with SIGHUP reopen.

Provides three configurable log streams (`error`, `access`, `audit`) writing to
`stderr`, `stdout`, `none`, or owner-only (`0o600` / `0o700`) log files via
`WatchedFileHandler` that automatically reopen on external `logrotate` moves
and explicit `SIGHUP` signals. Kept in `bellhop.common` with stdlib-only
dependencies so all domain packages can emit audit and HTTP access records.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import ipaddress
import logging
import logging.handlers
import os
import re
import signal
import stat
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from bellhop.common.file_utils import PRIVATE_FILE_MODE, ensure_private_dir

__all__ = [
  "ACCESS_LOGGER_NAME",
  "AUDIT_LOGGER_NAME",
  "VALID_LOG_LEVELS",
  "BellhopLogManager",
  "LogStreamName",
  "LoggingConfig",
  "canonicalize_log_ip",
  "emit_audit_event",
  "setup_logging",
]

ACCESS_LOGGER_NAME = "bellhop.access"
AUDIT_LOGGER_NAME = "bellhop.audit"

VALID_LOG_LEVELS: tuple[str, ...] = ("debug", "info", "warning", "error")

_LEVEL_MAP: dict[str, int] = {
  "debug": logging.DEBUG,
  "info": logging.INFO,
  "warning": logging.WARNING,
  "error": logging.ERROR,
}
_ACCESS_VERBOSITY_LEVELS: dict[str, int] = {
  "errors": logging.WARNING,
  "normal": logging.INFO,
  "verbose": logging.DEBUG,
}
_AUDIT_VERBOSITY_LEVELS: dict[str, int] = {
  "failures": logging.WARNING,
  "all": logging.INFO,
}
_SENSITIVE_AUDIT_OK_EVENTS: frozenset[str] = frozenset(
  {"password_changed", "password_reset", "stream_creds_rotated"}
)
_DISABLED_DESTS: frozenset[str] = frozenset(
  {"", "none", "null", "off", "false"}
)
_SAFE_AUDIT_TOKEN_RE = re.compile(r"[^A-Za-z0-9_.:-]+")
_SAFE_AUDIT_SURFACE_RE = re.compile(r"[^a-z0-9_]+")
_SINGLE_LINE_UNSAFE_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")
_MULTILINE_UNSAFE_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029]+")

_audit_logger = logging.getLogger(AUDIT_LOGGER_NAME)

LogStreamName = Literal["error", "access", "audit"]
StreamDestination = Literal["stderr", "stdout", "none"] | Path

_active_manager: BellhopLogManager | None = None


def _sanitize_audit_token(raw: str, *, fallback: str = "unknown") -> str:
  cleaned = _SAFE_AUDIT_TOKEN_RE.sub("_", raw.strip()).strip("_")
  return cleaned or fallback


def _sanitize_audit_surface(raw: str) -> str:
  cleaned = _SAFE_AUDIT_SURFACE_RE.sub("_", raw.strip().lower()).strip("_")
  return cleaned or "server"


def canonicalize_log_ip(raw: str | None) -> str:
  """Return a canonical IPv4/IPv6 literal without `%zone`, or `'unknown'`."""
  head = (raw or "").strip().split("%", 1)[0]
  if not head:
    return "unknown"
  try:
    addr = ipaddress.ip_address(head)
  except ValueError:
    return "unknown"
  if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
    return str(addr.ipv4_mapped)
  return str(addr)


@dataclass(slots=True)
class LoggingConfig:
  """Declarative logging destinations and verbosity for Bellhop."""

  level: str = "info"
  access_verbosity: str = "normal"
  audit_verbosity: str = "failures"
  error: str = "stderr"
  access: str = "none"
  audit: str = "stderr"

  def __post_init__(self) -> None:
    self.level = self.level.strip().lower()
    self.access_verbosity = self.access_verbosity.strip().lower()
    self.audit_verbosity = self.audit_verbosity.strip().lower()
    self.error = str(self.error).strip()
    self.access = str(self.access).strip()
    self.audit = str(self.audit).strip()

  def validate(self) -> None:
    """Validate logging levels and destination strings."""
    if self.level not in _LEVEL_MAP:
      allowed = ", ".join(VALID_LOG_LEVELS)
      raise ValueError(
        f"`logging.level` must be one of {allowed} (got {self.level!r})."
      )
    if self.access_verbosity not in _ACCESS_VERBOSITY_LEVELS:
      allowed = ", ".join(sorted(_ACCESS_VERBOSITY_LEVELS))
      raise ValueError(
        "`logging.access_verbosity` must be one of "
        f"{allowed} (got {self.access_verbosity!r})."
      )
    if self.audit_verbosity not in _AUDIT_VERBOSITY_LEVELS:
      allowed = ", ".join(sorted(_AUDIT_VERBOSITY_LEVELS))
      raise ValueError(
        "`logging.audit_verbosity` must be one of "
        f"{allowed} (got {self.audit_verbosity!r})."
      )
    for name in ("error", "access", "audit"):
      raw = str(getattr(self, name))
      if any(ord(ch) < 0x20 or ord(ch) in {0x7F} for ch in raw):
        raise ValueError(
          f"`logging.{name}` must not contain control characters."
        )

  def resolve_destination(
    self,
    stream: LogStreamName,
    *,
    log_dir: Path,
    project_root: Path,
  ) -> StreamDestination:
    """Resolve `stream` (`stderr`/`stdout`/`none`/`file`/path) lexically."""
    val = str(getattr(self, stream)).strip()
    low = val.lower()
    if low in _DISABLED_DESTS:
      return "none"
    if low == "stderr":
      return "stderr"
    if low == "stdout":
      return "stdout"
    resolved_log_dir = (
      log_dir
      if log_dir.is_absolute()
      else Path(os.path.abspath(project_root / log_dir))
    )
    if low == "file":
      return resolved_log_dir / f"{stream}.log"
    cand = Path(val)
    if cand.is_absolute():
      return cand
    if cand.parent == Path("."):
      return Path(os.path.abspath(resolved_log_dir / cand))
    return Path(os.path.abspath(project_root / cand))


class UtcIsoFormatter(logging.Formatter):
  """UTC ISO-8601 formatter stripping unsafe control & separator characters."""

  converter = staticmethod(time.gmtime)
  default_time_format = "%Y-%m-%dT%H:%M:%SZ"
  default_msec_format = None

  def __init__(self, fmt: str, *, single_line: bool = False) -> None:
    super().__init__(fmt)
    self._single_line = single_line

  def format(self, record: logging.LogRecord) -> str:
    rendered = super().format(record)
    pattern = (
      _SINGLE_LINE_UNSAFE_RE if self._single_line else _MULTILINE_UNSAFE_RE
    )
    return pattern.sub(" ", rendered)


class ReopenableFileHandler(logging.handlers.WatchedFileHandler):
  """`WatchedFileHandler` enforcing `0o600`/`0o700` and explicit reopen."""

  def _open(self) -> io.TextIOWrapper:
    target = Path(self.baseFilename)
    if target.is_symlink():
      raise OSError(f"Refusing to open symlink log file: {target}")
    ensure_private_dir(target.parent)
    flags = (
      os.O_WRONLY
      | os.O_CREAT
      | os.O_APPEND
      | getattr(os, "O_NOFOLLOW", 0)
      | getattr(os, "O_NONBLOCK", 0)
    )
    fd = os.open(str(target), flags, PRIVATE_FILE_MODE)
    try:
      st = os.fstat(fd)
      if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
        raise OSError(f"Refusing non-regular or hardlinked log file: {target}")
      try:
        os.fchmod(fd, PRIVATE_FILE_MODE)
      except OSError:
        if stat.S_IMODE(st.st_mode) & 0o077:
          raise
      with contextlib.suppress(OSError):
        os.set_blocking(fd, True)
      return os.fdopen(fd, mode="a", encoding=self.encoding or "utf-8")
    except BaseException:
      with contextlib.suppress(OSError):
        os.close(fd)
      raise

  def reopen(self) -> None:
    """Flush, close, and reopen the log file descriptor (`SIGHUP` target)."""
    self.acquire()
    try:
      if self.stream is None:
        self.stream = self._open()
        self._statstream()
      else:
        self.dev = -1
        self.ino = -1
        self.reopenIfNeeded()
    finally:
      self.release()


@dataclass(slots=True)
class BellhopLogManager:
  """Lifecycle & `SIGHUP` handle for configured Bellhop logging streams."""

  config: LoggingConfig = field(default_factory=LoggingConfig)
  _handlers: list[tuple[logging.Logger, logging.Handler]] = field(
    default_factory=list
  )
  _file_handlers: list[ReopenableFileHandler] = field(default_factory=list)
  _saved_states: list[tuple[logging.Logger, int, bool, bool]] = field(
    default_factory=list
  )
  _loop: asyncio.AbstractEventLoop | None = None
  _sighup_sig: int | None = None
  _closed: bool = False

  def __enter__(self) -> BellhopLogManager:
    return self

  def __exit__(self, *_exc: object) -> None:
    self.close()

  def _on_sighup(self) -> None:
    count = self.reopen_files()
    logging.getLogger("bellhop.serve").info(
      "Received SIGHUP; reopened %d log file(s).", count
    )

  def reopen_files(self) -> int:
    """Reopen active file-backed log handlers and return unique file count."""
    if self._closed:
      return 0
    reopened_paths: set[str] = set()
    failed: list[tuple[str, str]] = []
    for fh in self._file_handlers:
      try:
        fh.reopen()
      except OSError as exc:
        failed.append((fh.baseFilename, str(exc)))
      else:
        reopened_paths.add(fh.baseFilename)
    for path, err_msg in failed:
      logging.getLogger("bellhop.serve").warning(
        "Failed to reopen log file %s: %s", path, err_msg
      )
    return len(reopened_paths)

  def install_sighup_handler(self, loop: asyncio.AbstractEventLoop) -> None:
    """Register `SIGHUP` handler on `loop` to reopen file logs in place."""
    sighup = getattr(signal, "SIGHUP", None)
    if sighup is None or self._closed or self._sighup_sig is not None:
      return
    try:
      loop.add_signal_handler(int(sighup), self._on_sighup)
    except (NotImplementedError, RuntimeError):
      return
    self._loop = loop
    self._sighup_sig = int(sighup)

  def close(self) -> None:
    """Detach signal handlers, flush, close managed handlers, and restore."""
    global _active_manager
    if self._closed:
      return
    self._closed = True
    if _active_manager is self:
      _active_manager = None

    if self._sighup_sig is not None and self._loop is not None:
      with contextlib.suppress(NotImplementedError, RuntimeError):
        self._loop.remove_signal_handler(self._sighup_sig)
      self._sighup_sig = None
      self._loop = None

    seen_ids: set[int] = set()
    for logger_obj, handler in self._handlers:
      logger_obj.removeHandler(handler)
      hid = id(handler)
      if hid not in seen_ids:
        seen_ids.add(hid)
        with contextlib.suppress(Exception):
          handler.flush()
        with contextlib.suppress(Exception):
          handler.close()
    self._handlers.clear()
    self._file_handlers.clear()

    for lg, prev_level, prev_prop, prev_dis in self._saved_states:
      lg.setLevel(prev_level)
      lg.propagate = prev_prop
      lg.disabled = prev_dis
    self._saved_states.clear()


def _build_handler_for_destination(
  dest: StreamDestination,
  *,
  fmt: str,
  single_line: bool,
  handler_cache: dict[tuple[StreamDestination, str, bool], logging.Handler],
  file_handlers: list[ReopenableFileHandler],
) -> logging.Handler:
  cache_key = (dest, fmt, single_line)
  cached = handler_cache.get(cache_key)
  if cached is not None:
    return cached

  if dest == "none":
    handler: logging.Handler = logging.NullHandler()
  elif dest == "stderr":
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(UtcIsoFormatter(fmt, single_line=single_line))
  elif dest == "stdout":
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(UtcIsoFormatter(fmt, single_line=single_line))
  else:
    fh = ReopenableFileHandler(dest, encoding="utf-8")
    file_handlers.append(fh)
    handler = fh
    handler.setFormatter(UtcIsoFormatter(fmt, single_line=single_line))

  handler_cache[cache_key] = handler
  return handler


def setup_logging(
  config: LoggingConfig,
  *,
  log_dir: Path = Path("logs"),
  project_root: Path | None = None,
  third_party_debug: bool = False,
) -> BellhopLogManager:
  """Configure `error`, `access`, and `audit` logging streams from `config`."""
  global _active_manager
  config.validate()
  if _active_manager is not None:
    _active_manager.close()

  root_dir = Path(os.path.abspath(project_root or Path.cwd()))
  root_logger = logging.getLogger()
  bellhop_logger = logging.getLogger("bellhop")
  access_logger = logging.getLogger(ACCESS_LOGGER_NAME)
  audit_logger = logging.getLogger(AUDIT_LOGGER_NAME)

  saved_states = [
    (lg, lg.level, lg.propagate, lg.disabled)
    for lg in (root_logger, bellhop_logger, access_logger, audit_logger)
  ]

  error_level = _LEVEL_MAP[config.level]
  root_logger.setLevel(
    logging.DEBUG if third_party_debug else max(error_level, logging.WARNING)
  )

  managed: list[tuple[logging.Logger, logging.Handler]] = []
  file_handlers: list[ReopenableFileHandler] = []
  handler_cache: dict[tuple[StreamDestination, str, bool], logging.Handler] = {}

  stream_specs: tuple[
    tuple[LogStreamName, logging.Logger, int, str, bool], ...
  ] = (
    (
      "error",
      bellhop_logger,
      error_level,
      "%(asctime)s %(levelname)s %(name)s: %(message)s",
      False,
    ),
    (
      "access",
      access_logger,
      _ACCESS_VERBOSITY_LEVELS[config.access_verbosity],
      "%(asctime)s %(message)s",
      True,
    ),
    (
      "audit",
      audit_logger,
      _AUDIT_VERBOSITY_LEVELS[config.audit_verbosity],
      "%(asctime)s %(message)s",
      True,
    ),
  )

  try:
    for stream_name, lg, level_val, fmt, single_line in stream_specs:
      lg.propagate = False
      dest = config.resolve_destination(
        stream_name,
        log_dir=log_dir,
        project_root=root_dir,
      )
      if stream_name in {"access", "audit"} and dest == "none":
        lg.disabled = True
        lg.setLevel(level_val)
        continue
      lg.disabled = False
      lg.setLevel(level_val)
      handler = _build_handler_for_destination(
        dest,
        fmt=fmt,
        single_line=single_line,
        handler_cache=handler_cache,
        file_handlers=file_handlers,
      )
      lg.addHandler(handler)
      managed.append((lg, handler))
      if stream_name == "error" and handler not in root_logger.handlers:
        root_logger.addHandler(handler)
        managed.append((root_logger, handler))
  except BaseException:
    BellhopLogManager(
      config=config,
      _handlers=managed,
      _file_handlers=file_handlers,
      _saved_states=saved_states,
    ).close()
    raise

  mgr = BellhopLogManager(
    config=config,
    _handlers=managed,
    _file_handlers=file_handlers,
    _saved_states=saved_states,
  )
  _active_manager = mgr
  return mgr


def emit_audit_event(
  *,
  outcome: Literal["fail", "ok"],
  event: str,
  surface: str,
  ip: str,
  account_id: str = "",
) -> None:
  """Emit a fixed-schema security audit line on `bellhop.audit`."""
  clean_outcome: Literal["fail", "ok"] = "fail" if outcome == "fail" else "ok"
  clean_event = _sanitize_audit_token(event, fallback="event")
  level = (
    logging.WARNING
    if clean_outcome == "fail" or clean_event in _SENSITIVE_AUDIT_OK_EVENTS
    else logging.INFO
  )
  if not _audit_logger.isEnabledFor(level):
    return
  clean_surface = _sanitize_audit_surface(surface)
  clean_ip = canonicalize_log_ip(ip)
  if account_id.strip():
    clean_acct = _sanitize_audit_token(account_id)
    msg = (
      f"BELLHOP_AUDIT outcome={clean_outcome} event={clean_event} "
      f"surface={clean_surface} account={clean_acct} ip={clean_ip}"
    )
  else:
    msg = (
      f"BELLHOP_AUDIT outcome={clean_outcome} event={clean_event} "
      f"surface={clean_surface} ip={clean_ip}"
    )
  _audit_logger.log(level, "%s", msg)

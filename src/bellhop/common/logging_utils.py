"""Structured error, access, and security audit logging with SIGHUP reopen.

Provides three configurable log streams (`error`, `access`, `audit`) writing to
`stderr`, `stdout`, `none`, or owner-only (`0o600` / `0o700`) log files via
`WatchedFileHandler` that automatically reopen on external `logrotate` moves
and explicit `SIGHUP` signals. Stream handlers targeting `stderr`/`stdout` also
feed bounded in-memory ring buffers (`MemoryLogRingHandler`) for read-only tail
inspection (`read_log_snapshot`, `inspect_log_streams`).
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
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from bellhop.common.api_contracts import AdminLogStreamInfoDict
from bellhop.common.file_utils import PRIVATE_FILE_MODE, ensure_private_dir

__all__ = [
  "ACCESS_LOGGER_NAME",
  "AUDIT_LOGGER_NAME",
  "DEFAULT_LOG_TAIL_BYTES",
  "LOG_STREAM_NAMES",
  "MAX_LOG_TAIL_BYTES",
  "MIN_LOG_TAIL_BYTES",
  "VALID_LOG_LEVELS",
  "BellhopLogManager",
  "LogSnapshot",
  "LogStreamAvailability",
  "LogStreamName",
  "LoggingConfig",
  "MemoryLogRingHandler",
  "StreamDestination",
  "canonicalize_log_ip",
  "emit_audit_event",
  "get_active_log_ring",
  "inspect_log_stream",
  "inspect_log_streams",
  "read_log_file_tail",
  "read_log_snapshot",
  "setup_logging",
]

ACCESS_LOGGER_NAME = "bellhop.access"
AUDIT_LOGGER_NAME = "bellhop.audit"

LOG_STREAM_NAMES: tuple[LogStreamName, ...] = ("error", "audit", "access")
_STREAM_TITLES: dict[LogStreamName, str] = {
  "error": "Error",
  "audit": "Audit",
  "access": "Access",
}

DEFAULT_LOG_TAIL_BYTES: int = 262_144
MIN_LOG_TAIL_BYTES: int = 4_096
MAX_LOG_TAIL_BYTES: int = 1_048_576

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
  {
    "admin_account_created",
    "admin_account_deleted",
    "admin_account_updated",
    "admin_channel_rescan",
    "admin_health_check",
    "admin_invite_resent",
    "admin_password_reset_sent",
    "admin_rescan_failed_triggered",
    "admin_secret_revealed",
    "admin_sync_triggered",
    "admin_xtream_rotated",
    "invite_accepted",
    "password_changed",
    "password_reset",
    "stream_creds_rotated",
  }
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

  def resolve_all_destinations(
    self,
    *,
    log_dir: Path,
    project_root: Path,
  ) -> dict[LogStreamName, StreamDestination]:
    """Resolve all stream destinations (`error`, `audit`, `access`)."""
    return {
      stream_name: self.resolve_destination(
        stream_name, log_dir=log_dir, project_root=project_root
      )
      for stream_name in LOG_STREAM_NAMES
    }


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


@dataclass(slots=True, frozen=True)
class LogStreamAvailability:
  """Availability metadata for one configured Bellhop logging stream."""

  stream: LogStreamName
  available: bool
  source: Literal["file", "memory", "none"]
  label: str
  message: str


@dataclass(slots=True, frozen=True)
class LogSnapshot:
  """Bounded tail snapshot of a configured Bellhop logging stream."""

  available: bool
  source: Literal["file", "memory", "none"]
  label: str
  content: str
  truncated: bool
  total_bytes: int
  returned_bytes: int
  line_count: int
  modified_at: float | None
  message: str


class MemoryLogRingHandler(logging.Handler):
  """Bounded in-memory UTF-8 ring buffer capturing recent stream logs."""

  def __init__(self, *, max_bytes: int = DEFAULT_LOG_TAIL_BYTES) -> None:
    super().__init__()
    self._max_bytes = max(
      MIN_LOG_TAIL_BYTES, min(MAX_LOG_TAIL_BYTES, int(max_bytes))
    )
    self._entries: deque[tuple[str, int]] = deque()
    self._stored_bytes: int = 0
    self._total_bytes: int = 0
    self._evicted: bool = False
    self._last_record_at: float | None = None

  def emit(self, record: logging.LogRecord) -> None:
    try:
      msg = self.format(record)
    except Exception:
      self.handleError(record)
      return
    line = msg if msg.endswith("\n") else f"{msg}\n"
    raw = line.encode("utf-8", errors="replace")
    orig_bytes = len(raw)
    clipped = False
    if orig_bytes > self._max_bytes:
      tail = raw[-self._max_bytes :]
      line = tail.decode("utf-8", errors="ignore")
      raw = line.encode("utf-8")
      clipped = True
    line_bytes = len(raw)
    self.acquire()
    try:
      self._entries.append((line, line_bytes))
      self._stored_bytes += line_bytes
      self._total_bytes += orig_bytes
      self._last_record_at = float(record.created)
      if clipped:
        self._evicted = True
      while self._stored_bytes > self._max_bytes and self._entries:
        _old_line, old_bytes = self._entries.popleft()
        self._stored_bytes -= old_bytes
        self._evicted = True
    finally:
      self.release()

  def snapshot(
    self, *, max_bytes: int = DEFAULT_LOG_TAIL_BYTES
  ) -> tuple[str, bool, int, float | None]:
    """Return `(content, truncated, total_bytes, modified_at)` tail slice."""
    limit = max(MIN_LOG_TAIL_BYTES, min(MAX_LOG_TAIL_BYTES, int(max_bytes)))
    self.acquire()
    try:
      if not self._entries:
        return "", self._evicted, self._total_bytes, self._last_record_at
      chosen: list[str] = []
      used = 0
      slice_truncated = False
      for line, nbytes in reversed(self._entries):
        if used + nbytes > limit:
          if not chosen:
            raw_line = line.encode("utf-8")[-limit:]
            partial = raw_line.decode("utf-8", errors="ignore")
            chosen.append(partial)
          slice_truncated = True
          break
        chosen.append(line)
        used += nbytes
      chosen.reverse()
      text = "".join(chosen)
      return (
        text,
        bool(self._evicted or slice_truncated),
        self._total_bytes,
        self._last_record_at,
      )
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
  _stream_rings: dict[LogStreamName, tuple[MemoryLogRingHandler, str]] = field(
    default_factory=dict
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
    self._stream_rings.clear()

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
  stream_rings: dict[LogStreamName, tuple[MemoryLogRingHandler, str]] = {}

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
      if dest in {"stderr", "stdout"}:
        ring = MemoryLogRingHandler(max_bytes=DEFAULT_LOG_TAIL_BYTES)
        ring.setFormatter(UtcIsoFormatter(fmt, single_line=single_line))
        lg.addHandler(ring)
        managed.append((lg, ring))
        if stream_name == "error":
          root_logger.addHandler(ring)
          managed.append((root_logger, ring))
        stream_rings[stream_name] = (ring, str(dest))
  except BaseException:
    BellhopLogManager(
      config=config,
      _handlers=managed,
      _file_handlers=file_handlers,
      _saved_states=saved_states,
      _stream_rings=stream_rings,
    ).close()
    raise

  mgr = BellhopLogManager(
    config=config,
    _handlers=managed,
    _file_handlers=file_handlers,
    _saved_states=saved_states,
    _stream_rings=stream_rings,
  )
  _active_manager = mgr
  return mgr


def get_active_log_ring(
  stream: LogStreamName = "error",
) -> tuple[MemoryLogRingHandler | None, str]:
  """Return active stderr/stdout `MemoryLogRingHandler` for `stream`."""
  mgr = _active_manager
  if mgr is None or mgr._closed:
    return None, ""
  hit = mgr._stream_rings.get(stream)
  if hit is None:
    return None, ""
  return hit


def read_log_file_tail(
  path: Path,
  *,
  stream: LogStreamName = "error",
  max_bytes: int = DEFAULT_LOG_TAIL_BYTES,
) -> LogSnapshot:
  """Safely read at most the trailing `max_bytes` of regular log `path`."""
  title = _STREAM_TITLES.get(stream, stream.title())
  limit = max(MIN_LOG_TAIL_BYTES, min(MAX_LOG_TAIL_BYTES, int(max_bytes)))
  if path.is_symlink():
    raise OSError(f"Refusing to read symlink log file: {path.name}")
  flags = (
    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
  )
  try:
    fd = os.open(str(path), flags)
  except FileNotFoundError:
    return LogSnapshot(
      available=True,
      source="file",
      label=path.name,
      content="",
      truncated=False,
      total_bytes=0,
      returned_bytes=0,
      line_count=0,
      modified_at=None,
      message=f"{title} log file has not been created yet.",
    )
  try:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
      raise OSError(f"Refusing non-regular log file: {path.name}")
    total_size = int(st.st_size)
    truncated = total_size > limit
    if truncated:
      os.lseek(fd, total_size - limit, os.SEEK_SET)
    chunks: list[bytes] = []
    remaining = min(total_size, limit)
    while remaining > 0:
      chunk = os.read(fd, min(remaining, 65_536))
      if not chunk:
        break
      chunks.append(chunk)
      remaining -= len(chunk)
    raw = b"".join(chunks)
    modified_at = float(st.st_mtime)
  finally:
    os.close(fd)

  text = raw.decode("utf-8", errors="replace")
  if truncated:
    nl = text.find("\n")
    # Keep tail when the only LF is at EOF of a single oversized line.
    if nl != -1 and nl + 1 < len(text):
      text = text[nl + 1 :]
  returned_bytes = len(text.encode("utf-8"))
  line_count = len(text.splitlines()) if text else 0
  message = f"{title} log is empty." if not text else ""
  return LogSnapshot(
    available=True,
    source="file",
    label=path.name,
    content=text,
    truncated=truncated,
    total_bytes=total_size,
    returned_bytes=returned_bytes,
    line_count=line_count,
    modified_at=modified_at,
    message=message,
  )


def inspect_log_stream(
  stream: LogStreamName,
  destination: StreamDestination,
  *,
  memory_ring: MemoryLogRingHandler | None = None,
) -> LogStreamAvailability:
  """Return availability metadata for `stream` without reading log bytes."""
  title = _STREAM_TITLES.get(stream, stream.title())
  if isinstance(destination, Path):
    return LogStreamAvailability(
      stream=stream,
      available=True,
      source="file",
      label=destination.name,
      message="",
    )
  if destination in {"stderr", "stdout"}:
    ring = memory_ring or get_active_log_ring(stream)[0]
    if ring is not None:
      return LogStreamAvailability(
        stream=stream,
        available=True,
        source="memory",
        label=f"{destination} (in-memory)",
        message=(
          f"Showing in-memory {stream} logs from the current process "
          f'(logging.{stream} is "{destination}"). '
          f'Set logging.{stream}: "file" in config.yaml for persistent logs.'
        ),
      )
    return LogStreamAvailability(
      stream=stream,
      available=False,
      source="none",
      label=str(destination),
      message=(
        f'{title} logging is directed to "{destination}" without an active file '
        f'log. Set logging.{stream}: "file" in config.yaml to enable persistent '
        f"{stream} logs."
      ),
    )
  return LogStreamAvailability(
    stream=stream,
    available=False,
    source="none",
    label="disabled",
    message=(
      f'{title} logging is disabled (logging.{stream}: "none"). '
      f'Set logging.{stream}: "file" in config.yaml to enable {stream} logs.'
    ),
  )


def inspect_log_streams(
  sources: Mapping[LogStreamName, StreamDestination],
) -> list[AdminLogStreamInfoDict]:
  """Serialize availability metadata for all configured Bellhop log streams."""
  rows: list[AdminLogStreamInfoDict] = []
  for stream_name in LOG_STREAM_NAMES:
    info = inspect_log_stream(stream_name, sources.get(stream_name, "none"))
    rows.append(
      {
        "stream": info.stream,
        "available": info.available,
        "source": info.source,
        "label": info.label,
        "message": info.message,
      }
    )
  return rows


def read_log_snapshot(
  stream: LogStreamName,
  destination: StreamDestination,
  *,
  max_bytes: int = DEFAULT_LOG_TAIL_BYTES,
  memory_ring: MemoryLogRingHandler | None = None,
) -> LogSnapshot:
  """Read bounded log snapshot for `stream` from file or active memory ring."""
  if isinstance(destination, Path):
    return read_log_file_tail(destination, stream=stream, max_bytes=max_bytes)
  # Resolve ring once so concurrent teardown cannot trigger a TOCTOU error.
  ring = memory_ring or get_active_log_ring(stream)[0]
  avail = inspect_log_stream(stream, destination, memory_ring=ring)
  if avail.available and avail.source == "memory" and ring is not None:
    text, trunc, total_b, mod_at = ring.snapshot(max_bytes=max_bytes)
    returned_bytes = len(text.encode("utf-8"))
    line_count = len(text.splitlines()) if text else 0
    return LogSnapshot(
      available=True,
      source="memory",
      label=avail.label,
      content=text,
      truncated=trunc,
      total_bytes=total_b,
      returned_bytes=returned_bytes,
      line_count=line_count,
      modified_at=mod_at,
      message=avail.message,
    )
  return LogSnapshot(
    available=False,
    source="none",
    label=avail.label,
    content="",
    truncated=False,
    total_bytes=0,
    returned_bytes=0,
    line_count=0,
    modified_at=None,
    message=avail.message,
  )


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

"""Cross-process writer lock (`flock`), `last_run.json`, & IPC reload helpers.

Kept in `bellhop.common` so CLI `bellhop run`, scheduler child processes, and
`UnifiedServeServer` coordinate lock inspection (`inspect_pipeline_lock`),
run-summary persistence (`build_last_run_record`, `empty_admin_last_run`), and
hot-reload IPC without introducing cross-domain imports.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import fcntl
import json
import logging
import os
import socket
import stat
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import TracebackType
from typing import Any

from bellhop.common.api_contracts import (
  AdminGlobalCoverageDict,
  AdminLastRunDict,
  AdminUpstreamHealthDict,
)
from bellhop.common.file_utils import PRIVATE_FILE_MODE, ensure_private_dir
from bellhop.common.text_utils import safe_float, safe_int

__all__ = [
  "BELLHOP_RUN_TRIGGER_ENV",
  "DEFAULT_IPC_TIMEOUT_SEC",
  "LAST_RUN_FILENAME",
  "MAX_IPC_LINE_BYTES",
  "PIPELINE_LOCK_FILENAME",
  "SERVE_SOCKET_FILENAME",
  "IpcReloadAck",
  "PipelineLock",
  "PipelineLockBusyError",
  "PipelineLockStatus",
  "ServeIpcServer",
  "build_last_run_record",
  "empty_admin_global_coverage",
  "empty_admin_last_run",
  "empty_admin_upstream_health",
  "inspect_pipeline_lock",
  "notify_serve_reload",
  "send_ipc_request",
]

logger = logging.getLogger(__name__)

BELLHOP_RUN_TRIGGER_ENV = "BELLHOP_RUN_TRIGGER"
LAST_RUN_FILENAME = "last_run.json"
PIPELINE_LOCK_FILENAME = "pipeline.lock"
SERVE_SOCKET_FILENAME = "serve.sock"
MAX_IPC_LINE_BYTES = 64 * 1024
DEFAULT_IPC_TIMEOUT_SEC = 5.0
_UNIX_PATH_MAX_SAFE = 100

IpcHandler = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


def empty_admin_last_run() -> AdminLastRunDict:
  """Return the baseline empty `AdminLastRunDict` status record."""
  return {
    "has_run": False,
    "status": "never",
    "trigger": "none",
    "started_at": None,
    "finished_at": None,
    "duration_sec": None,
    "executed_phases": [],
    "skipped_phases": [],
    "new_channels": 0,
    "changed_channels": 0,
    "unchanged_channels": 0,
    "removed_channels": 0,
    "probed_streams": 0,
    "probed_ok": 0,
    "probed_failed": 0,
    "validation_due": 0,
    "validation_skipped_reason": None,
    "error": None,
  }


def empty_admin_global_coverage() -> AdminGlobalCoverageDict:
  """Return zero-initialized `AdminGlobalCoverageDict` summary."""
  return {
    "total_slots": 0,
    "active_slots": 0,
    "failed_slots": 0,
    "unmatched_slots": 0,
    "slot_coverage_percent": 0.0,
    "total_stations": 0,
    "active_stations": 0,
    "failed_stations": 0,
    "unmatched_stations": 0,
    "station_coverage_percent": 0.0,
    "active_feeds": 0,
    "failed_feeds": 0,
    "raw_catalog_streams": 0,
    "matched_streams": 0,
    "healthy_streams": 0,
    "failed_streams": 0,
    "unprobed_streams": 0,
  }


def empty_admin_upstream_health() -> AdminUpstreamHealthDict:
  """Return disabled/empty `AdminUpstreamHealthDict` summary."""
  return {
    "enabled": False,
    "alerts_enabled": False,
    "email_configured": False,
    "interval_minutes": 60.0,
    "checking": False,
    "last_checked_at": None,
    "services": [],
    "active_alerts": [],
  }


def build_last_run_record(
  *,
  status: str,
  trigger: str,
  started_at: str,
  finished_at: str,
  duration_sec: float,
  executed_phases: Sequence[str] = (),
  skipped_phases: Sequence[str] = (),
  new_channels: int = 0,
  changed_channels: int = 0,
  unchanged_channels: int = 0,
  removed_channels: int = 0,
  probed_streams: int = 0,
  probed_ok: int = 0,
  probed_failed: int = 0,
  validation_due: int = 0,
  validation_skipped_reason: str | None = None,
  error: str | None = None,
) -> dict[str, Any]:
  """Build schema v1 `state/last_run.json` payload."""
  return {
    "schema_version": 1,
    "status": status,
    "trigger": trigger,
    "started_at": started_at,
    "finished_at": finished_at,
    "duration_sec": round(duration_sec, 2),
    "executed_phases": list(executed_phases),
    "skipped_phases": list(skipped_phases),
    "new_channels": new_channels,
    "changed_channels": changed_channels,
    "unchanged_channels": unchanged_channels,
    "removed_channels": removed_channels,
    "probed_streams": probed_streams,
    "probed_ok": probed_ok,
    "probed_failed": probed_failed,
    "validation_due": validation_due,
    "validation_skipped_reason": validation_skipped_reason,
    "error": error,
  }


class PipelineLockBusyError(RuntimeError):
  """Raised when another mutating `bellhop run` holds the pipeline lock."""

  def __init__(
    self, lock_path: Path, holder_info: str = "", message: str = ""
  ) -> None:
    self.lock_path = lock_path
    self.holder_info = holder_info
    detail = f" ({holder_info})" if holder_info else ""
    super().__init__(
      message
      or (
        f"Another mutating `bellhop run` process is already running"
        f"{detail}; lock held at {lock_path}."
      )
    )


def _decode_lock_payload(
  raw: bytes,
) -> tuple[int | None, str | None, tuple[str, ...], str]:
  text = raw.decode("utf-8", errors="ignore").strip()
  if not text:
    return None, None, (), ""
  try:
    data = json.loads(text)
  except ValueError:
    return None, None, (), text[:120]
  if not isinstance(data, Mapping):
    return None, None, (), ""
  raw_pid = data.get("pid")
  pid = (
    raw_pid
    if isinstance(raw_pid, int)
    and not isinstance(raw_pid, bool)
    and raw_pid > 0
    else None
  )
  raw_started = data.get("started_at")
  started_at = (
    raw_started.strip()
    if isinstance(raw_started, str) and raw_started.strip()
    else None
  )
  raw_phases = data.get("phases")
  phases = (
    tuple(str(p).strip() for p in raw_phases if str(p).strip())
    if isinstance(raw_phases, list)
    else ()
  )
  return pid, started_at, phases, ""


def _format_lock_holder(raw: bytes) -> str:
  pid, started_at, _phases, raw_fallback = _decode_lock_payload(raw)
  if raw_fallback:
    return raw_fallback
  parts: list[str] = []
  if pid is not None:
    parts.append(f"pid={pid}")
  if started_at is not None:
    parts.append(f"started={started_at}")
  return ", ".join(parts)


class PipelineLock:
  """Non-blocking advisory writer lock backed by `fcntl.flock`."""

  def __init__(
    self,
    lock_path: Path,
    *,
    metadata: Mapping[str, Any] | None = None,
  ) -> None:
    self.lock_path = lock_path
    self.metadata: dict[str, Any] = dict(metadata or {})
    self._fd: int | None = None

  def acquire(self) -> PipelineLock:
    """Acquire exclusive non-blocking `flock` on `lock_path`."""
    if self._fd is not None:
      return self
    if self.lock_path.is_symlink():
      raise OSError(f"Refusing symlink pipeline lock path: {self.lock_path}")
    ensure_private_dir(self.lock_path.parent)
    flags = (
      os.O_RDWR
      | os.O_CREAT
      | getattr(os, "O_NOFOLLOW", 0)
      | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open(str(self.lock_path), flags, PRIVATE_FILE_MODE)
    try:
      try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
      except OSError as exc:
        if exc.errno not in {errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK}:
          raise
        holder = ""
        with contextlib.suppress(OSError):
          holder = _format_lock_holder(os.pread(fd, 1024, 0))
        raise PipelineLockBusyError(self.lock_path, holder_info=holder) from exc

      with contextlib.suppress(OSError):
        os.fchmod(fd, PRIVATE_FILE_MODE)
      payload: dict[str, Any] = {
        "pid": os.getpid(),
        "started_at": datetime.now(timezone.utc).isoformat(),
        **self.metadata,
      }
      encoded = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
      os.ftruncate(fd, 0)
      os.pwrite(fd, encoded, 0)
      self._fd = fd
      return self
    except BaseException:
      with contextlib.suppress(OSError):
        os.close(fd)
      raise

  def release(self) -> None:
    """Release the advisory `flock` without unlinking the lock inode."""
    fd = self._fd
    if fd is None:
      return
    self._fd = None
    try:
      with contextlib.suppress(OSError):
        os.ftruncate(fd, 0)
      with contextlib.suppress(OSError):
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
      with contextlib.suppress(OSError):
        os.close(fd)

  def __enter__(self) -> PipelineLock:
    return self.acquire()

  def __exit__(
    self,
    exc_type: type[BaseException] | None,
    exc_val: BaseException | None,
    exc_tb: TracebackType | None,
  ) -> None:
    self.release()


@dataclass(slots=True, frozen=True)
class PipelineLockStatus:
  """Non-destructive snapshot of `state/pipeline.lock`."""

  locked: bool
  pid: int | None = None
  started_at: str | None = None
  phases: tuple[str, ...] = ()


def _parse_lock_status_payload(raw: bytes) -> PipelineLockStatus:
  pid, started_at, phases, _raw_fallback = _decode_lock_payload(raw)
  return PipelineLockStatus(
    locked=True, pid=pid, started_at=started_at, phases=phases
  )


def inspect_pipeline_lock(lock_path: Path) -> PipelineLockStatus:
  """Probe `lock_path` non-blockingly with `LOCK_SH` to detect active runs."""
  if lock_path.is_symlink():
    return PipelineLockStatus(locked=False)
  flags = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_CLOEXEC", 0)
  )
  try:
    fd = os.open(str(lock_path), flags)
  except OSError:
    return PipelineLockStatus(locked=False)
  try:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
      return PipelineLockStatus(locked=False)
    # A fresh open file description has its own `flock` association, so
    # `LOCK_SH | LOCK_NB` safely detects exclusive locks held either
    # cross-process or elsewhere in-process without creating or truncating.
    try:
      fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError as exc:
      if exc.errno not in {errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK}:
        return PipelineLockStatus(locked=False)
      try:
        raw = os.pread(fd, 2048, 0)
      except OSError:
        return PipelineLockStatus(locked=True)
      return _parse_lock_status_payload(raw)
    with contextlib.suppress(OSError):
      fcntl.flock(fd, fcntl.LOCK_UN)
    return PipelineLockStatus(locked=False)
  finally:
    with contextlib.suppress(OSError):
      os.close(fd)


@contextlib.contextmanager
def _unix_socket_path(sock_path: Path) -> Iterator[str]:
  """Yield an `AF_UNIX` path within OS length bounds via `/proc/self/fd`."""
  encoded_len = len(os.fsencode(sock_path))
  if encoded_len <= _UNIX_PATH_MAX_SAFE:
    yield str(sock_path)
    return
  proc_fd = Path("/proc/self/fd")
  if proc_fd.is_dir():
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0)
    dirfd = os.open(str(sock_path.parent), dir_flags)
    try:
      yield f"/proc/self/fd/{dirfd}/{sock_path.name}"
      return
    finally:
      with contextlib.suppress(OSError):
        os.close(dirfd)
  raise OSError(
    errno.ENAMETOOLONG,
    f"Unix socket path exceeds {_UNIX_PATH_MAX_SAFE} bytes: {sock_path}",
  )


def _is_unix_socket_live(sock_path: Path) -> bool:
  if not sock_path.exists() or sock_path.is_symlink():
    return False
  try:
    with _unix_socket_path(sock_path) as eff_path:
      sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
      try:
        sock.settimeout(0.2)
        sock.connect(eff_path)
        return True
      except OSError:
        return False
      finally:
        with contextlib.suppress(OSError):
          sock.close()
  except OSError:
    return False


@dataclass(slots=True, frozen=True)
class IpcReloadAck:
  """Acknowledgement returned by a running `bellhop serve` over IPC."""

  reloaded_lineups: tuple[str, ...]
  epg_programs: int
  epg_active_programs: int
  lineup_updated_at: float


class ServeIpcServer:
  """Owner-only Unix domain socket IPC server hosted by `UnifiedServeServer`."""

  def __init__(
    self,
    socket_path: Path,
    handler: IpcHandler,
    *,
    timeout_sec: float = DEFAULT_IPC_TIMEOUT_SEC,
  ) -> None:
    self.socket_path = socket_path
    self._handler = handler
    self._timeout_sec = max(0.5, float(timeout_sec))
    self._server: asyncio.AbstractServer | None = None
    self._bound_inode: int | None = None

  async def start(self) -> bool:
    """Bind and start the Unix socket server, skipping if already live."""
    if self._server is not None:
      return True
    if self.socket_path.is_symlink():
      raise OSError(f"Refusing symlink IPC socket path: {self.socket_path}")
    ensure_private_dir(self.socket_path.parent)
    if self.socket_path.exists():
      if _is_unix_socket_live(self.socket_path):
        logger.warning(
          "IPC socket %s is already active in another process; skipping IPC listener.",
          self.socket_path,
        )
        return False
      with contextlib.suppress(OSError):
        self.socket_path.unlink(missing_ok=True)

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
      with _unix_socket_path(self.socket_path) as eff_path:
        sock.bind(eff_path)
      with contextlib.suppress(OSError):
        os.chmod(self.socket_path, PRIVATE_FILE_MODE)
      sock.listen(16)
      sock.setblocking(False)
      self._bound_inode = self.socket_path.stat().st_ino
      self._server = await asyncio.start_unix_server(
        self._handle_client, sock=sock, limit=MAX_IPC_LINE_BYTES
      )
      return True
    except BaseException:
      with contextlib.suppress(OSError):
        sock.close()
      with contextlib.suppress(OSError):
        self.socket_path.unlink(missing_ok=True)
      self._bound_inode = None
      raise

  async def _handle_client(
    self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
  ) -> None:
    try:
      resp: dict[str, Any]
      try:
        raw_line = await asyncio.wait_for(
          reader.readline(), timeout=self._timeout_sec
        )
        if not raw_line:
          return
        if len(raw_line) > MAX_IPC_LINE_BYTES or not raw_line.endswith(b"\n"):
          resp = {"ok": False, "error": "Request line too large or incomplete."}
        else:
          parsed = json.loads(raw_line.decode("utf-8"))
          if not isinstance(parsed, dict):
            resp = {"ok": False, "error": "Expected JSON object."}
          elif parsed.get("op") == "ping":
            resp = {"ok": True, "op": "ping", "pid": os.getpid()}
          else:
            resp = await self._handler(parsed)
      except asyncio.CancelledError:
        raise
      except (TimeoutError, ValueError, OSError) as exc:
        resp = {"ok": False, "error": str(exc)}
      except Exception as exc:
        logger.warning("IPC handler error on %s: %s", self.socket_path, exc)
        resp = {"ok": False, "error": str(exc)}

      try:
        writer.write(
          (json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8")
        )
        await asyncio.wait_for(writer.drain(), timeout=self._timeout_sec)
      except (OSError, TimeoutError, asyncio.CancelledError):
        pass
    finally:
      writer.close()
      with contextlib.suppress(OSError, asyncio.CancelledError):
        await writer.wait_closed()

  async def stop(self) -> None:
    """Stop accepting IPC clients and unlink the socket if still owned."""
    srv = self._server
    self._server = None
    bound_ino = self._bound_inode
    self._bound_inode = None
    if srv is not None:
      srv.close()
      with contextlib.suppress(OSError, asyncio.CancelledError):
        await srv.wait_closed()
    if bound_ino is not None:
      with contextlib.suppress(OSError):
        st = self.socket_path.lstat()
        if st.st_ino == bound_ino:
          self.socket_path.unlink(missing_ok=True)


async def send_ipc_request(
  socket_path: Path,
  payload: Mapping[str, Any],
  *,
  timeout_sec: float = DEFAULT_IPC_TIMEOUT_SEC,
) -> dict[str, Any] | None:
  """Send one JSON request over Unix socket IPC; return `None` if offline."""
  if not socket_path.exists() or socket_path.is_symlink():
    return None
  writer: asyncio.StreamWriter | None = None
  try:
    eff_timeout = max(0.2, float(timeout_sec))
    with _unix_socket_path(socket_path) as eff_path:
      reader, conn_writer = await asyncio.wait_for(
        asyncio.open_unix_connection(eff_path, limit=MAX_IPC_LINE_BYTES),
        timeout=eff_timeout,
      )
      writer = conn_writer
    raw = (json.dumps(dict(payload), ensure_ascii=False) + "\n").encode("utf-8")
    conn_writer.write(raw)
    await asyncio.wait_for(conn_writer.drain(), timeout=eff_timeout)
    resp_line = await asyncio.wait_for(reader.readline(), timeout=eff_timeout)
    if not resp_line or len(resp_line) > MAX_IPC_LINE_BYTES:
      return None
    decoded = json.loads(resp_line.decode("utf-8"))
    return decoded if isinstance(decoded, dict) else None
  except (
    FileNotFoundError,
    ConnectionRefusedError,
    PermissionError,
    TimeoutError,
    OSError,
    ValueError,
  ):
    return None
  finally:
    if writer is not None:
      writer.close()
      with contextlib.suppress(OSError):
        await writer.wait_closed()


async def notify_serve_reload(
  socket_path: Path,
  *,
  source: str = "pipeline",
  phases: Sequence[str] = (),
  lineups: Sequence[str] = (),
  timeout_sec: float = DEFAULT_IPC_TIMEOUT_SEC,
) -> IpcReloadAck | None:
  """Notify a running `bellhop serve` instance to hot-reload exports & EPG."""
  resp = await send_ipc_request(
    socket_path,
    {
      "op": "reload",
      "source": source,
      "phases": list(phases),
      "lineups": list(lineups),
    },
    timeout_sec=timeout_sec,
  )
  if resp is None or resp.get("ok") is not True:
    return None
  raw_lus = resp.get("reloaded_lineups")
  lineup_names = (
    tuple(str(x) for x in raw_lus if str(x))
    if isinstance(raw_lus, list)
    else ()
  )
  return IpcReloadAck(
    reloaded_lineups=lineup_names,
    epg_programs=safe_int(resp.get("epg_programs"), 0),
    epg_active_programs=safe_int(resp.get("epg_active_programs"), 0),
    lineup_updated_at=safe_float(resp.get("lineup_updated_at"), 0.0),
  )

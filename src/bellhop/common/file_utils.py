"""Owner-only (`0o600` / `0o700`) atomic file and directory helpers."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

PRIVATE_FILE_MODE = 0o600
PRIVATE_DIR_MODE = 0o700


def ensure_private_dir(path: Path) -> Path:
  """Create `path` (and missing parents) and restrict created dirs to `0o700`.

  Walks missing ancestor directories from shallowest to deepest so intermediate
  parents are never left group/world-writable when the process `umask` is `0`.

  Args:
    path: Target directory path.

  Returns:
    The created/verified directory `Path`.

  Raises:
    OSError: If `path` is a symlink rather than a real directory.
  """
  if path.is_symlink():
    raise OSError(f"Refusing to use symlink as private directory: {path}")
  missing: list[Path] = []
  cur = path
  while not cur.exists() and cur != cur.parent:
    if cur.is_symlink():
      raise OSError(f"Refusing to traverse broken symlink directory: {cur}")
    missing.append(cur)
    cur = cur.parent
  if cur.is_symlink():
    raise OSError(f"Refusing to traverse symlink directory: {cur}")
  for directory in reversed(missing):
    directory.mkdir(exist_ok=True, mode=PRIVATE_DIR_MODE)
    with contextlib.suppress(OSError):
      if not directory.is_symlink():
        os.chmod(directory, PRIVATE_DIR_MODE)
  if path.is_dir() and not path.is_symlink():
    with contextlib.suppress(OSError):
      os.chmod(path, PRIVATE_DIR_MODE)
  return path


def chmod_private_file(path: Path) -> None:
  """Restrict an existing file at `path` to owner-only read/write (`0o600`).

  Args:
    path: Target file path.
  """
  if not path.is_symlink() and path.is_file():
    with contextlib.suppress(OSError):
      os.chmod(path, PRIVATE_FILE_MODE)


def stage_private_bytes(path: Path, data: bytes) -> Path:
  """Write `data` into an owner-only sibling staging file for atomic replace.

  Creates a sibling temporary file with mode `0o600` at `os.open()` time so
  sensitive bytes are never readable by group or world users. The caller must
  either pass the returned path to `os.replace(tmp_path, path)` or unlink it.

  Args:
    path: Intended destination file path.
    data: Raw byte content to stage.

  Returns:
    Path to the staged temporary file ready for `os.replace`.

  Raises:
    OSError: If `path` is a symlink or cannot be written safely.
  """
  if path.is_symlink():
    raise OSError(f"Refusing to overwrite symlink at private path: {path}")
  ensure_private_dir(path.parent)
  tmp_path = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
  flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
  fd = os.open(str(tmp_path), flags, PRIVATE_FILE_MODE)
  try:
    with os.fdopen(fd, "wb") as fh:
      fh.write(data)
    with contextlib.suppress(OSError):
      os.chmod(tmp_path, PRIVATE_FILE_MODE)
    return tmp_path
  except BaseException:
    with contextlib.suppress(OSError):
      tmp_path.unlink(missing_ok=True)
    raise


def _encode_json_bytes(
  payload: object,
  *,
  indent: int = 2,
  trailing_newline: bool = False,
) -> bytes:
  text = json.dumps(payload, indent=indent, ensure_ascii=False)
  if trailing_newline:
    text += "\n"
  return text.encode("utf-8")


def stage_private_json(
  path: Path,
  payload: object,
  *,
  indent: int = 2,
  trailing_newline: bool = False,
) -> Path:
  """Serialize JSON into an owner-only temp file for atomic replace."""
  return stage_private_bytes(
    path,
    _encode_json_bytes(
      payload, indent=indent, trailing_newline=trailing_newline
    ),
  )


def write_private_bytes(path: Path, data: bytes) -> None:
  """Atomically write `data` to `path` with strict `0o600` owner permissions.

  Creates the temporary sibling file with mode `0o600` at `os.open()` time so
  sensitive bytes are never readable by group or world users.

  Args:
    path: Destination file path.
    data: Raw byte content to write.

  Raises:
    OSError: If `path` is a symlink or cannot be written safely.
  """
  tmp_path = stage_private_bytes(path, data)
  try:
    os.replace(tmp_path, path)
  except BaseException:
    with contextlib.suppress(OSError):
      tmp_path.unlink(missing_ok=True)
    raise


def write_private_text(
  path: Path, content: str, *, encoding: str = "utf-8"
) -> None:
  """Atomically write UTF-8 text to `path` with strict `0o600` permissions.

  Args:
    path: Destination file path.
    content: String content to encode and write.
    encoding: Text encoding (defaults to UTF-8).
  """
  write_private_bytes(path, content.encode(encoding))


def write_private_json(
  path: Path,
  payload: object,
  *,
  indent: int = 2,
  trailing_newline: bool = False,
) -> None:
  """Atomically serialize JSON to `path` with strict `0o600` permissions."""
  write_private_bytes(
    path,
    _encode_json_bytes(
      payload, indent=indent, trailing_newline=trailing_newline
    ),
  )


def read_json_mapping(path: Path) -> Mapping[str, Any] | None:
  """Read a JSON object from `path`, returning None when missing or invalid."""
  if not path.is_file():
    return None
  try:
    raw = json.loads(path.read_text(encoding="utf-8"))
  except (OSError, json.JSONDecodeError):
    return None
  return raw if isinstance(raw, Mapping) else None


def hash_files_sha256(
  paths: Sequence[Path],
  *,
  include_names: bool = False,
  missing_digest: str = "none",
) -> str:
  """Return a 24-hex SHA-256 digest over readable file contents in order."""
  existing = [p for p in paths if p.is_file()]
  if not existing:
    return missing_digest
  h = hashlib.sha256()
  for p in existing:
    if include_names:
      h.update(p.name.encode("utf-8"))
      h.update(b"\x00")
    h.update(p.read_bytes())
    h.update(b"\x00")
  return h.hexdigest()[:24]

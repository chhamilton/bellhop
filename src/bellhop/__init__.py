"""Bellhop IPTV lineup builder, validator, Web Guide, and Xtream server."""

from __future__ import annotations

import importlib.metadata
from pathlib import Path


def _resolve_version(version_file: Path | None = None) -> str:
  """Read Bellhop's version from ``VERSION`` or installed package metadata."""
  if version_file is None:
    parents = Path(__file__).resolve().parents
    if len(parents) > 2:
      version_file = parents[2] / "VERSION"
  if version_file is not None:
    try:
      if version_file.is_file():
        text = version_file.read_text(encoding="utf-8").strip()
        if text:
          return text
    except OSError:
      pass
  try:
    return importlib.metadata.version("bellhop")
  except importlib.metadata.PackageNotFoundError:
    return "0.0.0+unknown"


__version__ = _resolve_version()

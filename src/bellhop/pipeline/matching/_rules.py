"""Shared YAML loading and rule-validation helpers for matching configs."""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, TypeVar

import yaml

from bellhop.pipeline.models import (
  PipelineProgressCallback,
  PipelineProgressEvent,
)

_T = TypeVar("_T")


def iter_progress(
  items: Sequence[_T],
  *,
  stage: str,
  message: str,
  unit: str,
  cap: int = 50,
  comma_idx: bool = False,
  on_progress: PipelineProgressCallback | None = None,
) -> Iterator[tuple[int, _T]]:
  """Yield `(1-based index, item)` while emitting periodic progress events."""
  total = len(items)
  if on_progress is not None and total > 0:
    on_progress(
      PipelineProgressEvent(
        stage=stage,
        message=message,
        completed=0,
        total=total,
        detail=f"{total:,} {unit}",
      )
    )
  step = max(1, min(cap, total // 20)) if total else 1
  for idx, item in enumerate(items, start=1):
    yield idx, item
    if on_progress is not None and (idx % step == 0 or idx == total):
      cnt_str = f"{idx:,}/{total:,}" if comma_idx else f"{idx}/{total}"
      on_progress(
        PipelineProgressEvent(
          stage=stage,
          message=message,
          completed=idx,
          total=total,
          detail=f"{cnt_str} {unit}",
          finished=(idx >= total),
        )
      )


def load_yaml_mapping(
  path: Path,
  *,
  valid_top_keys: frozenset[str],
) -> dict[str, Any]:
  """Load a YAML file and verify it is a mapping with allowed top keys."""
  raw = yaml.safe_load(path.read_text(encoding="utf-8"))
  if not isinstance(raw, dict):
    raise ValueError(f"Expected YAML mapping in {path}")
  unknown = set(raw) - valid_top_keys
  if unknown:
    raise ValueError(f"Unknown top-level keys in {path}: {sorted(unknown)}")
  return raw


def validate_rule_mapping(
  entry: object,
  idx: int,
  seen_ids: set[str],
  *,
  valid_keys: frozenset[str],
  label: str,
  dup_label: str,
) -> str:
  """Validate one YAML rule mapping's keys and unique non-empty `id`."""
  if not isinstance(entry, Mapping):
    raise ValueError(f"{label} #{idx} must be a mapping")
  unknown = set(entry) - valid_keys
  if unknown:
    raise ValueError(f"{label} #{idx} unknown keys: {sorted(unknown)}")
  rid_raw = entry.get("id")
  if not isinstance(rid_raw, str) or not rid_raw.strip():
    raise ValueError(f"{label} #{idx} must have a non-empty string `id`")
  rid = rid_raw.strip()
  if rid in seen_ids:
    raise ValueError(f"Duplicate {dup_label} {rid!r}")
  seen_ids.add(rid)
  return rid


def parse_max_matches(
  raw: object,
  rid: str,
  *,
  label: str,
) -> int | None:
  """Parse optional positive integer `max_matches` limit on a rule."""
  if raw is None:
    return None
  if isinstance(raw, bool) or not isinstance(raw, int):
    raise ValueError(f"{label} {rid!r} `max_matches` must be an integer")
  if raw < 1:
    raise ValueError(f"{label} {rid!r} `max_matches` must be >= 1")
  return raw


def compile_optional_regex(
  raw: object,
  *,
  field: str,
  rid: str,
  label: str,
  flags: int = 0,
  non_empty_str: bool = False,
) -> re.Pattern[str] | None:
  """Compile an optional regex string on a YAML rule."""
  if raw is None:
    return None
  if non_empty_str:
    if not isinstance(raw, str) or not raw.strip():
      raise ValueError(f"{label} {rid!r} `{field}` must be a non-empty string")
    pattern = raw
  else:
    if not raw:
      return None
    pattern = str(raw)
  try:
    return re.compile(pattern, flags)
  except re.error as exc:
    raise ValueError(f"{label} {rid!r} invalid `{field}`: {exc}") from exc

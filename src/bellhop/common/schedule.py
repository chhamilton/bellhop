"""Daily wall-clock scheduling and next-run-aware cache horizon helpers.

Kept in `bellhop.common` with stdlib-only dependencies so configuration
loading, pipeline fetchers, and the background runtime scheduler share the exact
same daily window and lookahead cache freshness policy.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

__all__ = [
  "DEFAULT_SCHEDULE_TIME",
  "ScheduleWindow",
  "compute_schedule_window",
  "compute_stream_fingerprint",
  "compute_url_fingerprint",
  "is_cache_fresh",
  "normalize_time_of_day",
  "parse_iso_timestamp",
  "parse_time_of_day",
  "resolve_schedule_tz",
  "select_due_revalidation_ids",
]

DEFAULT_SCHEDULE_TIME = "04:00"

_TIME_OF_DAY_RE = re.compile(r"^(\d{1,2}):([0-5]\d)$")


def parse_time_of_day(raw: object) -> tuple[int, int]:
  """Parse a 24-hour `HH:MM` string into `(hour, minute)`.

  Rejects non-strings (such as unquoted YAML sexagesimal integers) with an
  actionable error so values like `04:00` or `14:00` remain unambiguous.
  """
  if not isinstance(raw, str):
    raise ValueError(
      f"schedule.time must be a quoted 24-hour 'HH:MM' string (e.g. \"04:00\"), "
      f"got {type(raw).__name__} ({raw!r})."
    )
  cleaned = raw.strip()
  match = _TIME_OF_DAY_RE.match(cleaned)
  if match is None:
    raise ValueError(
      f"Invalid schedule.time {raw!r}; expected 24-hour 'HH:MM' "
      '(e.g. "04:00").'
    )
  hour = int(match.group(1))
  minute = int(match.group(2))
  if hour > 23:
    raise ValueError(
      f"Invalid schedule.time {raw!r}; hour must be between 00 and 23."
    )
  return hour, minute


def normalize_time_of_day(raw: object) -> str:
  """Validate and zero-pad a 24-hour `HH:MM` string."""
  hour, minute = parse_time_of_day(raw)
  return f"{hour:02d}:{minute:02d}"


def resolve_schedule_tz(tz_name: str | None) -> tzinfo:
  """Resolve an IANA timezone name, or host/container local tz when empty."""
  cleaned = (tz_name or "").strip()
  if not cleaned:
    return datetime.now().astimezone().tzinfo or timezone.utc
  try:
    return ZoneInfo(cleaned)
  except (ZoneInfoNotFoundError, ValueError) as exc:
    raise ValueError(f"Unknown schedule timezone {tz_name!r}.") from exc


@dataclass(frozen=True, slots=True)
class ScheduleWindow:
  """Previous and next scheduled wall-clock instants around a timestamp."""

  prev_run_ts: float
  next_run_ts: float
  next_run_local: datetime


def compute_schedule_window(
  time_of_day: str,
  *,
  tz_name: str | None = None,
  now: float | None = None,
) -> ScheduleWindow:
  """Compute `(prev_run_ts, next_run_ts)` bracketing `now` across DST."""
  hour, minute = parse_time_of_day(time_of_day)
  tz = resolve_schedule_tz(tz_name)
  ref_now = time.time() if now is None else float(now)
  today = datetime.fromtimestamp(ref_now, tz=tz).date()

  # Generate daily slots for +/- 2 calendar days with fold=0 for DST safety,
  # deduplicate instants, and sort monotonically.
  candidates = sorted(
    {
      datetime(
        d.year,
        d.month,
        d.day,
        hour,
        minute,
        0,
        0,
        tzinfo=tz,
        fold=0,
      ).timestamp()
      for offset in (-2, -1, 0, 1, 2)
      for d in (today + timedelta(days=offset),)
    }
  )

  prev_ts = next(
    (ts for ts in reversed(candidates) if ts <= ref_now), candidates[0]
  )
  next_ts = next((ts for ts in candidates if ts > ref_now), candidates[-1])
  next_local = datetime.fromtimestamp(next_ts, tz=tz)
  return ScheduleWindow(
    prev_run_ts=prev_ts,
    next_run_ts=next_ts,
    next_run_local=next_local,
  )


def is_cache_fresh(
  saved_ts: float,
  ttl_sec: float,
  *,
  now: float,
  schedule_window: ScheduleWindow | None = None,
) -> bool:
  """Return `True` if cached data at `saved_ts` stays valid past next run.

  When `schedule_window` is active, items that would expire before
  `schedule_window.next_run_ts` are treated as stale now so a daily schedule
  never drifts onto a 48h cycle and TTL guarantees are never violated.

  A guard prevents repeated back-to-back manual runs from re-fetching within
  the same schedule cycle when `ttl_sec <= (next_run_ts - now)` (for example,
  a short 12h TTL or a 25h DST fall-back day).
  """
  if ttl_sec <= 0:
    return False
  expires_at = saved_ts + ttl_sec
  if expires_at <= now:
    return False
  if schedule_window is None:
    return True
  if expires_at <= schedule_window.next_run_ts:
    time_to_next = schedule_window.next_run_ts - now
    if saved_ts < schedule_window.prev_run_ts or ttl_sec > time_to_next:
      return False
  return True


def compute_url_fingerprint(url: str) -> str:
  """Return a deterministic short SHA-256 fingerprint for a stream URL."""
  cleaned = url.strip()
  if not cleaned:
    return ""
  return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:16]


def compute_stream_fingerprint(
  category_name: str, stream_name: str, url_fingerprint: str
) -> str:
  """Return deterministic digest over upstream stream identity attributes."""
  raw = json.dumps(
    [category_name.strip(), stream_name.strip(), url_fingerprint.strip()],
    separators=(",", ":"),
    ensure_ascii=False,
  )
  return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def parse_iso_timestamp(raw: object) -> float | None:
  """Parse an ISO-8601 timestamp into POSIX seconds, defaulting naive to UTC."""
  if not isinstance(raw, str):
    return None
  cleaned = raw.strip()
  if not cleaned:
    return None
  if cleaned.endswith(("Z", "z")):
    cleaned = f"{cleaned[:-1]}+00:00"
  try:
    dt = datetime.fromisoformat(cleaned)
  except ValueError:
    return None
  if dt.tzinfo is None:
    dt = dt.replace(tzinfo=timezone.utc)
  return dt.timestamp()


def select_due_revalidation_ids(
  timestamps_by_id: Mapping[int, float],
  *,
  min_age_hours: float,
  max_age_hours: float | None,
  now: float,
  schedule_window: ScheduleWindow | None = None,
) -> tuple[set[int], set[int]]:
  """Select `(overdue_ids, paced_ids)` due for stream revalidation."""
  if max_age_hours is None or not timestamps_by_id:
    return set(), set()

  min_age_sec = max(0.0, float(min_age_hours)) * 3600.0
  eligible = [
    sid for sid, ts in timestamps_by_id.items() if (now - ts) >= min_age_sec
  ]
  if not eligible:
    return set(), set()

  if max_age_hours <= 0.0:
    return set(eligible), set()

  max_age_sec = float(max_age_hours) * 3600.0
  overdue = {
    sid for sid in eligible if (now - timestamps_by_id[sid]) >= max_age_sec
  }

  n_days = max(1, math.ceil(float(max_age_hours) / 24.0))
  target = math.ceil(len(timestamps_by_id) / n_days)
  cycle_start = (
    schedule_window.prev_run_ts
    if schedule_window is not None
    else (now - min(max_age_sec, 20.0 * 3600.0))
  )
  already_probed = sum(
    1 for ts in timestamps_by_id.values() if ts >= cycle_start
  )
  remaining = max(0, target - already_probed - len(overdue))
  if remaining <= 0:
    return overdue, set()

  candidates = sorted(
    (sid for sid in eligible if sid not in overdue),
    key=lambda sid: (timestamps_by_id[sid], sid),
  )
  return overdue, set(candidates[:remaining])

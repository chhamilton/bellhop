"""Phase (1): Schedules Direct Raw Lineup Retriever & Snapshot Cache (v2)."""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bellhop.common.dial import dial_sort_key, parse_sd_map_channel
from bellhop.common.file_utils import read_json_mapping, write_private_json
from bellhop.common.schedule import is_cache_fresh
from bellhop.config import DEFAULT_SD_BASE_URL, AppConfig
from bellhop.config.model import sanitize_lineup_filename
from bellhop.pipeline.lineup_loader import CableLineup, RawSdLineup
from bellhop.pipeline.providers import (
  LineupBackendError,
  LineupProvider,
  SchedulesDirectLineupProvider,
)

logger = logging.getLogger(__name__)

LINEUP_SNAPSHOT_SCHEMA_VERSION = 2

GRACENOTE_LINEUP_ID_RE = re.compile(
  r"^(?P<country>[A-Z]{3})-(?P<headend>[A-Z0-9][A-Z0-9_-]*?)(?:-(?P<device>[A-Z0-9]+))?$"
)


class LineupRetrieverError(LineupBackendError):
  """Raised when a lineup ID is invalid or Schedules Direct retrieval fails."""


@dataclass(frozen=True, slots=True)
class GracenoteLineupId:
  """Parsed Gracenote/SD lineup ID (`<ISO3>-<HEADEND>-<DEV>`)."""

  raw_id: str
  country: str
  headend: str
  device: str = "X"

  @classmethod
  def parse(cls, value: str) -> GracenoteLineupId:
    cleaned = value.strip().upper()
    if cleaned.startswith("SD:"):
      cleaned = cleaned[3:].strip()

    m = GRACENOTE_LINEUP_ID_RE.match(cleaned)
    if not m:
      raise LineupRetrieverError(
        f"Invalid Schedules Direct lineup ID {value!r}. Expected Gracenote "
        "format '<ISO3>-<HEADEND>-<DEVICE>' (e.g. 'CAN-0000001-X' or "
        "'USA-NY10001-X')."
      )
    country = m.group("country")
    if country == "TVG":
      raise LineupRetrieverError(
        f"Invalid Schedules Direct lineup ID {value!r}. Expected Gracenote "
        "format '<ISO3>-<HEADEND>-<DEVICE>' (e.g. 'CAN-0000001-X' or "
        "'USA-NY10001-X')."
      )
    headend = m.group("headend")
    device = m.group("device") or "DEFAULT"
    canonical = (
      f"{country}-{headend}-{device}"
      if m.group("device")
      else f"{country}-{headend}"
    )
    return cls(
      raw_id=canonical, country=country, headend=headend, device=device
    )


@dataclass(slots=True)
class LineupDiff:
  """Changes detected between previous and newly retrieved raw SD lineups."""

  added_chnos: list[int] = field(default_factory=list)
  removed_chnos: list[int] = field(default_factory=list)
  modified_chnos: list[int] = field(default_factory=list)

  @property
  def has_changes(self) -> bool:
    return bool(self.added_chnos or self.removed_chnos or self.modified_chnos)

  def to_dict(self) -> dict[str, Any]:
    return {
      "added_chnos": self.added_chnos,
      "removed_chnos": self.removed_chnos,
      "modified_chnos": self.modified_chnos,
      "has_changes": self.has_changes,
    }

  @classmethod
  def from_dict(cls, data: Mapping[str, Any] | None) -> LineupDiff:
    if not data:
      return cls()
    return cls(
      added_chnos=[int(x) for x in data.get("added_chnos", [])],
      removed_chnos=[int(x) for x in data.get("removed_chnos", [])],
      modified_chnos=[int(x) for x in data.get("modified_chnos", [])],
    )


@dataclass(slots=True)
class LineupRetrievalResult:
  """Result of Phase (1) raw Schedules Direct lineup retrieval."""

  lineup_id: GracenoteLineupId
  raw_lineup: RawSdLineup
  from_cache: bool
  age_days: float
  diff: LineupDiff
  snapshot_path: Path
  lineup: CableLineup | None = None
  projection_digest: str = ""
  saved_timestamp: float = 0.0


def build_default_provider(
  config: AppConfig,
  lineup_keys: Sequence[str] | None = None,
) -> SchedulesDirectLineupProvider:
  """Construct the default `SchedulesDirectLineupProvider` from `AppConfig`."""
  cache_dir = config.resolve_path(config.cache_dir)
  lu_configs = (
    [config.for_lineup(k).lineup for k in lineup_keys]
    if lineup_keys
    else [config.lineup]
  )
  sd_cfg = next(
    (
      lu.schedules_direct
      for lu in lu_configs
      if lu.schedules_direct.username.strip()
    ),
    config.lineup.schedules_direct,
  )
  sd_auto_add = any(lu.schedules_direct.auto_add_lineup for lu in lu_configs)
  return SchedulesDirectLineupProvider(
    username=sd_cfg.username,
    password=sd_cfg.password,
    base_url=DEFAULT_SD_BASE_URL,
    token_cache_path=cache_dir / "sd_token.json",
    auto_add_lineup=sd_auto_add,
  )


def _index_raw_dials(
  raw_lineup: RawSdLineup,
) -> dict[int, tuple[str, tuple[tuple[str, str, str, str], ...]]]:
  stations_by_id: dict[str, Mapping[str, Any]] = {
    str(st["stationID"]).strip(): st
    for st in (raw_lineup.raw_payload.get("stations") or ())
    if isinstance(st, Mapping) and st.get("stationID")
  }
  by_chno: dict[int, list[tuple[str, str, str, str]]] = {}
  labels: dict[int, str] = {}
  for idx, entry in enumerate(raw_lineup.raw_payload.get("map") or (), start=1):
    if not isinstance(entry, Mapping):
      continue
    sid = str(entry.get("stationID") or "").strip()
    dial = parse_sd_map_channel(entry, fallback_seq=idx)
    st = stations_by_id.get(sid, {})
    labels.setdefault(dial.chno, dial.display)
    by_chno.setdefault(dial.chno, []).append(
      (
        sid,
        str(st.get("name") or ""),
        str(st.get("callsign") or ""),
        str(st.get("affiliate") or ""),
      )
    )
  return {
    chno: (labels[chno], tuple(sorted(items)))
    for chno, items in by_chno.items()
  }


def compute_raw_sd_diff(
  previous: RawSdLineup | None, current: RawSdLineup
) -> LineupDiff:
  """Compare two `RawSdLineup` snapshots across dials and station metadata."""
  curr_by_no = _index_raw_dials(current)
  if previous is None:
    return LineupDiff(
      added_chnos=sorted(
        curr_by_no, key=lambda c: dial_sort_key(c, curr_by_no[c][0])
      )
    )

  prev_by_no = _index_raw_dials(previous)
  added = sorted(
    set(curr_by_no) - set(prev_by_no),
    key=lambda c: dial_sort_key(c, curr_by_no[c][0]),
  )
  removed = sorted(
    set(prev_by_no) - set(curr_by_no),
    key=lambda c: dial_sort_key(c, prev_by_no[c][0]),
  )
  modified = [
    chno
    for chno in sorted(
      set(curr_by_no) & set(prev_by_no),
      key=lambda c: dial_sort_key(c, curr_by_no[c][0]),
    )
    if prev_by_no[chno] != curr_by_no[chno]
  ]
  return LineupDiff(
    added_chnos=added, removed_chnos=removed, modified_chnos=modified
  )


def snapshot_path_for(state_dir: Path, lineup_id: GracenoteLineupId) -> Path:
  """Return canonical lineup snapshot JSON path under `state/lineups/`."""
  return (
    state_dir / "lineups" / f"{sanitize_lineup_filename(lineup_id.raw_id)}.json"
  )


def _read_v2_snapshot(snap_path: Path) -> Mapping[str, Any] | None:
  raw = read_json_mapping(snap_path)
  if raw is None:
    return None
  if int(
    raw.get("schema_version") or 0
  ) != LINEUP_SNAPSHOT_SCHEMA_VERSION or not isinstance(
    raw.get("raw_sd"), Mapping
  ):
    return None
  return raw


def _write_snapshot_payload(
  snap_path: Path,
  *,
  saved_ts: float,
  lineup_id: GracenoteLineupId,
  raw_lineup: RawSdLineup,
  diff: LineupDiff,
  projected_lineup: CableLineup | None = None,
  projection_digest: str = "",
) -> None:
  payload: dict[str, Any] = {
    "schema_version": LINEUP_SNAPSHOT_SCHEMA_VERSION,
    "saved_timestamp": saved_ts,
    "retrieved_at": raw_lineup.retrieved_at,
    "lineup_id": lineup_id.raw_id,
    "last_diff": diff.to_dict(),
    "raw_sd": raw_lineup.to_dict(),
    "projection_digest": projection_digest,
    "lineup": (
      projected_lineup.to_dict() if projected_lineup is not None else None
    ),
  }
  write_private_json(snap_path, payload)


def save_projected_lineup_to_snapshot(
  snap_path: Path,
  raw_lineup: RawSdLineup,
  projected_lineup: CableLineup,
  projection_digest: str,
  *,
  diff: LineupDiff | None = None,
  saved_timestamp: float | None = None,
) -> None:
  """Persist Phase 3 projected/grouped `CableLineup` inside the v2 snapshot."""
  parsed_id = GracenoteLineupId.parse(raw_lineup.lineup_id)
  ts = saved_timestamp if saved_timestamp is not None else time.time()
  active_diff = diff if diff is not None else LineupDiff()
  if diff is None:
    existing = _read_v2_snapshot(snap_path)
    if existing is not None:
      if saved_timestamp is None and existing.get("saved_timestamp"):
        ts = float(existing["saved_timestamp"])
      active_diff = LineupDiff.from_dict(existing.get("last_diff"))
  _write_snapshot_payload(
    snap_path,
    saved_ts=ts,
    lineup_id=parsed_id,
    raw_lineup=raw_lineup,
    diff=active_diff,
    projected_lineup=projected_lineup,
    projection_digest=projection_digest,
  )


def load_cached_raw_lineup(
  config: AppConfig,
  *,
  parsed_id: GracenoteLineupId | None = None,
  snap_path: Path | None = None,
) -> LineupRetrievalResult | None:
  """Load a cached v2 raw lineup snapshot from disk with zero network I/O."""
  eff_snap: Path | None = snap_path
  try:
    eff_id = (
      parsed_id
      if parsed_id is not None
      else GracenoteLineupId.parse(config.lineup.lineup_id)
    )
    if eff_snap is None:
      state_dir = config.resolve_path(config.state.state_dir)
      eff_snap = snapshot_path_for(state_dir, eff_id)
    raw = _read_v2_snapshot(eff_snap)
    if raw is None:
      return None
    saved_ts = float(raw.get("saved_timestamp", eff_snap.stat().st_mtime))
    age_sec = max(0.0, time.time() - saved_ts)
    previous_raw = RawSdLineup.from_dict(raw["raw_sd"])
    cached_diff = LineupDiff.from_dict(raw.get("last_diff"))
    cached_proj = (
      CableLineup.from_dict(raw["lineup"])
      if isinstance(raw.get("lineup"), Mapping)
      else None
    )
    proj_digest = str(raw.get("projection_digest") or "")
    return LineupRetrievalResult(
      lineup_id=eff_id,
      raw_lineup=previous_raw,
      from_cache=True,
      age_days=round(age_sec / 86400.0, 2),
      diff=cached_diff,
      snapshot_path=eff_snap,
      lineup=cached_proj,
      projection_digest=proj_digest,
      saved_timestamp=saved_ts,
    )
  except (
    LineupRetrieverError,
    OSError,
    ValueError,
    KeyError,
    TypeError,
  ) as exc:
    if eff_snap is not None and eff_snap.is_file():
      logger.warning(
        "Failed to load cached lineup snapshot %s: %s", eff_snap, exc
      )
    return None


async def retrieve_raw_lineup(
  config: AppConfig,
  *,
  force_refresh: bool = False,
  dry_run: bool = False,
  provider: LineupProvider | None = None,
) -> LineupRetrievalResult:
  """Retrieve full raw SD lineup payload on a monthly cadence (30d TTL)."""
  raw_id_input = config.lineup.lineup_id
  parsed_id = GracenoteLineupId.parse(raw_id_input)
  active_provider: LineupProvider = (
    provider if provider is not None else build_default_provider(config)
  )

  state_dir = config.resolve_path(config.state.state_dir)
  snap_path = snapshot_path_for(state_dir, parsed_id)
  refresh_sec = max(0.0, config.lineup.refresh_days) * 86400.0

  cached = load_cached_raw_lineup(
    config, parsed_id=parsed_id, snap_path=snap_path
  )
  previous_raw: RawSdLineup | None = cached.raw_lineup if cached else None
  if cached is not None:
    check_now = time.time()
    sched_win = config.schedule_window(now=check_now)
    if (
      not force_refresh
      and refresh_sec > 0
      and is_cache_fresh(
        cached.saved_timestamp,
        refresh_sec,
        now=check_now,
        schedule_window=sched_win,
      )
    ):
      return cached

  try:
    fresh_raw = await active_provider.fetch_raw_lineup(
      parsed_id.raw_id,
      postal_code=config.lineup.postal_code,
    )
  except LineupBackendError as exc:
    raise LineupRetrieverError(str(exc)) from exc

  diff = compute_raw_sd_diff(previous_raw, fresh_raw)
  now_ts = time.time()
  if not dry_run:
    _write_snapshot_payload(
      snap_path,
      saved_ts=now_ts,
      lineup_id=parsed_id,
      raw_lineup=fresh_raw,
      diff=diff,
    )

  return LineupRetrievalResult(
    lineup_id=parsed_id,
    raw_lineup=fresh_raw,
    from_cache=False,
    age_days=0.0,
    diff=diff,
    snapshot_path=snap_path,
    saved_timestamp=now_ts,
  )

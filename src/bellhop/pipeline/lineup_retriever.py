"""Phase (1): Lineup Retriever (Schedules Direct / Gracenote & YAML).

Lineup Snapshot Schema (`state/lineups/<lineup_id>.json`)
---------------------------------------------------------
```json
{
  "saved_timestamp": 1763510400.0,
  "retrieved_at": "2026-11-19T00:00:00+00:00",
  "lineup_id": "CAN-BELLFIBE-MTL-X",
  "backend": "yaml",
  "last_diff": {
    "added_chnos": [],
    "removed_chnos": [],
    "modified_chnos": [],
    "has_changes": false
  },
  "lineup": {
    "lineup_id": "CAN-BELLFIBE-MTL-X",
    "provider": "Sample Fiber TV",
    "market": "Sample Market",
    "postal_prefix": "",
    "retrieved_at": "...",
    "metadata": {},
    "channels": [ /* LineupChannelDict entries */ ]
  }
}
```
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bellhop.common.dial import dial_sort_key
from bellhop.common.file_utils import write_private_text
from bellhop.config import (
  DEFAULT_SD_BASE_URL,
  AppConfig,
)
from bellhop.pipeline.dial_grouping import assign_dial_contiguous_groups
from bellhop.pipeline.iptv_org import (
  IptvOrgIndex,
  IptvOrgLoadResult,
  IptvOrgStore,
)
from bellhop.pipeline.lineup_loader import (
  DEFAULT_BELL_FIBE_MTL_LINEUP_ID,
  CableLineup,
)
from bellhop.pipeline.models import (
  LineupChannel,
  PipelineProgressCallback,
)
from bellhop.pipeline.providers import (
  LineupBackendError,
  LineupProvider,
  SchedulesDirectLineupProvider,
  YamlLineupProvider,
)
from bellhop.pipeline.providers.normalizer import populate_sibling_exclusions

# Gracenote / Schedules Direct SD-JSON lineupId convention:
# <ISO3_COUNTRY>-<HEADEND_CODE>-<DEVICE_TYPE>
# Examples: "USA-NY10001-X", "CAN-0000001-X", "CAN-BELLFIBE-MTL-X",
# "CAN-OTA-H3B1A1"
GRACENOTE_LINEUP_ID_RE = re.compile(
  r"^(?P<country>[A-Z]{3})-(?P<headend>[A-Z0-9][A-Z0-9_-]*?)(?:-(?P<device>[A-Z0-9]+))?$"
)


class LineupRetrieverError(LineupBackendError):
  """Raised when a lineup ID is invalid or retrieval fails on all backends."""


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
    for prefix in ("SD:", "YAML:"):
      if cleaned.startswith(prefix):
        cleaned = cleaned[len(prefix) :].strip()
        break

    m = GRACENOTE_LINEUP_ID_RE.match(cleaned)
    if not m:
      raise LineupRetrieverError(
        f"Invalid lineup ID {value!r}. Expected Gracenote format "
        f"'<ISO3>-<HEADEND>-<DEVICE>' (e.g. 'USA-NY10001-X', "
        f"'USA-OTA-10001', or '{DEFAULT_BELL_FIBE_MTL_LINEUP_ID}')."
      )
    country = m.group("country")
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
  """Changes detected between previous and newly retrieved lineups."""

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
  def from_dict(cls, data: dict[str, Any] | None) -> LineupDiff:
    if not data:
      return cls()
    return cls(
      added_chnos=[int(x) for x in data.get("added_chnos", [])],
      removed_chnos=[int(x) for x in data.get("removed_chnos", [])],
      modified_chnos=[int(x) for x in data.get("modified_chnos", [])],
    )


@dataclass(slots=True)
class LineupRetrievalResult:
  """Result of Phase (1) cable lineup retrieval."""

  lineup_id: GracenoteLineupId
  lineup: CableLineup
  backend: str
  from_cache: bool
  age_days: float
  diff: LineupDiff
  snapshot_path: Path


def build_default_providers(config: AppConfig) -> list[LineupProvider]:
  """Construct the ordered registry of lineup providers from `AppConfig`."""
  cache_dir = config.resolve_path(config.cache_dir)
  yaml_path = config.resolve_path(config.lineup.file)
  sd_cfg = config.lineup.schedules_direct

  return [
    SchedulesDirectLineupProvider(
      username=sd_cfg.username,
      password=sd_cfg.password,
      base_url=DEFAULT_SD_BASE_URL,
      token_cache_path=cache_dir / "sd_token.json",
      auto_add_lineup=sd_cfg.auto_add_lineup,
    ),
    YamlLineupProvider(yaml_path),
  ]


def select_lineup_provider(
  lineup_id: str,
  *,
  backend_hint: str = "auto",
  providers: list[LineupProvider],
) -> LineupProvider:
  """Select matching `LineupProvider` for `lineup_id` and `backend_hint`."""
  norm_hint = (backend_hint or "auto").strip().lower().replace("-", "_")
  if norm_hint == "sd":
    norm_hint = "schedules_direct"

  # In "auto" mode, prefer curated YAML for the built-in Bell Fibe default ID
  # when YAML exists
  if norm_hint == "auto":
    for p in providers:
      if (
        p.backend_name == "yaml"
        and p.supports(lineup_id, backend_hint="auto")
        and lineup_id.strip().upper()
        in {DEFAULT_BELL_FIBE_MTL_LINEUP_ID, "CAN-BELLFIBE-QC-X"}
      ):
        return p

  for provider in providers:
    if provider.supports(lineup_id, backend_hint=norm_hint):
      return provider

  available = ", ".join(p.backend_name for p in providers)
  raise LineupRetrieverError(
    f"No lineup provider matched lineup_id={lineup_id!r} (backend={norm_hint!r}; "
    f"registered backends: {available})."
  )


def compute_lineup_diff(
  previous: CableLineup | None, current: CableLineup
) -> LineupDiff:
  """Compare two CableLineup snapshots by channel number and metadata."""
  if previous is None:
    return LineupDiff(added_chnos=[ch.chno for ch in current.channels])

  prev_by_no: dict[int, LineupChannel] = {
    ch.chno: ch for ch in previous.channels
  }
  curr_by_no: dict[int, LineupChannel] = {
    ch.chno: ch for ch in current.channels
  }

  added = sorted(set(curr_by_no) - set(prev_by_no), key=dial_sort_key)
  removed = sorted(set(prev_by_no) - set(curr_by_no), key=dial_sort_key)
  modified: list[int] = []

  for chno in sorted(set(curr_by_no) & set(prev_by_no), key=dial_sort_key):
    p = prev_by_no[chno]
    c = curr_by_no[chno]
    if (
      p.channel_number != c.channel_number
      or p.name != c.name
      or p.sd_chno != c.sd_chno
      or p.callsign != c.callsign
      or p.tvg_id != c.tvg_id
      or p.logo != c.logo
      or p.group != c.group
      or p.aliases != c.aliases
      or p.exclude != c.exclude
    ):
      modified.append(chno)

  return LineupDiff(
    added_chnos=added, removed_chnos=removed, modified_chnos=modified
  )


def _snapshot_path_for(state_dir: Path, lineup_id: GracenoteLineupId) -> Path:
  safe_name = re.sub(r"[^A-Za-z0-9_-]+", "_", lineup_id.raw_id)
  return state_dir / "lineups" / f"{safe_name}.json"


def _filter_excluded_audio(
  channels: list[LineupChannel],
) -> list[LineupChannel]:
  return [c for c in channels if "music & audio" not in c.group.lower()]


def _filter_excluded_channels(
  channels: list[LineupChannel], excluded: set[int]
) -> list[LineupChannel]:
  return [
    c
    for c in channels
    if c.chno not in excluded
    and (c.sd_chno is None or c.sd_chno not in excluded)
  ]


def _apply_lineup_filters(
  lineup: CableLineup, config: AppConfig
) -> CableLineup:
  channels = list(lineup.channels)
  if config.lineup.excluded_channels:
    channels = _filter_excluded_channels(
      channels, config.lineup.excluded_channels
    )
  if config.lineup.exclude_audio:
    channels = _filter_excluded_audio(channels)
  return CableLineup(
    lineup_id=lineup.lineup_id,
    provider=lineup.provider,
    market=lineup.market,
    postal_prefix=lineup.postal_prefix,
    retrieved_at=lineup.retrieved_at,
    metadata=dict(lineup.metadata),
    channels=channels,
  )


async def retrieve_cable_lineup(
  config: AppConfig,
  *,
  force_refresh: bool = False,
  dry_run: bool = False,
  providers: list[LineupProvider] | None = None,
  iptv_org_store: IptvOrgStore | None = None,
  on_progress: PipelineProgressCallback | None = None,
) -> LineupRetrievalResult:
  """Retrieve target cable lineup on a monthly cadence (default 30 days).

  Persists updated snapshots and channel diffs across runs.
  """
  raw_id_input = config.lineup.lineup_id
  parsed_id = GracenoteLineupId.parse(raw_id_input)
  active_providers = (
    providers if providers is not None else build_default_providers(config)
  )
  chosen_provider = select_lineup_provider(
    raw_id_input,
    backend_hint=config.lineup.backend,
    providers=active_providers,
  )

  iptv_org_res: IptvOrgLoadResult | None = None
  iptv_org_index: IptvOrgIndex | None = None
  if chosen_provider.backend_name != "yaml" and config.lineup.iptv_org.enabled:
    active_iptv_org = iptv_org_store or IptvOrgStore()
    iptv_org_res = active_iptv_org.load_index()
    iptv_org_index = iptv_org_res.index

  state_dir = config.resolve_path(config.state.state_dir)
  snap_path = _snapshot_path_for(state_dir, parsed_id)
  refresh_sec = max(0.0, config.lineup.refresh_days) * 86400.0

  yaml_path = config.resolve_path(config.lineup.file)
  logos_path = yaml_path.parent.parent / "official_logos.json"
  if chosen_provider.backend_name == "yaml":
    source_mtime = max(
      yaml_path.stat().st_mtime if yaml_path.is_file() else 0.0,
      logos_path.stat().st_mtime if logos_path.is_file() else 0.0,
    )
  else:
    source_mtime = 0.0

  previous_lineup: CableLineup | None = None
  cached_diff = LineupDiff()

  if snap_path.is_file():
    try:
      raw = json.loads(snap_path.read_text(encoding="utf-8"))
      saved_ts = float(raw.get("saved_timestamp", snap_path.stat().st_mtime))
      saved_backend = str(raw.get("backend") or chosen_provider.backend_name)
      age_sec = max(0.0, time.time() - saved_ts)
      previous_lineup = CableLineup.from_dict(raw.get("lineup") or {})
      cached_diff = LineupDiff.from_dict(raw.get("last_diff"))

      lineup_cache_fresh = (
        not force_refresh
        and refresh_sec > 0
        and age_sec <= refresh_sec
        and saved_ts >= source_mtime
        and saved_backend == chosen_provider.backend_name
      )
      prev_revision = str(
        previous_lineup.metadata.get("iptv_org_revision") or ""
      )
      iptv_org_needs_reapply = (
        chosen_provider.backend_name != "yaml"
        and iptv_org_res is not None
        and not iptv_org_res.index.is_empty
        and (
          not bool(previous_lineup.metadata.get("iptv_org_enriched"))
          or prev_revision != iptv_org_res.revision
        )
      )

      if lineup_cache_fresh and not iptv_org_needs_reapply:
        return LineupRetrievalResult(
          lineup_id=parsed_id,
          lineup=_apply_lineup_filters(previous_lineup, config),
          backend=chosen_provider.backend_name,
          from_cache=True,
          age_days=round(age_sec / 86400.0, 2),
          diff=cached_diff,
          snapshot_path=snap_path,
        )

      if (
        lineup_cache_fresh
        and iptv_org_needs_reapply
        and iptv_org_res is not None
        and iptv_org_index is not None
      ):
        re_grouped = CableLineup.from_dict(previous_lineup.to_dict())
        country_hint = (
          parsed_id.country if parsed_id.country in {"CAN", "USA"} else "CAN"
        )
        assign_dial_contiguous_groups(
          re_grouped.channels,
          iptv_org_index=iptv_org_index,
          market=re_grouped.market,
          country=country_hint,
          on_progress=on_progress,
          label=re_grouped.provider or parsed_id.raw_id,
        )
        populate_sibling_exclusions(re_grouped.channels)
        re_grouped.metadata["iptv_org_enriched"] = True
        re_grouped.metadata["iptv_org_station_count"] = (
          iptv_org_index.station_count
        )
        re_grouped.metadata["iptv_org_revision"] = iptv_org_res.revision
        re_diff = compute_lineup_diff(previous_lineup, re_grouped)
        if not dry_run:
          payload = {
            "saved_timestamp": saved_ts,
            "retrieved_at": re_grouped.retrieved_at,
            "lineup_id": parsed_id.raw_id,
            "backend": chosen_provider.backend_name,
            "last_diff": re_diff.to_dict(),
            "lineup": re_grouped.to_dict(),
          }
          write_private_text(
            snap_path, json.dumps(payload, indent=2, ensure_ascii=False)
          )
        return LineupRetrievalResult(
          lineup_id=parsed_id,
          lineup=_apply_lineup_filters(re_grouped, config),
          backend=chosen_provider.backend_name,
          from_cache=False,
          age_days=round(age_sec / 86400.0, 2),
          diff=re_diff,
          snapshot_path=snap_path,
        )
    except (OSError, ValueError, KeyError, TypeError):
      previous_lineup = None

  try:
    fresh_lineup = await chosen_provider.retrieve_lineup(
      raw_id_input,
      postal_code=config.lineup.postal_code,
      excluded_channels=None,
      iptv_org_index=iptv_org_index,
      on_progress=on_progress,
    )
  except LineupBackendError as exc:
    raise LineupRetrieverError(str(exc)) from exc

  if iptv_org_res is not None and not iptv_org_res.index.is_empty:
    fresh_lineup.metadata["iptv_org_revision"] = iptv_org_res.revision

  diff = compute_lineup_diff(previous_lineup, fresh_lineup)

  if not dry_run:
    payload = {
      "saved_timestamp": time.time(),
      "retrieved_at": fresh_lineup.retrieved_at,
      "lineup_id": parsed_id.raw_id,
      "backend": chosen_provider.backend_name,
      "last_diff": diff.to_dict(),
      "lineup": fresh_lineup.to_dict(),
    }
    write_private_text(
      snap_path, json.dumps(payload, indent=2, ensure_ascii=False)
    )

  return LineupRetrievalResult(
    lineup_id=parsed_id,
    lineup=_apply_lineup_filters(fresh_lineup, config),
    backend=chosen_provider.backend_name,
    from_cache=False,
    age_days=0.0,
    diff=diff,
    snapshot_path=snap_path,
  )

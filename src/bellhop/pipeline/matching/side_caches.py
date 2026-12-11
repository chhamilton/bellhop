"""Independent Side A (SD lineup) and Side B (Xtream catalog) match caches."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bellhop.common.file_utils import write_private_text
from bellhop.pipeline.lineup_loader import RawSdLineup
from bellhop.pipeline.matching.engine import ThreeBandMatcher
from bellhop.pipeline.matching.languages import compute_languages_digest
from bellhop.pipeline.matching.lineup_importer import (
  SdLineupImporter,
  infer_direction_from_stations,
)
from bellhop.pipeline.matching.models import (
  MATCHER_ALGO_VERSION,
  RuleDiagnostic,
  SideDiagnostics,
)
from bellhop.pipeline.matching.overrides import PlaylistOverrides
from bellhop.pipeline.matching.preprocessor import (
  PlaylistPreprocessor,
  build_default_preprocessor,
)
from bellhop.pipeline.models import (
  PipelineProgressCallback,
  PipelineProgressEvent,
)
from bellhop.xtream.client import XtreamStream

SIDE_CACHE_SCHEMA_VERSION = 1


def compute_file_sha256(path: Path | None) -> str:
  """Return SHA-256 hex digest for `path`, or `'none'` when omitted."""
  if path is None:
    return "none"
  if not path.is_file():
    raise FileNotFoundError(f"Configured include file not found: {path}")
  return hashlib.sha256(path.read_bytes()).hexdigest()[:24]


def compute_sd_overrides_digest(paths: Sequence[Path]) -> str:
  """Compute deterministic digest across ordered SD override file paths."""
  if not paths:
    return "none"
  h = hashlib.sha256()
  for p in paths:
    if not p.is_file():
      raise FileNotFoundError(f"Schedules Direct overrides file not found: {p}")
    h.update(str(p).encode("utf-8"))
    h.update(b"\x00")
    h.update(p.read_bytes())
    h.update(b"\x00")
  return h.hexdigest()[:24]


def _canonical_json_sha256(payload: object) -> str:
  raw = json.dumps(
    payload,
    sort_keys=True,
    separators=(",", ":"),
    ensure_ascii=False,
  )
  return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _station_matching_record(
  station: Mapping[str, Any],
  *,
  lineup_id: str,
  default_direction: str | None,
) -> dict[str, Any]:
  home_country = "CA" if lineup_id.upper().startswith("CAN-") else "US"
  return {
    "stationID": str(station.get("stationID") or "").strip(),
    "home_country": home_country,
    "lineup_id": lineup_id,
    "default_direction": default_direction or "",
    "name": station.get("name"),
    "callsign": station.get("callsign"),
    "affiliate": station.get("affiliate"),
    "isRadioStation": bool(station.get("isRadioStation", False)),
    "broadcastLanguage": list(station.get("broadcastLanguage") or ()),
    "descriptionLanguage": list(station.get("descriptionLanguage") or ()),
    "broadcaster": station.get("broadcaster") or {},
  }


def collect_unique_sd_stations(
  raw_lineups: Sequence[RawSdLineup],
) -> list[tuple[str, str | None, dict[str, Any]]]:
  """Collect unique `(lineup_id, default_direction, station_dict)` items."""
  per_sid: dict[str, tuple[str, str | None, dict[str, Any]]] = {}
  for raw_lu in raw_lineups:
    stations = [
      st
      for st in (raw_lu.raw_payload.get("stations") or ())
      if isinstance(st, Mapping) and st.get("stationID")
    ]
    default_dir = infer_direction_from_stations(stations)
    for st in stations:
      sid = str(st["stationID"]).strip()
      if sid and sid not in per_sid:
        per_sid[sid] = (raw_lu.lineup_id, default_dir, dict(st))
  return [per_sid[sid] for sid in sorted(per_sid)]


@dataclass(frozen=True, slots=True)
class SideACacheEntry:
  """Cached `iptv-org` station/feed match for one SD `station_id`."""

  station_id: str
  status: str  # "matched" | "unmatched" | "missing_affiliate_feed" | "dropped"
  channel_id: str | None = None
  feed_id: str | None = None
  band: str | None = None
  step: str | None = None
  name: str = ""
  callsign: str | None = None

  def to_dict(self) -> dict[str, Any]:
    return {
      "station_id": self.station_id,
      "status": self.status,
      "channel_id": self.channel_id,
      "feed_id": self.feed_id,
      "band": self.band,
      "step": self.step,
      "name": self.name,
      "callsign": self.callsign,
    }

  @classmethod
  def from_dict(cls, raw: Mapping[str, Any]) -> SideACacheEntry:
    cs = raw.get("callsign")
    return cls(
      station_id=str(raw["station_id"]),
      status=str(raw.get("status") or "unmatched"),
      channel_id=str(raw["channel_id"]) if raw.get("channel_id") else None,
      feed_id=str(raw["feed_id"]) if raw.get("feed_id") else None,
      band=str(raw["band"]) if raw.get("band") else None,
      step=str(raw["step"]) if raw.get("step") else None,
      name=str(raw.get("name") or ""),
      callsign=str(cs) if cs else None,
    )


@dataclass(slots=True)
class SideACacheDocument:
  """Persistent Side A lineup match cache (`state/match_lineup_cache.json`)."""

  fingerprint: str
  iptv_org_revision: str
  languages_digest: str
  overrides_digest: str
  algo_version: int = MATCHER_ALGO_VERSION
  schema_version: int = SIDE_CACHE_SCHEMA_VERSION
  updated_at: str = ""
  entries: dict[str, SideACacheEntry] = field(default_factory=dict)
  diagnostics: SideDiagnostics = field(default_factory=SideDiagnostics)

  def to_dict(self) -> dict[str, Any]:
    return {
      "schema_version": self.schema_version,
      "algo_version": self.algo_version,
      "fingerprint": self.fingerprint,
      "iptv_org_revision": self.iptv_org_revision,
      "languages_digest": self.languages_digest,
      "overrides_digest": self.overrides_digest,
      "updated_at": self.updated_at,
      "entries": [self.entries[sid].to_dict() for sid in sorted(self.entries)],
      "diagnostics": self.diagnostics.to_dict(),
    }

  @classmethod
  def from_dict(cls, raw: Mapping[str, Any]) -> SideACacheDocument:
    entries: dict[str, SideACacheEntry] = {}
    for item in raw.get("entries") or ():
      if isinstance(item, Mapping) and item.get("station_id"):
        ent = SideACacheEntry.from_dict(item)
        entries[ent.station_id] = ent
    diag_raw = raw.get("diagnostics")
    diag = (
      SideDiagnostics.from_dict(dict(diag_raw))
      if isinstance(diag_raw, Mapping)
      else SideDiagnostics()
    )
    return cls(
      schema_version=int(
        raw.get("schema_version") or SIDE_CACHE_SCHEMA_VERSION
      ),
      algo_version=int(raw.get("algo_version") or MATCHER_ALGO_VERSION),
      fingerprint=str(raw.get("fingerprint") or ""),
      iptv_org_revision=str(raw.get("iptv_org_revision") or ""),
      languages_digest=str(raw.get("languages_digest") or ""),
      overrides_digest=str(raw.get("overrides_digest") or "none"),
      updated_at=str(raw.get("updated_at") or ""),
      entries=entries,
      diagnostics=diag,
    )


@dataclass(frozen=True, slots=True)
class SideBCacheEntry:
  """Cached `iptv-org` match for one `(category_name, stream_name)` pair."""

  category_name: str
  stream_name: str
  status: str  # "matched" | "unmatched" | "missing_affiliate_feed" | "dropped"
  channel_id: str | None = None
  feed_id: str | None = None
  band: str | None = None
  step: str | None = None
  raw_title: str = ""
  tech_tags: tuple[str, ...] = ()

  @property
  def key(self) -> tuple[str, str]:
    return (self.category_name, self.stream_name)

  def to_dict(self) -> dict[str, Any]:
    return {
      "category_name": self.category_name,
      "stream_name": self.stream_name,
      "status": self.status,
      "channel_id": self.channel_id,
      "feed_id": self.feed_id,
      "band": self.band,
      "step": self.step,
      "raw_title": self.raw_title,
      "tech_tags": list(self.tech_tags),
    }

  @classmethod
  def from_dict(cls, raw: Mapping[str, Any]) -> SideBCacheEntry:
    return cls(
      category_name=str(raw.get("category_name") or ""),
      stream_name=str(raw.get("stream_name") or ""),
      status=str(raw.get("status") or "unmatched"),
      channel_id=str(raw["channel_id"]) if raw.get("channel_id") else None,
      feed_id=str(raw["feed_id"]) if raw.get("feed_id") else None,
      band=str(raw["band"]) if raw.get("band") else None,
      step=str(raw["step"]) if raw.get("step") else None,
      raw_title=str(raw.get("raw_title") or ""),
      tech_tags=tuple(str(t) for t in (raw.get("tech_tags") or ())),
    )


@dataclass(slots=True)
class SideBCacheDocument:
  """Persistent Side B provider cache (`match_provider_cache.json`)."""

  fingerprint: str
  iptv_org_revision: str
  languages_digest: str
  preprocess_digest: str
  overrides_digest: str
  algo_version: int = MATCHER_ALGO_VERSION
  schema_version: int = SIDE_CACHE_SCHEMA_VERSION
  updated_at: str = ""
  entries: dict[tuple[str, str], SideBCacheEntry] = field(default_factory=dict)
  diagnostics: SideDiagnostics = field(default_factory=SideDiagnostics)

  def to_dict(self) -> dict[str, Any]:
    ordered_keys = sorted(self.entries)
    return {
      "schema_version": self.schema_version,
      "algo_version": self.algo_version,
      "fingerprint": self.fingerprint,
      "iptv_org_revision": self.iptv_org_revision,
      "languages_digest": self.languages_digest,
      "preprocess_digest": self.preprocess_digest,
      "overrides_digest": self.overrides_digest,
      "updated_at": self.updated_at,
      "entries": [self.entries[k].to_dict() for k in ordered_keys],
      "diagnostics": self.diagnostics.to_dict(),
    }

  @classmethod
  def from_dict(cls, raw: Mapping[str, Any]) -> SideBCacheDocument:
    entries: dict[tuple[str, str], SideBCacheEntry] = {}
    for item in raw.get("entries") or ():
      if isinstance(item, Mapping):
        ent = SideBCacheEntry.from_dict(item)
        entries[ent.key] = ent
    diag_raw = raw.get("diagnostics")
    diag = (
      SideDiagnostics.from_dict(dict(diag_raw))
      if isinstance(diag_raw, Mapping)
      else SideDiagnostics()
    )
    return cls(
      schema_version=int(
        raw.get("schema_version") or SIDE_CACHE_SCHEMA_VERSION
      ),
      algo_version=int(raw.get("algo_version") or MATCHER_ALGO_VERSION),
      fingerprint=str(raw.get("fingerprint") or ""),
      iptv_org_revision=str(raw.get("iptv_org_revision") or ""),
      languages_digest=str(raw.get("languages_digest") or ""),
      preprocess_digest=str(raw.get("preprocess_digest") or "builtin_default"),
      overrides_digest=str(raw.get("overrides_digest") or "none"),
      updated_at=str(raw.get("updated_at") or ""),
      entries=entries,
      diagnostics=diag,
    )


def load_side_a_cache(path: Path) -> SideACacheDocument | None:
  """Load `match_lineup_cache.json` if present and valid."""
  if not path.is_file():
    return None
  try:
    raw = json.loads(path.read_text(encoding="utf-8"))
  except (OSError, ValueError):
    return None
  if not isinstance(raw, Mapping):
    return None
  if int(raw.get("schema_version") or 0) != SIDE_CACHE_SCHEMA_VERSION:
    return None
  return SideACacheDocument.from_dict(raw)


def save_side_a_cache(doc: SideACacheDocument, path: Path) -> None:
  """Persist `SideACacheDocument` atomically with owner-only permissions."""
  write_private_text(
    path, json.dumps(doc.to_dict(), indent=2, ensure_ascii=False)
  )


def load_side_b_cache(path: Path) -> SideBCacheDocument | None:
  """Load `match_provider_cache.json` if present and valid."""
  if not path.is_file():
    return None
  try:
    raw = json.loads(path.read_text(encoding="utf-8"))
  except (OSError, ValueError):
    return None
  if not isinstance(raw, Mapping):
    return None
  if int(raw.get("schema_version") or 0) != SIDE_CACHE_SCHEMA_VERSION:
    return None
  return SideBCacheDocument.from_dict(raw)


def save_side_b_cache(doc: SideBCacheDocument, path: Path) -> None:
  """Persist `SideBCacheDocument` atomically with owner-only permissions."""
  write_private_text(
    path, json.dumps(doc.to_dict(), indent=2, ensure_ascii=False)
  )


def compute_side_a_fingerprint(
  unique_stations: Sequence[tuple[str, str | None, dict[str, Any]]],
  *,
  iptv_org_revision: str,
  languages_digest: str,
  overrides_digest: str,
) -> str:
  """Compute Side A fingerprint over SD station metadata + rule inputs."""
  records = [
    _station_matching_record(st, lineup_id=lu_id, default_direction=def_dir)
    for lu_id, def_dir, st in unique_stations
  ]
  return _canonical_json_sha256(
    {
      "schema": SIDE_CACHE_SCHEMA_VERSION,
      "algo": MATCHER_ALGO_VERSION,
      "iptv_org_revision": iptv_org_revision,
      "languages_digest": languages_digest,
      "overrides_digest": overrides_digest,
      "stations": records,
    }
  )


def compute_side_b_fingerprint(
  unique_pairs: Sequence[tuple[str, str]],
  *,
  iptv_org_revision: str,
  languages_digest: str,
  preprocess_digest: str,
  overrides_digest: str,
) -> str:
  """Compute Side B fingerprint strictly over unique `(group, title)` pairs."""
  return _canonical_json_sha256(
    {
      "schema": SIDE_CACHE_SCHEMA_VERSION,
      "algo": MATCHER_ALGO_VERSION,
      "iptv_org_revision": iptv_org_revision,
      "languages_digest": languages_digest,
      "preprocess_digest": preprocess_digest,
      "overrides_digest": overrides_digest,
      "pairs": [[cat, title] for cat, title in unique_pairs],
    }
  )


def _merge_sd_overrides(
  paths: Sequence[Path],
  matcher: ThreeBandMatcher,
) -> PlaylistOverrides | None:
  if not paths:
    return None
  if len(paths) == 1:
    return PlaylistOverrides.from_file(
      paths[0], matcher.channels, matcher.feeds_by_key
    )
  import yaml

  merged_rules: list[dict[str, Any]] = []
  for p in paths:
    # Validate single file headers/entries cleanly before merging rules.
    PlaylistOverrides.from_file(p, matcher.channels, matcher.feeds_by_key)
    raw_doc = yaml.safe_load(p.read_text(encoding="utf-8"))
    if isinstance(raw_doc, dict):
      rules_list = raw_doc.get("overrides", [])
      if isinstance(rules_list, list):
        merged_rules.extend(rules_list)
  return PlaylistOverrides.from_rules(
    merged_rules,
    matcher.channels,
    matcher.feeds_by_key,
    playlist="schedules_direct",
  )


def run_side_a_cached(
  raw_lineups: Sequence[RawSdLineup],
  *,
  matcher: ThreeBandMatcher,
  cache_path: Path,
  sd_override_paths: Sequence[Path] = (),
  languages_dir: Path | None = None,
  force_recompute: bool = False,
  dry_run: bool = False,
  on_progress: PipelineProgressCallback | None = None,
) -> tuple[SideACacheDocument, bool]:
  """Match unique SD stations once against `iptv-org` (with Side A cache)."""
  unique_stations = collect_unique_sd_stations(raw_lineups)
  ordered_ov_paths = list(dict.fromkeys(sd_override_paths))
  ov_digest = compute_sd_overrides_digest(ordered_ov_paths)
  lang_digest = compute_languages_digest(languages_dir)
  rev = matcher.revision
  fingerprint = compute_side_a_fingerprint(
    unique_stations,
    iptv_org_revision=rev,
    languages_digest=lang_digest,
    overrides_digest=ov_digest,
  )

  if not force_recompute:
    cached = load_side_a_cache(cache_path)
    if cached is not None and cached.fingerprint == fingerprint:
      return cached, False

  sd_overrides = _merge_sd_overrides(ordered_ov_paths, matcher)
  if sd_overrides is not None:
    sd_overrides.reset_diagnostics()

  importers: dict[tuple[str, str | None], SdLineupImporter] = {}
  entries: dict[str, SideACacheEntry] = {}
  total = len(unique_stations)

  if on_progress is not None and total > 0:
    on_progress(
      PipelineProgressEvent(
        stage="match",
        message="Matching SD lineups (Side A)",
        completed=0,
        total=total,
        detail=f"{total:,} unique stations",
      )
    )

  step = max(1, min(50, total // 20)) if total else 1
  for idx, (lu_id, def_dir, st) in enumerate(unique_stations, start=1):
    imp_key = (lu_id, def_dir)
    importer = importers.get(imp_key)
    if importer is None:
      importer = SdLineupImporter(
        lu_id, matcher.taxonomy, default_direction=def_dir
      )
      importers[imp_key] = importer

    sid = str(st["stationID"]).strip()
    name = str(st.get("name") or "").strip()
    cs = str(st.get("callsign") or "").strip() or None
    query = importer.parse(st)
    res = matcher.match(query, overrides=sd_overrides)

    if res.status == "matched" and res.channel_id:
      cid = matcher.resolve_canonical(res.channel_id)
      ch_obj = matcher.channels.get(cid)
      if ch_obj is None or ch_obj.closed is not None:
        entries[sid] = SideACacheEntry(
          station_id=sid,
          status="unmatched",
          band=res.band,
          step=res.step,
          name=name,
          callsign=cs,
        )
      else:
        entries[sid] = SideACacheEntry(
          station_id=sid,
          status="matched",
          channel_id=cid,
          feed_id=res.feed_id,
          band=res.band,
          step=res.step,
          name=name,
          callsign=cs,
        )
    else:
      status = (
        "dropped" if (query.dropped and res.band != "Override") else res.status
      )
      entries[sid] = SideACacheEntry(
        station_id=sid,
        status=status,
        band=res.band,
        step=res.step,
        name=name,
        callsign=cs,
      )

    if on_progress is not None and (idx % step == 0 or idx == total):
      on_progress(
        PipelineProgressEvent(
          stage="match",
          message="Matching SD lineups (Side A)",
          completed=idx,
          total=total,
          detail=f"{idx}/{total} stations",
          finished=(idx >= total),
        )
      )

  diag = (
    sd_overrides.build_diagnostics("sd_overrides", is_sd=True)
    if sd_overrides is not None
    else SideDiagnostics()
  )
  doc = SideACacheDocument(
    fingerprint=fingerprint,
    iptv_org_revision=rev,
    languages_digest=lang_digest,
    overrides_digest=ov_digest,
    updated_at=datetime.now(timezone.utc).isoformat(),
    entries=entries,
    diagnostics=diag,
  )
  if not dry_run:
    save_side_a_cache(doc, cache_path)
  return doc, True


def run_side_b_cached(
  streams: Sequence[XtreamStream],
  *,
  matcher: ThreeBandMatcher,
  cache_path: Path,
  preprocess_file: Path | None = None,
  overrides_file: Path | None = None,
  languages_dir: Path | None = None,
  force_recompute: bool = False,
  dry_run: bool = False,
  on_progress: PipelineProgressCallback | None = None,
) -> tuple[SideBCacheDocument, bool]:
  """Match unique `(category_name, stream_name)` pairs against `iptv-org`."""
  unique_pairs = sorted({(s.category_name, s.name) for s in streams})
  prep_digest = (
    compute_file_sha256(preprocess_file)
    if preprocess_file is not None
    else "builtin_default"
  )
  ov_digest = compute_file_sha256(overrides_file)
  lang_digest = compute_languages_digest(languages_dir)
  rev = matcher.revision
  fingerprint = compute_side_b_fingerprint(
    unique_pairs,
    iptv_org_revision=rev,
    languages_digest=lang_digest,
    preprocess_digest=prep_digest,
    overrides_digest=ov_digest,
  )

  if not force_recompute:
    cached = load_side_b_cache(cache_path)
    if cached is not None and cached.fingerprint == fingerprint:
      return cached, False

  prep: PlaylistPreprocessor = (
    PlaylistPreprocessor.from_file(preprocess_file, matcher.taxonomy)
    if preprocess_file is not None
    else build_default_preprocessor(matcher.taxonomy)
  )
  prep.reset_diagnostics()

  prov_overrides = (
    PlaylistOverrides.from_file(
      overrides_file, matcher.channels, matcher.feeds_by_key
    )
    if overrides_file is not None
    else None
  )
  if prov_overrides is not None:
    prov_overrides.reset_diagnostics()

  entries: dict[tuple[str, str], SideBCacheEntry] = {}
  total = len(unique_pairs)
  if on_progress is not None and total > 0:
    on_progress(
      PipelineProgressEvent(
        stage="match",
        message="Matching provider catalog (Side B)",
        completed=0,
        total=total,
        detail=f"{total:,} unique titles",
      )
    )

  step = max(1, min(200, total // 20)) if total else 1
  for idx, (cat_name, stream_name) in enumerate(unique_pairs, start=1):
    parsed = prep.parse(cat_name, stream_name)
    res = matcher.match(parsed, overrides=prov_overrides)

    if res.status == "matched" and res.channel_id:
      cid = matcher.resolve_canonical(res.channel_id)
      ch_obj = matcher.channels.get(cid)
      if ch_obj is None or ch_obj.closed is not None:
        entries[(cat_name, stream_name)] = SideBCacheEntry(
          category_name=cat_name,
          stream_name=stream_name,
          status="unmatched",
          band=res.band,
          step=res.step,
          raw_title=parsed.raw_title,
          tech_tags=parsed.tech_tags,
        )
      else:
        entries[(cat_name, stream_name)] = SideBCacheEntry(
          category_name=cat_name,
          stream_name=stream_name,
          status="matched",
          channel_id=cid,
          feed_id=res.feed_id,
          band=res.band,
          step=res.step,
          raw_title=parsed.raw_title,
          tech_tags=parsed.tech_tags,
        )
    else:
      status = (
        "dropped" if (parsed.dropped and res.band != "Override") else res.status
      )
      entries[(cat_name, stream_name)] = SideBCacheEntry(
        category_name=cat_name,
        stream_name=stream_name,
        status=status,
        band=res.band,
        step=res.step,
        raw_title=parsed.raw_title,
        tech_tags=parsed.tech_tags,
      )

    if on_progress is not None and (idx % step == 0 or idx == total):
      on_progress(
        PipelineProgressEvent(
          stage="match",
          message="Matching provider catalog (Side B)",
          completed=idx,
          total=total,
          detail=f"{idx:,}/{total:,} titles",
          finished=(idx >= total),
        )
      )

  prep_diag = (
    prep.build_diagnostics("preprocess")
    if preprocess_file is not None
    else SideDiagnostics()
  )
  ov_diag = (
    prov_overrides.build_diagnostics("provider_overrides", is_sd=False)
    if prov_overrides is not None
    else SideDiagnostics()
  )
  all_warnings: tuple[RuleDiagnostic, ...] = (
    *prep_diag.warnings,
    *ov_diag.warnings,
  )
  merged_hits = {
    **{f"preprocess:{k}": v for k, v in prep_diag.rule_hit_counts.items()},
    **{f"override:{k}": v for k, v in ov_diag.rule_hit_counts.items()},
  }
  doc = SideBCacheDocument(
    fingerprint=fingerprint,
    iptv_org_revision=rev,
    languages_digest=lang_digest,
    preprocess_digest=prep_digest,
    overrides_digest=ov_digest,
    updated_at=datetime.now(timezone.utc).isoformat(),
    entries=entries,
    diagnostics=SideDiagnostics(
      warnings=all_warnings, rule_hit_counts=merged_hits
    ),
  )
  if not dry_run:
    save_side_b_cache(doc, cache_path)
  return doc, True

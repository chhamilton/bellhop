"""Independent Side A (SD lineup) and Side B (Xtream catalog) match caches."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bellhop.common.file_utils import read_json_mapping, write_private_json
from bellhop.pipeline.lineup_loader import RawSdLineup
from bellhop.pipeline.matching._rules import iter_progress
from bellhop.pipeline.matching.engine import ThreeBandMatcher
from bellhop.pipeline.matching.languages import compute_languages_digest
from bellhop.pipeline.matching.lineup_importer import (
  SdLineupImporter,
  infer_direction_from_stations,
)
from bellhop.pipeline.matching.models import (
  MATCHER_ALGO_VERSION,
  MatchResult,
  RuleDiagnostic,
  SideDiagnostics,
)
from bellhop.pipeline.matching.overrides import PlaylistOverrides
from bellhop.pipeline.matching.preprocessor import (
  PlaylistPreprocessor,
  build_default_preprocessor,
)
from bellhop.pipeline.models import PipelineProgressCallback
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
    return asdict(self)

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
  is_fallback: bool = False

  @property
  def key(self) -> tuple[str, str]:
    return (self.category_name, self.stream_name)

  def to_dict(self) -> dict[str, Any]:
    out = asdict(self)
    out["tech_tags"] = list(self.tech_tags)
    return out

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
      is_fallback=bool(raw.get("is_fallback", False)),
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
  raw = read_json_mapping(path)
  if (
    raw is None
    or int(raw.get("schema_version") or 0) != SIDE_CACHE_SCHEMA_VERSION
  ):
    return None
  return SideACacheDocument.from_dict(raw)


def save_side_a_cache(doc: SideACacheDocument, path: Path) -> None:
  """Persist `SideACacheDocument` atomically with owner-only permissions."""
  write_private_json(path, doc.to_dict())


def load_side_b_cache(path: Path) -> SideBCacheDocument | None:
  """Load `match_provider_cache.json` if present and valid."""
  raw = read_json_mapping(path)
  if (
    raw is None
    or int(raw.get("schema_version") or 0) != SIDE_CACHE_SCHEMA_VERSION
  ):
    return None
  return SideBCacheDocument.from_dict(raw)


def save_side_b_cache(doc: SideBCacheDocument, path: Path) -> None:
  """Persist `SideBCacheDocument` atomically with owner-only permissions."""
  write_private_json(path, doc.to_dict())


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


def _resolve_entry_match(
  matcher: ThreeBandMatcher,
  res: MatchResult,
  *,
  dropped: bool,
) -> tuple[str, str | None, str | None]:
  if res.status == "matched" and res.channel_id:
    cid = matcher.resolve_canonical(res.channel_id)
    ch_obj = matcher.channels.get(cid)
    if ch_obj is None or ch_obj.closed is not None:
      return ("unmatched", None, None)
    return ("matched", cid, res.feed_id)
  status = "dropped" if (dropped and res.band != "Override") else res.status
  return (status, None, None)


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

  sd_overrides = PlaylistOverrides.from_files(
    ordered_ov_paths, matcher.channels, matcher.feeds_by_key
  )
  if sd_overrides is not None:
    sd_overrides.reset_diagnostics()

  importers: dict[tuple[str, str | None], SdLineupImporter] = {}
  entries: dict[str, SideACacheEntry] = {}
  for _idx, (lu_id, def_dir, st) in iter_progress(
    unique_stations,
    stage="match",
    message="Matching SD lineups (Side A)",
    unit="stations",
    cap=50,
    on_progress=on_progress,
  ):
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
    status, cid, fid = _resolve_entry_match(matcher, res, dropped=query.dropped)
    entries[sid] = SideACacheEntry(
      station_id=sid,
      status=status,
      channel_id=cid,
      feed_id=fid,
      band=res.band,
      step=res.step,
      name=name,
      callsign=cs,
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
  for _idx, (cat_name, stream_name) in iter_progress(
    unique_pairs,
    stage="match",
    message="Matching provider catalog (Side B)",
    unit="titles",
    cap=200,
    comma_idx=True,
    on_progress=on_progress,
  ):
    parsed = prep.parse(cat_name, stream_name)
    res = matcher.match(parsed, overrides=prov_overrides)
    status, cid, fid = _resolve_entry_match(
      matcher, res, dropped=parsed.dropped
    )
    entries[(cat_name, stream_name)] = SideBCacheEntry(
      category_name=cat_name,
      stream_name=stream_name,
      status=status,
      channel_id=cid,
      feed_id=fid,
      band=res.band,
      step=res.step,
      raw_title=parsed.raw_title,
      tech_tags=parsed.tech_tags,
      is_fallback=res.is_fallback,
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

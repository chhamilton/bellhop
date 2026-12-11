"""Phase (3)–(5) Stateful Channel Mapping Store and Incremental Reconciliation.

Persistent Mapping Schema (`state/channel_mapping.json`, `schema_version = 2`)
------------------------------------------------------------------------------
```json
{
  "schema_version": 2,
  "lineup_id": "CAN-BELLFIBE-MTL-X",
  "provider": "Sample Fiber TV",
  "market": "Sample Market",
  "created_at": "2026-11-18T00:00:00+00:00",
  "updated_at": "2026-11-19T00:00:00+00:00",
  "last_summary": {
    "was_empty_initial_run": false,
    "total_lineup_slots": 120,
    "matched_slots": 115,
    "unmatched_slots": 5,
    "slots_with_native_epg": 90,
    "unique_candidate_streams": 240,
    "raw_catalog_streams": 420,
    "candidate_reduction_percent": 42.86
  },
  "channels": {
    "58592": {
      "channel_id": "58592",
      "chno": 1108,
      "channel_number": "1108",
      "sd_chno": 108,
      "name": "RDS",
      "group": "Sports",
      "language": "fr",
      "gracenote_station_id": "58592",
      "preferred_stream_id": 410108,
      "preferred_source": "validated",
      "change_status": "unchanged",
      "candidates": [
        {
          "stream_id": 410108,
          "name": "CA FR: RDS FHD",
          "has_native_epg": true,
          "quality_tier": "fhd",
          "score": 136.5,
          "validation_status": "valid",
          "probe": { ... }
        }
      ]
    }
  }
}
```
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bellhop.common.accounts import UserAccount
from bellhop.common.dial import (
  default_channel_number,
  dial_sort_key,
  resolve_channel_id,
)
from bellhop.common.file_utils import write_private_text
from bellhop.common.text_utils import dedupe_casefold
from bellhop.config import AppConfig
from bellhop.pipeline.lineup_loader import CableLineup
from bellhop.pipeline.matching.engine import ThreeBandMatcher
from bellhop.pipeline.matching.side_caches import (
  SideACacheDocument,
  SideBCacheDocument,
)
from bellhop.pipeline.matching.two_sided import join_two_sided_candidates
from bellhop.pipeline.models import (
  LineupChannel,
  MappedChannel,
  MatchCandidate,
  PipelineProgressCallback,
  PipelineProgressEvent,
  ProbeResult,
  XtreamAccountInfo,
  XtreamStream,
)
from bellhop.pipeline.playlist import _resolve_stream_url
from bellhop.pipeline.validator import (
  ProgressCallback,
  StreamValidator,
  check_audio_language_compatibility,
  clone_probe_with_language_mismatch,
  normalize_audio_language_code,
  strip_slot_language_mismatch,
)
from bellhop.xtream.client import XtreamCatalog

VERIFIED_AUDIO_LANG_BONUS = 6.0
AUDIO_LANG_MISMATCH_PENALTY = 25.0

MAPPING_SCHEMA_VERSION = 2


def compute_url_fingerprint(url: str) -> str:
  """Return a deterministic short SHA-256 fingerprint for a stream URL."""
  cleaned = url.strip()
  if not cleaned:
    return ""
  return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:16]


def compute_catalog_membership_digest(catalog: XtreamCatalog) -> str:
  """Return SHA-256 digest over catalog `(stream_id, category, name)` tuples."""
  rows = sorted((s.stream_id, s.category_name, s.name) for s in catalog.streams)
  raw = json.dumps(rows, separators=(",", ":"), ensure_ascii=False)
  return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _candidate_url_fingerprint(
  stream: XtreamStream,
  config: AppConfig,
  *,
  account: UserAccount | None,
) -> str:
  direct = stream.direct_source.strip()
  if direct:
    return compute_url_fingerprint(direct)
  if config.xtream.server_url.strip():
    return compute_url_fingerprint(
      _resolve_stream_url(stream, config, account=account)
    )
  return ""


def _is_audio_lang_mismatch(cand: CandidateRecord) -> bool:
  return bool(cand.probe is not None and cand.probe.audio_language_mismatch)


def _is_legacy_alias_cand(cand: CandidateRecord) -> bool:
  return "legacy_alias" in cand.reasons


def _candidate_sort_key(
  cand: CandidateRecord,
) -> tuple[bool, bool, float, bool, int]:
  return (
    cand.validation_status == "invalid",
    _is_audio_lang_mismatch(cand),
    -cand.score,
    not cand.has_native_epg,
    cand.stream_id,
  )


@dataclass(slots=True)
class CandidateRecord:
  """Ranked stream candidate stored in the persistent channel mapping."""

  stream_id: int
  name: str
  category_name: str = ""
  stream_icon: str = ""
  epg_channel_id: str = ""
  direct_source: str = ""
  has_native_epg: bool = False
  quality_tier: str = "unknown"
  score: float = 0.0
  reasons: list[str] = field(default_factory=list)
  validation_status: str = "unvalidated"  # "unvalidated", "valid", "invalid"
  probe: ProbeResult | None = None
  url_fingerprint: str = ""

  def to_xtream_stream(self) -> XtreamStream:
    return XtreamStream(
      stream_id=self.stream_id,
      name=self.name,
      category_name=self.category_name,
      stream_icon=self.stream_icon,
      epg_channel_id=self.epg_channel_id,
      direct_source=self.direct_source,
    )

  def to_match_candidate(self) -> MatchCandidate:
    return MatchCandidate(
      stream=self.to_xtream_stream(),
      score=self.score,
      reasons=list(self.reasons),
      quality_tier=self.quality_tier,
      has_native_epg=self.has_native_epg,
      is_rebrand=_is_legacy_alias_cand(self),
    )

  def to_dict(self, *, redact_secret: str = "") -> dict[str, Any]:
    probe_dict = (
      self.probe.to_dict(redact_secret=redact_secret)
      if self.probe is not None
      else None
    )
    return {
      "stream_id": self.stream_id,
      "name": self.name,
      "category_name": self.category_name,
      "stream_icon": self.stream_icon,
      "epg_channel_id": self.epg_channel_id,
      "direct_source": self.direct_source,
      "has_native_epg": self.has_native_epg,
      "quality_tier": self.quality_tier,
      "score": self.score,
      "reasons": self.reasons,
      "validation_status": self.validation_status,
      "probe": probe_dict,
      "url_fingerprint": self.url_fingerprint,
    }

  @classmethod
  def from_dict(cls, data: dict[str, Any]) -> CandidateRecord:
    probe_raw = data.get("probe")
    return cls(
      stream_id=int(data["stream_id"]),
      name=str(data.get("name", "")),
      category_name=str(data.get("category_name", "")),
      stream_icon=str(data.get("stream_icon", "")),
      epg_channel_id=str(data.get("epg_channel_id", "")),
      direct_source=str(data.get("direct_source", "")),
      has_native_epg=bool(data.get("has_native_epg", False)),
      quality_tier=str(data.get("quality_tier", "unknown")),
      score=float(data.get("score", 0.0)),
      reasons=[str(r) for r in data.get("reasons", [])],
      validation_status=str(data.get("validation_status", "unvalidated")),
      probe=ProbeResult.from_dict(probe_raw)
      if isinstance(probe_raw, dict)
      else None,
      url_fingerprint=str(data.get("url_fingerprint", "")),
    )


@dataclass(slots=True)
class ChannelMappingSlot:
  """Stateful mapping record for a single canonical channel identity."""

  chno: int = 0
  name: str = ""
  group: str = "General"
  language: str = "en"
  channel_number: str = ""
  sd_chno: int | None = None
  callsign: str | None = None
  tvg_id: str | None = None
  gracenote_station_id: str | None = None
  pinned_stream_id: int | None = None
  preferred_stream_id: int | None = None
  # "pinned", "validated", "rough_match", or "none"
  preferred_source: str = "none"
  # "new", "unchanged", "upgraded", "upgraded_pending_validation",
  # "replaced_missing", "replaced_invalid", "candidates_updated", "unmatched"
  change_status: str = "new"
  change_detail: str = ""
  candidates: list[CandidateRecord] = field(default_factory=list)
  channel_id: str = ""

  def __post_init__(self) -> None:
    self.channel_number = default_channel_number(self.chno, self.channel_number)
    self.channel_id = resolve_channel_id(
      channel_id=self.channel_id,
      gracenote_station_id=self.gracenote_station_id,
      tvg_id=self.tvg_id,
      chno=self.chno,
    )

  def selected_candidate(self) -> CandidateRecord | None:
    if self.preferred_stream_id is not None:
      for c in self.candidates:
        if c.stream_id == self.preferred_stream_id:
          return c
    # Fallback to first non-invalid candidate
    for c in self.candidates:
      if c.validation_status != "invalid":
        return c
    return None

  def to_dict(self, *, redact_secret: str = "") -> dict[str, Any]:
    return {
      "channel_id": self.channel_id,
      "chno": self.chno,
      "channel_number": self.channel_number,
      "sd_chno": self.sd_chno,
      "name": self.name,
      "group": self.group,
      "language": self.language,
      "callsign": self.callsign,
      "tvg_id": self.tvg_id,
      "gracenote_station_id": self.gracenote_station_id,
      "pinned_stream_id": self.pinned_stream_id,
      "preferred_stream_id": self.preferred_stream_id,
      "preferred_source": self.preferred_source,
      "change_status": self.change_status,
      "change_detail": self.change_detail,
      "candidates": [
        c.to_dict(redact_secret=redact_secret) for c in self.candidates
      ],
    }

  @classmethod
  def from_dict(cls, data: dict[str, Any]) -> ChannelMappingSlot:
    chno = int(data.get("chno") or 0)
    raw_label = data.get("channel_number")
    return cls(
      chno=chno,
      channel_number=default_channel_number(
        chno, str(raw_label) if raw_label is not None else None
      ),
      channel_id=str(data.get("channel_id") or ""),
      sd_chno=int(data["sd_chno"]) if data.get("sd_chno") is not None else None,
      name=str(data.get("name", "")),
      group=str(data.get("group", "General")),
      language=str(data.get("language", "en")),
      callsign=data.get("callsign"),
      tvg_id=data.get("tvg_id"),
      gracenote_station_id=data.get("gracenote_station_id"),
      pinned_stream_id=(
        int(data["pinned_stream_id"])
        if data.get("pinned_stream_id") is not None
        else None
      ),
      preferred_stream_id=(
        int(data["preferred_stream_id"])
        if data.get("preferred_stream_id") is not None
        else None
      ),
      preferred_source=str(data.get("preferred_source", "none")),
      change_status=str(data.get("change_status", "unchanged")),
      change_detail=str(data.get("change_detail", "")),
      candidates=[
        CandidateRecord.from_dict(c) for c in data.get("candidates", [])
      ],
    )


@dataclass(slots=True)
class MappingUpdateSummary:
  """Summary of incremental changes produced by Phase (3) rough matching."""

  was_empty_initial_run: bool = False
  total_lineup_slots: int = 0
  matched_slots: int = 0
  unmatched_slots: int = 0
  slots_with_native_epg: int = 0
  new_slots: int = 0
  unchanged_slots: int = 0
  upgraded_slots: int = 0
  replaced_missing_slots: int = 0
  replaced_invalid_slots: int = 0
  candidates_updated_slots: int = 0
  removed_lineup_chnos: list[int] = field(default_factory=list)
  removed_channel_ids: list[str] = field(default_factory=list)
  unique_candidate_streams: int = 0
  raw_catalog_streams: int = 0
  side_a_fingerprint: str = ""
  side_b_fingerprint: str = ""
  iptv_org_revision: str = ""
  catalog_membership_digest: str = ""
  side_a_cache_hit: bool = False
  side_b_cache_hit: bool = False
  fast_path: str = ""
  url_invalidated_streams: int = 0

  def to_dict(self) -> dict[str, Any]:
    reduction_pct = (
      round(
        (1.0 - self.unique_candidate_streams / self.raw_catalog_streams)
        * 100.0,
        2,
      )
      if self.raw_catalog_streams > 0
      else 0.0
    )
    return {
      "was_empty_initial_run": self.was_empty_initial_run,
      "total_lineup_slots": self.total_lineup_slots,
      "matched_slots": self.matched_slots,
      "unmatched_slots": self.unmatched_slots,
      "slots_with_native_epg": self.slots_with_native_epg,
      "new_slots": self.new_slots,
      "unchanged_slots": self.unchanged_slots,
      "upgraded_slots": self.upgraded_slots,
      "replaced_missing_slots": self.replaced_missing_slots,
      "replaced_invalid_slots": self.replaced_invalid_slots,
      "candidates_updated_slots": self.candidates_updated_slots,
      "removed_lineup_chnos": self.removed_lineup_chnos,
      "removed_channel_ids": self.removed_channel_ids,
      "unique_candidate_streams": self.unique_candidate_streams,
      "raw_catalog_streams": self.raw_catalog_streams,
      "candidate_reduction_percent": reduction_pct,
      "side_a_fingerprint": self.side_a_fingerprint,
      "side_b_fingerprint": self.side_b_fingerprint,
      "iptv_org_revision": self.iptv_org_revision,
      "catalog_membership_digest": self.catalog_membership_digest,
      "side_a_cache_hit": self.side_a_cache_hit,
      "side_b_cache_hit": self.side_b_cache_hit,
      "fast_path": self.fast_path,
      "url_invalidated_streams": self.url_invalidated_streams,
    }

  @classmethod
  def from_dict(cls, data: object) -> MappingUpdateSummary:
    if not isinstance(data, Mapping):
      return cls()
    raw_chnos = data.get("removed_lineup_chnos") or []
    raw_cids = data.get("removed_channel_ids") or []
    return cls(
      was_empty_initial_run=bool(data.get("was_empty_initial_run", False)),
      total_lineup_slots=int(data.get("total_lineup_slots") or 0),
      matched_slots=int(data.get("matched_slots") or 0),
      unmatched_slots=int(data.get("unmatched_slots") or 0),
      slots_with_native_epg=int(data.get("slots_with_native_epg") or 0),
      new_slots=int(data.get("new_slots") or 0),
      unchanged_slots=int(data.get("unchanged_slots") or 0),
      upgraded_slots=int(data.get("upgraded_slots") or 0),
      replaced_missing_slots=int(data.get("replaced_missing_slots") or 0),
      replaced_invalid_slots=int(data.get("replaced_invalid_slots") or 0),
      candidates_updated_slots=int(data.get("candidates_updated_slots") or 0),
      removed_lineup_chnos=[
        int(x) for x in raw_chnos if isinstance(x, int) or str(x).isdigit()
      ],
      removed_channel_ids=[str(x) for x in raw_cids if str(x).strip()],
      unique_candidate_streams=int(data.get("unique_candidate_streams") or 0),
      raw_catalog_streams=int(data.get("raw_catalog_streams") or 0),
      side_a_fingerprint=str(data.get("side_a_fingerprint") or ""),
      side_b_fingerprint=str(data.get("side_b_fingerprint") or ""),
      iptv_org_revision=str(data.get("iptv_org_revision") or ""),
      catalog_membership_digest=str(
        data.get("catalog_membership_digest") or ""
      ),
      side_a_cache_hit=bool(data.get("side_a_cache_hit", False)),
      side_b_cache_hit=bool(data.get("side_b_cache_hit", False)),
      fast_path=str(data.get("fast_path") or ""),
      url_invalidated_streams=int(data.get("url_invalidated_streams") or 0),
    )


@dataclass(slots=True)
class MappingDocument:
  """Persistent channel mapping keyed by canonical `channel_id`."""

  lineup_id: str = ""
  provider: str = ""
  market: str = ""
  created_at: str = ""
  updated_at: str = ""
  channels: dict[str, ChannelMappingSlot] = field(default_factory=dict)
  last_summary: MappingUpdateSummary = field(
    default_factory=MappingUpdateSummary
  )
  schema_version: int = MAPPING_SCHEMA_VERSION

  @classmethod
  def empty(cls, lineup_id: str = "") -> MappingDocument:
    now = datetime.now(timezone.utc).isoformat()
    return cls(lineup_id=lineup_id, created_at=now, updated_at=now)

  def unique_candidate_stream_ids(self) -> set[int]:
    ids: set[int] = set()
    for slot in self.channels.values():
      for cand in slot.candidates:
        ids.add(cand.stream_id)
    return ids

  def to_dict(self, *, redact_secret: str = "") -> dict[str, Any]:
    ordered_cids = sorted(
      self.channels,
      key=lambda cid: (
        dial_sort_key(
          self.channels[cid].chno, self.channels[cid].channel_number
        ),
        cid,
      ),
    )
    ordered_channels = {
      cid: self.channels[cid].to_dict(redact_secret=redact_secret)
      for cid in ordered_cids
    }
    return {
      "schema_version": MAPPING_SCHEMA_VERSION,
      "lineup_id": self.lineup_id,
      "provider": self.provider,
      "market": self.market,
      "created_at": self.created_at,
      "updated_at": self.updated_at,
      "last_summary": self.last_summary.to_dict(),
      "channels": ordered_channels,
    }

  @classmethod
  def from_dict(cls, data: dict[str, Any]) -> MappingDocument:
    channels_raw = data.get("channels")
    channels: dict[str, ChannelMappingSlot] = {}
    raw_ver = int(data.get("schema_version") or MAPPING_SCHEMA_VERSION)
    if isinstance(channels_raw, Mapping):
      for raw_cid, raw_val in channels_raw.items():
        if not isinstance(raw_val, dict):
          continue
        slot = ChannelMappingSlot.from_dict(raw_val)
        cid = str(raw_cid).strip() or slot.channel_id
        slot.channel_id = cid
        if cid not in channels:
          channels[cid] = slot

    return cls(
      lineup_id=str(data.get("lineup_id") or ""),
      provider=str(data.get("provider", "")),
      market=str(data.get("market", "")),
      created_at=str(data.get("created_at", "")),
      updated_at=str(data.get("updated_at", "")),
      channels=channels,
      last_summary=MappingUpdateSummary.from_dict(data.get("last_summary")),
      schema_version=raw_ver,
    )


def load_mapping_document(path: Path, lineup_id: str = "") -> MappingDocument:
  """Load channel mapping from disk, or return empty doc on first run."""
  if not path.is_file():
    return MappingDocument.empty(lineup_id=lineup_id)
  with path.open("r", encoding="utf-8") as fh:
    data = json.load(fh)
  if not data or not isinstance(data, dict):
    return MappingDocument.empty(lineup_id=lineup_id)
  return MappingDocument.from_dict(data)


def save_mapping_document(
  doc: MappingDocument,
  path: Path,
  *,
  redact_secret: str = "",
) -> Path:
  """Persist the channel mapping document atomically to disk (`0o600`)."""
  write_private_text(
    path,
    json.dumps(
      doc.to_dict(redact_secret=redact_secret), indent=2, ensure_ascii=False
    ),
  )
  return path


def load_stream_probe_cache(path: Path) -> dict[int, ProbeResult]:
  """Load shared intrinsic stream probes from `state/stream_probes.json`."""
  if not path.is_file():
    return {}
  try:
    raw = json.loads(path.read_text(encoding="utf-8"))
  except (OSError, ValueError):
    return {}
  if not isinstance(raw, Mapping):
    return {}
  probes_raw = raw.get("probes")
  if not isinstance(probes_raw, Mapping):
    return {}
  out: dict[int, ProbeResult] = {}
  for sid_raw, pr_raw in probes_raw.items():
    if not isinstance(pr_raw, Mapping):
      continue
    try:
      sid = int(sid_raw)
      out[sid] = strip_slot_language_mismatch(ProbeResult.from_dict(pr_raw))
    except (KeyError, TypeError, ValueError):
      continue
  return out


def save_stream_probe_cache(
  probes: Mapping[int, ProbeResult],
  path: Path,
  *,
  redact_secret: str = "",
) -> Path:
  """Persist shared intrinsic stream probes atomically to disk (`0o600`)."""
  serialized_probes = {
    str(sid): strip_slot_language_mismatch(probes[sid]).to_dict(
      redact_secret=redact_secret
    )
    for sid in sorted(probes)
  }
  payload = {
    "schema_version": 1,
    "updated_at": datetime.now(timezone.utc).isoformat(),
    "probes": serialized_probes,
  }
  write_private_text(path, json.dumps(payload, indent=2, ensure_ascii=False))
  return path


def collect_slot_validation_history(
  slots: Mapping[Any, ChannelMappingSlot],
) -> dict[int, tuple[str, ProbeResult | None]]:
  """Extract intrinsic per-`stream_id` outcomes from mapping records."""
  history: dict[int, tuple[str, ProbeResult | None]] = {}
  for slot in slots.values():
    for cand in slot.candidates:
      if cand.validation_status == "unvalidated":
        continue
      if cand.probe is not None:
        intrinsic_probe = strip_slot_language_mismatch(cand.probe)
        intrinsic_status = "valid" if intrinsic_probe.ok else "invalid"
        history[cand.stream_id] = (intrinsic_status, intrinsic_probe)
      elif cand.stream_id not in history:
        history[cand.stream_id] = (cand.validation_status, None)
  return history


def extract_probes_from_mapping(
  doc: MappingDocument,
) -> dict[int, ProbeResult]:
  """Return intrinsic `ProbeResult` objects recorded in `doc.channels`."""
  return {
    pr.stream_id: pr
    for _status, pr in collect_slot_validation_history(doc.channels).values()
    if pr is not None
  }


def _build_invalid_by_channel(
  channels: Sequence[LineupChannel],
  *,
  globally_invalid_ids: set[int],
  valid_with_audio: Sequence[tuple[int, Sequence[str]]],
  check_audio_language: bool,
) -> dict[str | int, set[int]]:
  """Build per-channel set of known-dead or audio-language-mismatched IDs."""
  audio_bad_by_lang: dict[str, set[int]] = {}
  invalid_by_cid: dict[str | int, set[int]] = {}
  for ch in channels:
    allow_ao = "audio" in ch.group.lower() or "music" in ch.group.lower()
    if check_audio_language and not allow_ao and valid_with_audio:
      lang_key = ch.language.strip().lower()
      slot_bad = audio_bad_by_lang.get(lang_key)
      if slot_bad is None:
        slot_bad = set(globally_invalid_ids)
        for sid, audio_langs in valid_with_audio:
          compat, _ = check_audio_language_compatibility(
            ch.language, audio_langs, allow_audio_only=False
          )
          if not compat:
            slot_bad.add(sid)
        audio_bad_by_lang[lang_key] = slot_bad
      invalid_by_cid[ch.channel_id] = set(slot_bad)
    else:
      invalid_by_cid[ch.channel_id] = set(globally_invalid_ids)
  return invalid_by_cid


def _resolve_effective_pins(
  lineups_seq: Sequence[CableLineup],
  config: AppConfig,
  extra_pins: Mapping[str | int, int] | None,
  *,
  channels_override: Sequence[LineupChannel] | None = None,
  include_dial_keys: bool = False,
) -> dict[str | int, int]:
  """Build pin map keyed by `channel_id` (plus dial keys only if safe)."""
  pins: dict[str | int, int] = {}
  pins.update(config.state.pinned_channel_streams)
  if extra_pins:
    pins.update(extra_pins)
  by_lu_id = {lu.lineup_id.strip().lower(): lu for lu in lineups_seq}
  single_cfg_single_lu = (
    include_dial_keys and len(lineups_seq) == 1 and len(config.lineups) == 1
  )
  for lu_cfg in config.lineups.values():
    for cid, sid in lu_cfg.pinned_channel_streams.items():
      pins.setdefault(cid, sid)
    matching_lu = (
      lineups_seq[0]
      if single_cfg_single_lu
      else by_lu_id.get(lu_cfg.lineup_id.strip().lower())
    )
    if matching_lu is None or not lu_cfg.pinned_streams:
      continue
    lu_channels = (
      channels_override
      if channels_override is not None
      else matching_lu.channels
    )
    for ch in lu_channels:
      if ch.chno in lu_cfg.pinned_streams:
        pins.setdefault(ch.channel_id, lu_cfg.pinned_streams[ch.chno])
      elif ch.sd_chno is not None and ch.sd_chno in lu_cfg.pinned_streams:
        pins.setdefault(ch.channel_id, lu_cfg.pinned_streams[ch.sd_chno])
    if include_dial_keys and len(lineups_seq) == 1:
      for chno_key, sid in lu_cfg.pinned_streams.items():
        pins.setdefault(chno_key, sid)
  return pins


def merge_lineups_unique_channels(
  lineups: Sequence[CableLineup],
) -> list[LineupChannel]:
  """Collapse channels across one or more lineups onto unique `channel_id`s."""
  buckets: dict[str, list[LineupChannel]] = {}
  for lu in lineups:
    for ch in lu.channels:
      buckets.setdefault(ch.channel_id, []).append(ch)

  def _rep_rank(c: LineupChannel) -> tuple[int, int, int, int, int, str]:
    non_audio = (
      0 if ("audio" in c.group.lower() or "music" in c.group.lower()) else 1
    )
    has_logo = 1 if c.logo else 0
    is_hd = 1 if (c.sd_chno is not None or (1000 <= c.chno < 1_000_000)) else 0
    has_cs = 1 if c.callsign else 0
    return (non_audio, has_logo, is_hd, has_cs, -c.chno, c.name)

  merged: list[LineupChannel] = []
  for cid, group in buckets.items():
    ordered_group = sorted(group, key=_rep_rank, reverse=True)
    rep = ordered_group[0]
    raw_regions = dedupe_casefold(r for c in ordered_group for r in c.regions)
    if "west" in raw_regions and not all(
      "west" in c.regions for c in ordered_group
    ):
      regions = [r for r in raw_regions if r != "west"]
    else:
      regions = raw_regions
    aliases = dedupe_casefold(
      a for c in ordered_group for a in (c.aliases or [c.name])
    )
    exclude = dedupe_casefold(x for c in ordered_group for x in c.exclude)
    lang_counts = Counter(
      c.language.strip().lower() for c in ordered_group if c.language.strip()
    )
    if lang_counts:
      best_cnt = max(lang_counts.values())
      top_langs = {lg for lg, cnt in lang_counts.items() if cnt == best_cnt}
      language = (
        rep.language
        if rep.language.strip().lower() in top_langs
        else next(
          c.language
          for c in ordered_group
          if c.language.strip().lower() in top_langs
        )
      )
    else:
      language = rep.language
    logo = rep.logo or next((c.logo for c in ordered_group if c.logo), None)
    callsign = rep.callsign or next(
      (c.callsign for c in ordered_group if c.callsign), None
    )
    tvg_id = rep.tvg_id or next(
      (c.tvg_id for c in ordered_group if c.tvg_id), None
    )
    gn_sid = rep.gracenote_station_id or next(
      (c.gracenote_station_id for c in ordered_group if c.gracenote_station_id),
      None,
    )
    merged.append(
      LineupChannel(
        chno=rep.chno,
        name=rep.name,
        group=rep.group,
        language=language,
        sd_chno=rep.sd_chno,
        channel_number=rep.channel_number,
        channel_id=cid,
        callsign=callsign,
        tvg_id=tvg_id,
        gracenote_station_id=gn_sid,
        logo=logo,
        regions=regions or list(rep.regions),
        aliases=aliases or list(rep.aliases),
        exclude=exclude,
      )
    )

  merged.sort(
    key=lambda c: (dial_sort_key(c.chno, c.channel_number), c.channel_id)
  )
  return merged


def _effective_pin_for_channel(
  ch: LineupChannel,
  effective_pins: Mapping[str | int, int],
  *,
  single_lineup_mode: bool,
  catalog_ids: set[int] | None = None,
) -> int | None:
  pinned_id = effective_pins.get(ch.channel_id)
  if pinned_id is None and single_lineup_mode:
    pinned_id = effective_pins.get(ch.chno)
  if pinned_id is None and single_lineup_mode and ch.sd_chno is not None:
    pinned_id = effective_pins.get(ch.sd_chno)
  if (
    pinned_id is not None
    and catalog_ids is not None
    and pinned_id not in catalog_ids
  ):
    return None
  return pinned_id


def _detect_changed_url_streams(
  prev_channels: Mapping[str, ChannelMappingSlot],
  prior_validation: Mapping[int, tuple[str, ProbeResult | None]],
  streams_by_id: Mapping[int, XtreamStream],
  config: AppConfig,
  *,
  pipe_acct: UserAccount | None,
  pipe_secret: str,
) -> set[int]:
  prev_fp_by_sid: dict[int, str] = {}
  for slot in prev_channels.values():
    for cand in slot.candidates:
      if cand.url_fingerprint and cand.stream_id not in prev_fp_by_sid:
        prev_fp_by_sid[cand.stream_id] = cand.url_fingerprint

  invalidated: set[int] = set()
  for sid, stream in streams_by_id.items():
    new_fp = _candidate_url_fingerprint(stream, config, account=pipe_acct)
    if not new_fp:
      continue
    old_fp = prev_fp_by_sid.get(sid)
    if old_fp:
      if new_fp != old_fp:
        invalidated.add(sid)
      continue
    prior = prior_validation.get(sid)
    if prior is not None and prior[1] is not None and prior[1].url.strip():
      raw_url = prior[1].url
      clean_url = (
        raw_url.replace("***", pipe_secret)
        if ("***" in raw_url and pipe_secret)
        else raw_url
      )
      if compute_url_fingerprint(clean_url) != new_fp:
        invalidated.add(sid)
  return invalidated


def apply_url_only_update(
  doc: MappingDocument,
  lineups_seq: Sequence[CableLineup],
  catalog: XtreamCatalog,
  config: AppConfig,
  shared_probes: dict[int, ProbeResult] | None = None,
) -> int:
  """Refresh candidate URLs & metadata in place when membership is unchanged."""
  unique_channels = merge_lineups_unique_channels(lineups_seq)
  chan_by_id = {ch.channel_id: ch for ch in unique_channels}
  streams_by_id = {s.stream_id: s for s in catalog.streams}
  pipe_acct = config.pipeline_account
  invalidated_sids: set[int] = set()

  for cid, slot in doc.channels.items():
    ch = chan_by_id.get(cid)
    if ch is not None:
      slot.chno = ch.chno
      slot.channel_number = ch.channel_number
      slot.sd_chno = ch.sd_chno
      slot.name = ch.name
      slot.group = ch.group
      slot.language = ch.language
      slot.callsign = ch.callsign
      slot.tvg_id = ch.tvg_id
      slot.gracenote_station_id = ch.gracenote_station_id

    slot_invalidated: list[int] = []
    for cand in slot.candidates:
      stream = streams_by_id.get(cand.stream_id)
      if stream is None:
        continue
      cand.direct_source = (
        stream.direct_source
        if config.xtream.server_url
        else _resolve_stream_url(stream, config, account=pipe_acct)
      )
      cand.stream_icon = stream.stream_icon
      cand.epg_channel_id = stream.epg_channel_id
      cand.has_native_epg = bool(stream.epg_channel_id.strip())
      new_fp = _candidate_url_fingerprint(stream, config, account=pipe_acct)
      old_fp = cand.url_fingerprint
      if old_fp and new_fp != old_fp:
        cand.validation_status = "unvalidated"
        cand.probe = None
        invalidated_sids.add(cand.stream_id)
        slot_invalidated.append(cand.stream_id)
        if shared_probes is not None:
          shared_probes.pop(cand.stream_id, None)
      cand.url_fingerprint = new_fp

    if slot_invalidated:
      if slot.preferred_stream_id in slot_invalidated:
        if slot.preferred_source == "validated":
          slot.preferred_source = "rough_match"
        slot.change_status = "candidates_updated"
        slot.change_detail = (
          f"Stream #{slot.preferred_stream_id} URL changed; probe invalidated"
        )
      else:
        slot.change_status = "candidates_updated"
        slot.change_detail = (
          f"Candidate URL changed; invalidated {len(slot_invalidated)} probe(s)"
        )
    else:
      slot.change_status = "unchanged"

  matched = 0
  native_epg = 0
  unchanged = 0
  cands_updated = 0
  for slot in doc.channels.values():
    sel = slot.selected_candidate()
    if sel is not None:
      matched += 1
      if sel.has_native_epg:
        native_epg += 1
    if slot.change_status == "unchanged":
      unchanged += 1
    elif slot.change_status == "candidates_updated":
      cands_updated += 1

  doc.last_summary.matched_slots = matched
  doc.last_summary.unmatched_slots = len(doc.channels) - matched
  doc.last_summary.slots_with_native_epg = native_epg
  doc.last_summary.unchanged_slots = unchanged
  doc.last_summary.candidates_updated_slots = cands_updated
  doc.last_summary.url_invalidated_streams = len(invalidated_sids)
  return len(invalidated_sids)


def reconcile_two_sided_mapping(
  existing: MappingDocument | None,
  lineup: CableLineup | Sequence[CableLineup],
  catalog: XtreamCatalog,
  config: AppConfig,
  *,
  side_a: SideACacheDocument,
  side_b: SideBCacheDocument,
  matcher: ThreeBandMatcher,
  side_a_recomputed: bool = True,
  side_b_recomputed: bool = True,
  shared_validation: Mapping[int, tuple[str, ProbeResult | None]] | None = None,
  shared_probes: dict[int, ProbeResult] | None = None,
  extra_pins: Mapping[str | int, int] | None = None,
  reprobe_all: bool = False,
  on_progress: PipelineProgressCallback | None = None,
) -> MappingDocument:
  """Phase (3): Join Side A & Side B caches or apply URL-only fast path."""
  lineups_seq = [lineup] if isinstance(lineup, CableLineup) else list(lineup)
  default_id_norm = config.lineup.lineup_id.strip().lower()
  primary_lu = (
    next(
      (
        lu
        for lu in lineups_seq
        if lu.lineup_id.strip().lower() == default_id_norm
      ),
      None,
    )
    or (lineups_seq[0] if lineups_seq else None)
    or CableLineup(provider="", market="", postal_prefix="", channels=[])
  )
  unique_channels = merge_lineups_unique_channels(lineups_seq)

  now = datetime.now(timezone.utc).isoformat()
  membership_digest = compute_catalog_membership_digest(catalog)
  catalog_ids = {s.stream_id for s in catalog.streams}
  single_lu_mode = len(lineups_seq) == 1
  effective_pins = _resolve_effective_pins(
    lineups_seq,
    config,
    extra_pins,
    include_dial_keys=single_lu_mode,
  )

  can_fast_path = (
    existing is not None
    and len(existing.channels) > 0
    and not reprobe_all
    and not side_a_recomputed
    and not side_b_recomputed
    and existing.last_summary.side_a_fingerprint == side_a.fingerprint
    and existing.last_summary.side_b_fingerprint == side_b.fingerprint
    and existing.last_summary.iptv_org_revision == side_a.iptv_org_revision
    and existing.last_summary.catalog_membership_digest == membership_digest
    and set(existing.channels) == {ch.channel_id for ch in unique_channels}
    and all(
      _effective_pin_for_channel(
        ch,
        effective_pins,
        single_lineup_mode=single_lu_mode,
        catalog_ids=catalog_ids,
      )
      == existing.channels[ch.channel_id].pinned_stream_id
      for ch in unique_channels
    )
  )
  if can_fast_path and existing is not None:
    invalidated_count = apply_url_only_update(
      existing,
      lineups_seq,
      catalog,
      config,
      shared_probes=shared_probes,
    )
    fast_mode = "url_only" if invalidated_count > 0 else "unchanged"
    existing.lineup_id = primary_lu.lineup_id
    existing.provider = primary_lu.provider
    existing.market = primary_lu.market
    existing.updated_at = now
    existing.last_summary.was_empty_initial_run = False
    existing.last_summary.total_lineup_slots = len(unique_channels)
    existing.last_summary.new_slots = 0
    existing.last_summary.upgraded_slots = 0
    existing.last_summary.replaced_missing_slots = 0
    existing.last_summary.replaced_invalid_slots = 0
    existing.last_summary.removed_channel_ids = []
    existing.last_summary.removed_lineup_chnos = []
    existing.last_summary.raw_catalog_streams = len(catalog.streams)
    existing.last_summary.unique_candidate_streams = len(
      existing.unique_candidate_stream_ids()
    )
    existing.last_summary.side_a_fingerprint = side_a.fingerprint
    existing.last_summary.side_b_fingerprint = side_b.fingerprint
    existing.last_summary.iptv_org_revision = side_a.iptv_org_revision
    existing.last_summary.catalog_membership_digest = membership_digest
    existing.last_summary.side_a_cache_hit = True
    existing.last_summary.side_b_cache_hit = True
    existing.last_summary.fast_path = fast_mode
    existing.last_summary.url_invalidated_streams = invalidated_count
    if on_progress is not None:
      total_n = len(unique_channels)
      on_progress(
        PipelineProgressEvent(
          stage="match",
          message="Joining SD & IPTV matches",
          completed=total_n,
          total=total_n,
          detail=f"{fast_mode} ({invalidated_count} URL probes invalidated)",
          finished=True,
        )
      )
    return existing

  is_initial = existing is None or len(existing.channels) == 0
  base_created = (
    existing.created_at if existing and existing.created_at else now
  )
  prev_channels = existing.channels if existing else {}

  prior_validation: dict[int, tuple[str, ProbeResult | None]] = (
    dict(shared_validation) if shared_validation else {}
  )
  for sid, val in collect_slot_validation_history(prev_channels).items():
    prior_validation.setdefault(sid, val)
  if reprobe_all:
    prior_validation = {
      sid: val for sid, val in prior_validation.items() if val[0] == "valid"
    }

  pipe_acct = config.pipeline_account
  pipe_secret = pipe_acct.upstream_password if pipe_acct is not None else ""
  streams_by_id = {s.stream_id: s for s in catalog.streams}
  invalidated_url_sids = _detect_changed_url_streams(
    prev_channels,
    prior_validation,
    streams_by_id,
    config,
    pipe_acct=pipe_acct,
    pipe_secret=pipe_secret,
  )
  for sid in invalidated_url_sids:
    prior_validation.pop(sid, None)
    if shared_probes is not None:
      shared_probes.pop(sid, None)

  max_cands = max(5, config.validation.max_candidates_per_channel)
  join_mode = (
    "join_only" if (not side_a_recomputed and not side_b_recomputed) else "full"
  )
  new_channels: dict[str, ChannelMappingSlot] = {}
  summary = MappingUpdateSummary(
    was_empty_initial_run=is_initial,
    total_lineup_slots=len(unique_channels),
    raw_catalog_streams=len(catalog.streams),
    side_a_fingerprint=side_a.fingerprint,
    side_b_fingerprint=side_b.fingerprint,
    iptv_org_revision=side_a.iptv_org_revision,
    catalog_membership_digest=membership_digest,
    side_a_cache_hit=not side_a_recomputed,
    side_b_cache_hit=not side_b_recomputed,
    fast_path=join_mode,
    url_invalidated_streams=len(invalidated_url_sids),
  )

  current_cids = {ch.channel_id for ch in unique_channels}
  removed_cids = sorted(set(prev_channels) - current_cids)
  summary.removed_channel_ids = removed_cids
  summary.removed_lineup_chnos = sorted(
    prev_channels[cid].chno
    for cid in removed_cids
    if prev_channels[cid].chno > 0
  )

  globally_invalid_ids = {
    sid for sid, (st, _pr) in prior_validation.items() if st == "invalid"
  }
  valid_with_audio = [
    (sid, pr.audio_languages)
    for sid, (st, pr) in prior_validation.items()
    if st == "valid" and pr is not None and pr.audio_languages
  ]
  invalid_by_cid = _build_invalid_by_channel(
    unique_channels,
    globally_invalid_ids=globally_invalid_ids,
    valid_with_audio=valid_with_audio,
    check_audio_language=config.validation.check_audio_language,
  )

  multipass_by_cid = join_two_sided_candidates(
    unique_channels,
    catalog.streams,
    side_a=side_a,
    side_b=side_b,
    matcher=matcher,
    effective_pins=effective_pins,
    invalid_by_cid=invalid_by_cid,
    globally_invalid_ids=globally_invalid_ids,
    prior_validation=prior_validation,
    max_candidates=max_cands,
    single_lineup_mode=single_lu_mode,
    on_progress=on_progress,
  )

  for ch in unique_channels:
    pinned_id = _effective_pin_for_channel(
      ch,
      effective_pins,
      single_lineup_mode=single_lu_mode,
    )
    allow_audio_only = (
      "audio" in ch.group.lower() or "music" in ch.group.lower()
    )

    matched = multipass_by_cid.get(ch.channel_id, [])
    cand_records: list[CandidateRecord] = []
    for mc in matched:
      val_status, prev_probe = prior_validation.get(
        mc.stream.stream_id, ("unvalidated", None)
      )
      resolved_url = (
        mc.stream.direct_source
        if config.xtream.server_url
        else _resolve_stream_url(mc.stream, config, account=pipe_acct)
      )
      url_fp = _candidate_url_fingerprint(mc.stream, config, account=pipe_acct)
      slot_probe: ProbeResult | None = None
      if prev_probe is not None:
        clean_url = (
          prev_probe.url.replace("***", pipe_secret)
          if (prev_probe.url and "***" in prev_probe.url and pipe_secret)
          else prev_probe.url
        )
        slot_probe = replace(
          prev_probe,
          url=clean_url,
          audio_languages=list(prev_probe.audio_languages),
        )

      adj_score = mc.score
      adj_reasons = list(mc.reasons)

      if (
        slot_probe is not None
        and slot_probe.ok
        and config.validation.check_audio_language
        and mc.stream.stream_id != pinned_id
      ):
        compat, verified = check_audio_language_compatibility(
          ch.language,
          slot_probe.audio_languages,
          allow_audio_only=allow_audio_only,
        )
        if not compat:
          val_status = "valid"
          slot_probe = clone_probe_with_language_mismatch(
            slot_probe, ch.language
          )
          adj_score = round(adj_score - AUDIO_LANG_MISMATCH_PENALTY, 2)
          adj_reasons.append(
            f"audio_lang_mismatch:{','.join(slot_probe.audio_languages)}!={ch.language}"
          )
        elif verified:
          norm_expected = (
            normalize_audio_language_code(ch.language) or ch.language
          )
          if "legacy_alias" not in adj_reasons:
            adj_score = round(adj_score + VERIFIED_AUDIO_LANG_BONUS, 2)
          adj_reasons.append(f"audio_lang_verified:{norm_expected}")

      cand_records.append(
        CandidateRecord(
          stream_id=mc.stream.stream_id,
          name=mc.stream.name,
          category_name=mc.stream.category_name,
          stream_icon=mc.stream.stream_icon,
          epg_channel_id=mc.stream.epg_channel_id,
          direct_source=resolved_url,
          has_native_epg=mc.has_native_epg,
          quality_tier=mc.quality_tier,
          score=adj_score,
          reasons=adj_reasons,
          validation_status=val_status,
          probe=slot_probe,
          url_fingerprint=url_fp,
        )
      )

    cand_records.sort(key=_candidate_sort_key)

    prior_slot = prev_channels.get(ch.channel_id)
    slot = _reconcile_single_slot(
      ch=ch,
      candidates=cand_records,
      old_slot=prior_slot,
      pinned_id=pinned_id if (pinned_id in catalog_ids) else None,
      catalog_ids=catalog_ids,
    )
    new_channels[ch.channel_id] = slot

    sel = slot.selected_candidate()
    if sel is not None:
      summary.matched_slots += 1
      if sel.has_native_epg:
        summary.slots_with_native_epg += 1
    else:
      summary.unmatched_slots += 1

    if slot.change_status == "new":
      summary.new_slots += 1
    elif slot.change_status == "unchanged":
      summary.unchanged_slots += 1
    elif slot.change_status in {"upgraded", "upgraded_pending_validation"}:
      summary.upgraded_slots += 1
    elif slot.change_status == "replaced_missing":
      summary.replaced_missing_slots += 1
    elif slot.change_status == "replaced_invalid":
      summary.replaced_invalid_slots += 1
    elif slot.change_status == "candidates_updated":
      summary.candidates_updated_slots += 1

  doc = MappingDocument(
    lineup_id=primary_lu.lineup_id,
    provider=primary_lu.provider,
    market=primary_lu.market,
    created_at=base_created,
    updated_at=now,
    channels=new_channels,
    last_summary=summary,
  )
  summary.unique_candidate_streams = len(doc.unique_candidate_stream_ids())
  if on_progress is not None:
    total_n = len(unique_channels)
    on_progress(
      PipelineProgressEvent(
        stage="match",
        message="Joining SD & IPTV matches",
        completed=total_n,
        total=total_n,
        detail=(
          f"{summary.matched_slots}/{summary.total_lineup_slots} matched, "
          f"{summary.unique_candidate_streams:,} unique candidates"
        ),
        finished=True,
      )
    )
  return doc


def _reconcile_single_slot(
  *,
  ch: LineupChannel,
  candidates: list[CandidateRecord],
  old_slot: ChannelMappingSlot | None,
  pinned_id: int | None,
  catalog_ids: set[int],
) -> ChannelMappingSlot:
  def _slot(
    *,
    preferred_stream_id: int | None,
    preferred_source: str,
    change_status: str,
    change_detail: str,
    slot_pinned_id: int | None = None,
  ) -> ChannelMappingSlot:
    return ChannelMappingSlot(
      chno=ch.chno,
      channel_number=ch.channel_number,
      channel_id=ch.channel_id,
      sd_chno=ch.sd_chno,
      name=ch.name,
      group=ch.group,
      language=ch.language,
      callsign=ch.callsign,
      tvg_id=ch.tvg_id,
      gracenote_station_id=ch.gracenote_station_id,
      pinned_stream_id=slot_pinned_id,
      preferred_stream_id=preferred_stream_id,
      preferred_source=preferred_source,
      change_status=change_status,
      change_detail=change_detail,
      candidates=candidates,
    )

  viable = [c for c in candidates if c.validation_status != "invalid"]
  top = viable[0] if viable else None

  if not candidates or top is None:
    return _slot(
      preferred_stream_id=None,
      preferred_source="none",
      change_status="unmatched",
      change_detail="No viable candidate stream matched",
      slot_pinned_id=pinned_id,
    )

  if pinned_id is not None:
    return _slot(
      preferred_stream_id=pinned_id,
      preferred_source="pinned",
      change_status="new" if old_slot is None else "unchanged",
      change_detail=f"Pinned to stream #{pinned_id}",
      slot_pinned_id=pinned_id,
    )

  top_source = (
    "validated" if top.validation_status == "valid" else "rough_match"
  )
  if old_slot is None or old_slot.preferred_stream_id is None:
    return _slot(
      preferred_stream_id=top.stream_id,
      preferred_source=top_source,
      change_status="new",
      change_detail=(
        f"Initial match -> {top.name} (#{top.stream_id}, score={top.score:.1f})"
      ),
    )

  prev_id = old_slot.preferred_stream_id
  if prev_id not in catalog_ids:
    return _slot(
      preferred_stream_id=top.stream_id,
      preferred_source=top_source,
      change_status="replaced_missing",
      change_detail=(
        f"Previous stream #{prev_id} disappeared from catalog; promoted #{top.stream_id}"
      ),
    )

  prev_in_cands = next((c for c in candidates if c.stream_id == prev_id), None)
  if prev_in_cands is None:
    return _slot(
      preferred_stream_id=top.stream_id,
      preferred_source=top_source,
      change_status="replaced_missing",
      change_detail=(
        f"Previous stream #{prev_id} no longer matches channel; promoted #{top.stream_id}"
      ),
    )

  if prev_in_cands.validation_status == "invalid":
    return _slot(
      preferred_stream_id=top.stream_id,
      preferred_source=top_source,
      change_status="replaced_invalid",
      change_detail=(
        f"Previous stream #{prev_id} marked invalid; promoted #{top.stream_id}"
      ),
    )

  old_cand_ids = [c.stream_id for c in old_slot.candidates]
  new_cand_ids = [c.stream_id for c in candidates]
  invalidated_incumbent = (
    old_slot.preferred_source == "validated"
    and prev_in_cands.validation_status != "valid"
  )
  kept_status = (
    "candidates_updated"
    if (invalidated_incumbent or old_cand_ids != new_cand_ids)
    else "unchanged"
  )
  kept_source = (
    "validated" if prev_in_cands.validation_status == "valid" else "rough_match"
  )

  if top.stream_id == prev_id:
    return _slot(
      preferred_stream_id=prev_id,
      preferred_source=kept_source,
      change_status=kept_status,
      change_detail=f"Retained #{prev_id} ({prev_in_cands.name})",
    )

  score_gain = top.score - prev_in_cands.score
  if (
    prev_in_cands.validation_status == "valid"
    and top.validation_status != "valid"
  ):
    return _slot(
      preferred_stream_id=prev_id,
      preferred_source="validated",
      change_status="upgraded_pending_validation",
      change_detail=(
        f"Queued higher-ranked #{top.stream_id} (+{score_gain:.1f} pts) for validation; "
        f"keeping verified #{prev_id} until validated"
      ),
    )

  return _slot(
    preferred_stream_id=top.stream_id,
    preferred_source=top_source,
    change_status="upgraded",
    change_detail=(
      f"Upgraded #{prev_id} ({prev_in_cands.score:.1f}) -> "
      f"#{top.stream_id} {top.name} ({top.score:.1f})"
    ),
  )


def _sync_slot_validation(
  slot: ChannelMappingSlot,
  mapped: MappedChannel,
  probe_cache: dict[int, ProbeResult],
  *,
  check_audio_language: bool = True,
) -> None:
  allow_audio_only = (
    "audio" in slot.group.lower() or "music" in slot.group.lower()
  )
  for cand in slot.candidates:
    if cand.stream_id in probe_cache:
      pr = probe_cache[cand.stream_id]
      if not pr.ok:
        cand.probe = pr
        cand.validation_status = "invalid"
      else:
        cand.validation_status = "valid"
        cand.probe = pr
        if check_audio_language and cand.stream_id != slot.pinned_stream_id:
          compat, _ = check_audio_language_compatibility(
            slot.language,
            pr.audio_languages,
            allow_audio_only=allow_audio_only,
          )
          if not compat:
            cand.probe = clone_probe_with_language_mismatch(pr, slot.language)

  slot.candidates.sort(key=_candidate_sort_key)

  if mapped.selected is not None:
    slot.preferred_stream_id = mapped.selected.stream.stream_id
    slot.preferred_source = (
      "pinned"
      if slot.pinned_stream_id == slot.preferred_stream_id
      else "validated"
    )
    slot.change_status = "unchanged"
    if mapped.probe is not None and mapped.probe.audio_language_mismatch:
      slot.change_detail = (
        f"Validated fallback stream #{slot.preferred_stream_id} "
        f"({mapped.selected.stream.name}; audio language mismatch)"
      )
    else:
      slot.change_detail = f"Validated working stream #{slot.preferred_stream_id} ({mapped.selected.stream.name})"
  else:
    slot.preferred_stream_id = None
    slot.preferred_source = "none"
    slot.change_status = "unmatched"
    slot.change_detail = "All candidate streams failed live validation"


async def validate_mapping_candidates(
  doc: MappingDocument,
  lineup: CableLineup | Sequence[CableLineup],
  config: AppConfig,
  account: XtreamAccountInfo | None = None,
  *,
  only_changed: bool = False,
  on_channel_done: ProgressCallback | None = None,
  on_progress: PipelineProgressCallback | None = None,
  validator: StreamValidator | None = None,
  checkpoint_path: Path | None = None,
  redact_secret: str = "",
  checkpoint_interval: int = 20,
) -> int:
  """Phase (4): Validate ONLY candidate streams in the mapping document.

  Never probes the full raw catalog on disk.
  """
  active_validator = validator or StreamValidator(config, account)
  lineups_seq = [lineup] if isinstance(lineup, CableLineup) else list(lineup)
  sync_pins_fn = getattr(active_validator, "sync_lineup_pins", None)
  if callable(sync_pins_fn):
    sync_pins_fn(
      lineups_seq,
      {
        cid: slot.pinned_stream_id
        for cid, slot in doc.channels.items()
        if slot.pinned_stream_id is not None
      },
    )
  chan_by_id = {
    ch.channel_id: ch for ch in merge_lineups_unique_channels(lineups_seq)
  }

  mappings_to_probe: list[MappedChannel] = []
  slot_by_cid: dict[str, ChannelMappingSlot] = {}

  ordered_cids = sorted(
    doc.channels,
    key=lambda cid: (
      dial_sort_key(doc.channels[cid].chno, doc.channels[cid].channel_number),
      cid,
    ),
  )
  for cid in ordered_cids:
    slot = doc.channels[cid]
    if not slot.candidates:
      continue
    pref_cand = (
      next(
        (c for c in slot.candidates if c.stream_id == slot.preferred_stream_id),
        None,
      )
      if slot.preferred_stream_id is not None
      else None
    )
    if (
      only_changed
      and slot.preferred_source in {"validated", "pinned"}
      and slot.change_status in {"unchanged", "candidates_updated"}
      and pref_cand is not None
      and pref_cand.validation_status != "unvalidated"
    ):
      continue

    ch = chan_by_id.get(cid) or LineupChannel(
      chno=slot.chno,
      channel_number=slot.channel_number,
      channel_id=cid,
      sd_chno=slot.sd_chno,
      name=slot.name,
      group=slot.group,
      language=slot.language,
      callsign=slot.callsign,
      tvg_id=slot.tvg_id,
      gracenote_station_id=slot.gracenote_station_id,
    )
    mappings_to_probe.append(
      MappedChannel(
        channel=ch,
        candidates=[c.to_match_candidate() for c in slot.candidates],
      )
    )
    slot_by_cid[cid] = slot

  if not mappings_to_probe:
    if on_progress is not None:
      on_progress(
        PipelineProgressEvent(
          stage="validate",
          message="Validating streams",
          completed=0,
          total=0,
          detail="no channels to probe",
          finished=True,
        )
      )
    return 0

  probe_cache = active_validator._probe_cache
  total_to_probe = len(mappings_to_probe)
  ok_count = 0
  fail_count = 0

  if on_progress is not None:
    on_progress(
      PipelineProgressEvent(
        stage="validate",
        message="Validating streams",
        completed=0,
        total=total_to_probe,
        detail=f"concurrency={active_validator.concurrency}",
      )
    )

  def _wrapped_start(
    mapped: MappedChannel, done_count: int, total_count: int
  ) -> None:
    if on_progress is not None:
      on_progress(
        PipelineProgressEvent(
          stage="validate",
          message="Validating streams",
          completed=done_count,
          total=total_count,
          detail=(
            f"probing [{mapped.channel.channel_number}] "
            f"{mapped.channel.name[:24]} "
            f"(ok={ok_count} fail={fail_count} probes={len(probe_cache)})"
          ),
        )
      )

  def _wrapped_done(
    mapped: MappedChannel, done_count: int, total_count: int
  ) -> None:
    nonlocal ok_count, fail_count
    sl = slot_by_cid.get(mapped.channel.channel_id)
    if sl is not None:
      _sync_slot_validation(
        sl,
        mapped,
        probe_cache,
        check_audio_language=active_validator.val_cfg.check_audio_language,
      )
    if (
      checkpoint_path is not None
      and checkpoint_interval > 0
      and done_count % checkpoint_interval == 0
    ):
      doc.updated_at = datetime.now(timezone.utc).isoformat()
      save_mapping_document(doc, checkpoint_path, redact_secret=redact_secret)
    if mapped.selected is not None:
      ok_count += 1
    else:
      fail_count += 1
    if on_progress is not None:
      if (
        mapped.selected is not None
        and mapped.probe is not None
        and mapped.probe.audio_language_mismatch
      ):
        status = "OK(lang)"
      elif mapped.selected is not None:
        status = "OK"
      else:
        status = "FAIL"
      on_progress(
        PipelineProgressEvent(
          stage="validate",
          message="Validating streams",
          completed=done_count,
          total=total_count,
          detail=(
            f"[{mapped.channel.channel_number}] {mapped.channel.name[:24]} "
            f"{status} (ok={ok_count} fail={fail_count} "
            f"probes={len(probe_cache)})"
          ),
          finished=(done_count >= total_count),
        )
      )
    if on_channel_done is not None:
      on_channel_done(mapped, done_count, total_count)

  await active_validator.validate_mappings(
    mappings_to_probe,
    on_channel_done=_wrapped_done,
    on_channel_start=_wrapped_start if on_progress is not None else None,
  )

  # Final sync pass across all probed channels
  for mapped in mappings_to_probe:
    sl = slot_by_cid.get(mapped.channel.channel_id)
    if sl is not None:
      _sync_slot_validation(
        sl,
        mapped,
        probe_cache,
        check_audio_language=active_validator.val_cfg.check_audio_language,
      )

  doc.updated_at = datetime.now(timezone.utc).isoformat()
  if checkpoint_path is not None:
    save_mapping_document(doc, checkpoint_path, redact_secret=redact_secret)
  return len(probe_cache)


def mapping_document_to_mapped_channels(
  doc: MappingDocument,
  lineup: CableLineup,
) -> list[MappedChannel]:
  """Phase (5) bridge: project global `MappingDocument` onto lineup slots."""
  out: list[MappedChannel] = []
  for ch in lineup.channels:
    slot = doc.channels.get(ch.channel_id)
    if slot is None:
      out.append(MappedChannel(channel=ch))
      continue

    sel_rec = slot.selected_candidate()
    selected_mc = sel_rec.to_match_candidate() if sel_rec is not None else None
    selected_probe = sel_rec.probe if sel_rec is not None else None
    probes_attempted = sum(1 for c in slot.candidates if c.probe is not None)

    out.append(
      MappedChannel(
        channel=ch,
        selected=selected_mc,
        probe=selected_probe,
        candidates=[c.to_match_candidate() for c in slot.candidates],
        probes_attempted=probes_attempted,
      )
    )
  return out

"""Post-Side-A lineup dial projection, SD/HD pairing, and 2-sided join."""

from __future__ import annotations

import collections
import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from bellhop.common.dial import (
  SUBCHANNEL_MINOR_STRIDE,
  DialNumber,
  default_channel_number,
  dial_sort_key,
  encode_subchannel_chno,
  parse_sd_map_channel,
  resolve_channel_id,
)
from bellhop.common.text_utils import ISO3_TO_ISO1, compact_alnum
from bellhop.logos import (
  collect_station_logo_candidates,
  pick_fallback_logo_url,
)
from bellhop.pipeline.lineup_loader import CableLineup, RawSdLineup
from bellhop.pipeline.matching._rules import iter_progress
from bellhop.pipeline.matching.engine import ThreeBandMatcher, feed_res_stem
from bellhop.pipeline.matching.lineup_importer import (
  resolve_sd_primary_language,
)
from bellhop.pipeline.matching.side_caches import (
  SideACacheDocument,
  SideACacheEntry,
  SideBCacheDocument,
  SideBCacheEntry,
)
from bellhop.pipeline.models import (
  LineupChannel,
  MatchCandidate,
  PipelineProgressCallback,
  ProbeResult,
)
from bellhop.pipeline.semantic_grouping import assign_semantic_groups
from bellhop.xtream.client import XtreamStream

PROJECTION_ALGO_VERSION = 2
JOIN_ALGO_VERSION = 4

_HD_TITLE_TOKEN_RE = re.compile(
  r"\b(?:HD|FHD|4K|UHD|DT|SD|Channel|Network|Television|TV|Feed|Satellite)\b",
  re.IGNORECASE,
)
_CALLSIGN_SIMULCAST_SUFFIX_RE = re.compile(
  r"(?:FHD|UHD|-HD|-DT|-SD|HDA|HD|DT|SD|NF)(?=[PW]?$)", re.IGNORECASE
)
_HD_MARK_RE = re.compile(r"\b(?:HD|FHD|4K|UHD)\b", re.IGNORECASE)
_HD_CALLSIGN_RE = re.compile(r"(?:HD|HDA|HDP|HDW|FHD|-HD|-DT)$", re.IGNORECASE)
_RAW_NAME_QUAL_RE = re.compile(
  r"(?i)\b(4K|UHD|2160P|3840P|FHD|1080P|HD|720P|SD|480P)\b"
)
_RAW_4K_MARK_RE = re.compile(r"\b(?:4K|UHD|2160P|3840P)\b", re.IGNORECASE)


def _is_raw_station_hd(st: Mapping[str, Any]) -> bool:
  if st.get("isHD") is True:
    return True
  name = str(st.get("name") or "")
  callsign = str(st.get("callsign") or "")
  return bool(
    _HD_MARK_RE.search(name) or (callsign and _HD_CALLSIGN_RE.search(callsign))
  )


def _is_raw_station_4k(st: Mapping[str, Any]) -> bool:
  name = str(st.get("name") or "")
  callsign = str(st.get("callsign") or "")
  return bool(
    _RAW_4K_MARK_RE.search(name)
    or (callsign and _RAW_4K_MARK_RE.search(callsign))
  )


def _raw_clean_simulcast_title(name: str) -> str:
  cleaned = re.sub(r"\((?:SD|HD|FHD|4K|UHD|DT)\)", "", name, flags=re.I)
  stripped = _HD_TITLE_TOKEN_RE.sub("", cleaned)
  toks = re.findall(r"[a-z0-9]+", stripped.lower())
  if not toks:
    toks = re.findall(r"[a-z0-9]+", cleaned.lower())
  return " ".join(toks)


def _raw_callsign_stem(callsign: str | None) -> str:
  if not callsign:
    return ""
  stem = _CALLSIGN_SIMULCAST_SUFFIX_RE.sub("", callsign.strip())
  stem = _CALLSIGN_SIMULCAST_SUFFIX_RE.sub("", stem)
  stem_alnum = compact_alnum(stem)
  return stem_alnum if len(stem_alnum) >= 2 else ""


def _raw_stations_same_simulcast(
  a: Mapping[str, Any], b: Mapping[str, Any]
) -> bool:
  ta = _raw_clean_simulcast_title(str(a.get("name") or ""))
  tb = _raw_clean_simulcast_title(str(b.get("name") or ""))
  if ta and tb and len(ta) >= 3 and ta == tb:
    return True
  ca = _raw_callsign_stem(str(a.get("callsign") or "") or None)
  cb = _raw_callsign_stem(str(b.get("callsign") or "") or None)
  return bool(ca and cb and ca == cb)


def _raw_station_hd_rank(
  sid: str, st: Mapping[str, Any]
) -> tuple[int, int, int]:
  has_logo = bool(st.get("stationLogo") or st.get("logo"))
  sid_num = int(sid) if sid.isdigit() else 0
  return (1 if _is_raw_station_hd(st) else 0, 1 if has_logo else 0, sid_num)


def _side_a_pair_key(
  entry: SideACacheEntry | None,
  *,
  is_4k: bool = False,
) -> tuple[str, str, bool] | None:
  if entry is None or entry.status != "matched" or not entry.channel_id:
    return None
  stem = feed_res_stem(entry.feed_id) if entry.feed_id else ""
  return (entry.channel_id, stem, is_4k)


def _derive_sd_language_iso1(station: Mapping[str, Any]) -> str:
  prim_iso3, _, _, _ = resolve_sd_primary_language(station)
  return ISO3_TO_ISO1.get(prim_iso3, "en")


def compute_projection_digest(
  raw_lineup: RawSdLineup,
  side_a: SideACacheDocument,
) -> str:
  """Return deterministic hash over raw SD lineup + its Side A assignments."""
  station_ids = sorted(
    {
      str(st["stationID"]).strip()
      for st in (raw_lineup.raw_payload.get("stations") or ())
      if isinstance(st, Mapping) and st.get("stationID")
    }
    | {
      str(m["stationID"]).strip()
      for m in (raw_lineup.raw_payload.get("map") or ())
      if isinstance(m, Mapping) and m.get("stationID")
    }
  )
  sa_pairs = [
    [
      sid,
      side_a.entries[sid].status if sid in side_a.entries else "",
      side_a.entries[sid].channel_id if sid in side_a.entries else None,
      side_a.entries[sid].feed_id if sid in side_a.entries else None,
    ]
    for sid in station_ids
  ]
  payload = json.dumps(
    {
      "algo": PROJECTION_ALGO_VERSION,
      "raw_digest": raw_lineup.raw_digest,
      "side_a": sa_pairs,
    },
    separators=(",", ":"),
    ensure_ascii=False,
  )
  return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


@dataclass(slots=True)
class _ProjectedSlot:
  chno: int
  display_num: str
  sid: str
  station: Mapping[str, Any]
  side_a_entry: SideACacheEntry | None
  is_hd: bool
  is_4k: bool


def partition_lineup_filters(
  lineup: CableLineup,
  *,
  excluded_channels: set[int] | None = None,
  exclude_audio: bool = False,
) -> tuple[CableLineup, list[tuple[LineupChannel, str]]]:
  """Split lineup into `(kept_lineup, [(excluded_channel, reason), ...])`."""
  excluded = excluded_channels or set()
  kept: list[LineupChannel] = []
  excluded_items: list[tuple[LineupChannel, str]] = []
  for c in lineup.channels:
    if excluded and (
      c.chno in excluded or (c.sd_chno is not None and c.sd_chno in excluded)
    ):
      excluded_items.append((c, "Excluded by lineup configuration"))
      continue
    if exclude_audio and (
      "music & audio" in c.group.lower()
      or c.macro_genre.lower() == "music & audio"
    ):
      excluded_items.append((c, "Audio channel excluded by configuration"))
      continue
    kept.append(c)
  filtered_lineup = CableLineup(
    lineup_id=lineup.lineup_id,
    provider=lineup.provider,
    market=lineup.market,
    postal_prefix=lineup.postal_prefix,
    retrieved_at=lineup.retrieved_at,
    metadata=dict(lineup.metadata),
    channels=kept,
  )
  return filtered_lineup, excluded_items


def apply_lineup_filters(
  lineup: CableLineup,
  *,
  excluded_channels: set[int] | None = None,
  exclude_audio: bool = False,
) -> CableLineup:
  """Apply per-lineup `excluded_channels` & `exclude_audio` filters."""
  filtered, _ = partition_lineup_filters(
    lineup,
    excluded_channels=excluded_channels,
    exclude_audio=exclude_audio,
  )
  return filtered


def project_raw_sd_lineup(
  raw_lineup: RawSdLineup,
  *,
  side_a: SideACacheDocument,
  matcher: ThreeBandMatcher,
  on_progress: PipelineProgressCallback | None = None,
) -> CableLineup:
  """Project raw SD `map[]`/`stations[]` into semantically grouped channels.

  Executes post-Side-A same-dial simulcast collapse (keeping cross-dial SD/HD
  slots intact for Full Lineup and real-time endpoint routing), highest-quality
  logo selection, and pure semantic `(Language x Genre)` grouping.
  """
  payload = raw_lineup.raw_payload
  stations_by_id: dict[str, Mapping[str, Any]] = {}
  for st_raw in payload.get("stations") or ():
    if isinstance(st_raw, Mapping) and st_raw.get("stationID"):
      sid = str(st_raw["stationID"]).strip()
      if sid:
        stations_by_id[sid] = st_raw

  country_prefix = (
    raw_lineup.lineup_id.split("-", 1)[0].upper()
    if "-" in raw_lineup.lineup_id
    else "CAN"
  )

  channel_map = payload.get("map") or ()
  dial_buckets: dict[
    tuple[int, int], list[tuple[DialNumber, str, Mapping[str, Any]]]
  ] = {}
  seen_dial_station: set[tuple[int, int, str]] = set()
  for idx, entry in enumerate(channel_map, start=1):
    if not isinstance(entry, Mapping):
      continue
    sid = str(entry.get("stationID") or "").strip()
    if not sid:
      continue
    st = stations_by_id.get(sid) or {
      "stationID": sid,
      "name": f"Station {sid}",
    }
    dial = parse_sd_map_channel(entry, fallback_seq=idx)
    dial_key = (dial.major, dial.minor, sid)
    if dial_key in seen_dial_station:
      continue
    seen_dial_station.add(dial_key)
    dial_buckets.setdefault((dial.major, dial.minor), []).append(
      (dial, sid, st)
    )

  # 1. Collapse same-dial SD/HD simulcasts before assigning sequential minors.
  deduped_entries: list[tuple[DialNumber, str, Mapping[str, Any]]] = []
  for _pair, group_entries in dial_buckets.items():
    clusters: list[tuple[DialNumber, str, Mapping[str, Any]]] = []
    for dial, sid, st in group_entries:
      st_4k = _is_raw_station_4k(st)
      key_cur = _side_a_pair_key(side_a.entries.get(sid), is_4k=st_4k)
      matched_idx: int | None = None
      for c_idx, (_c_dial, c_sid, c_st) in enumerate(clusters):
        if sid == c_sid:
          matched_idx = c_idx
          break
        c_4k = _is_raw_station_4k(c_st)
        if st_4k != c_4k:
          continue
        key_c = _side_a_pair_key(side_a.entries.get(c_sid), is_4k=c_4k)
        if key_cur is not None and key_c is not None:
          if key_cur == key_c:
            matched_idx = c_idx
            break
        elif _raw_stations_same_simulcast(st, c_st):
          matched_idx = c_idx
          break
      if matched_idx is None:
        clusters.append((dial, sid, st))
      else:
        prev_dial, prev_sid, prev_st = clusters[matched_idx]
        if _raw_station_hd_rank(sid, st) > _raw_station_hd_rank(
          prev_sid, prev_st
        ):
          clusters[matched_idx] = (prev_dial, sid, st)
    deduped_entries.extend(clusters)

  slots: list[_ProjectedSlot] = []
  claimed_pairs: set[tuple[int, int]] = set()
  for dial, sid, st in deduped_entries:
    maj = dial.major
    minor = dial.minor
    chno = dial.chno
    display_num = dial.display
    if (maj, minor) in claimed_pairs:
      sep = "-" if "-" in display_num else "."
      next_minor = max(1, minor + 1)
      while (
        next_minor < SUBCHANNEL_MINOR_STRIDE
        and (maj, next_minor) in claimed_pairs
      ):
        next_minor += 1
      if next_minor >= SUBCHANNEL_MINOR_STRIDE:
        continue
      minor = next_minor
      chno = encode_subchannel_chno(maj, minor)
      display_num = f"{maj}{sep}{minor}"
    claimed_pairs.add((maj, minor))
    sa_ent = side_a.entries.get(sid)
    slots.append(
      _ProjectedSlot(
        chno=chno,
        display_num=display_num,
        sid=sid,
        station=st,
        side_a_entry=sa_ent,
        is_hd=_is_raw_station_hd(st),
        is_4k=_is_raw_station_4k(st),
      )
    )

  slots.sort(key=lambda s: dial_sort_key(s.chno, s.display_num))

  # 2. Construct LineupChannel entries preserving all cross-dial SD/HD slots.
  channels: list[LineupChannel] = []
  for slot in slots:
    st = slot.station
    sid = slot.sid
    raw_name = str(
      st.get("name") or st.get("callsign") or f"Station {sid}"
    ).strip()
    callsign = str(st.get("callsign") or "").strip() or None
    sa = slot.side_a_entry
    tvg_id = (
      sa.channel_id if (sa is not None and sa.status == "matched") else None
    )
    matched_fid = (
      sa.feed_id if (sa is not None and sa.status == "matched") else None
    )
    iptv_logos = (
      matcher.logos_for_channel(tvg_id, matched_fid) if tvg_id else ()
    )
    logo = pick_fallback_logo_url(
      collect_station_logo_candidates(st, iptv_logos, matched_fid)
    )
    lang_iso1 = _derive_sd_language_iso1(st)
    ch_id = resolve_channel_id(gracenote_station_id=sid or None, chno=slot.chno)

    channels.append(
      LineupChannel(
        chno=slot.chno,
        channel_number=default_channel_number(slot.chno, slot.display_num),
        sd_chno=None,
        name=raw_name,
        group="General",
        language=lang_iso1,
        channel_id=ch_id,
        callsign=callsign,
        tvg_id=tvg_id,
        gracenote_station_id=sid or None,
        logo=logo,
        iptv_feed_id=matched_fid,
        is_hd=slot.is_hd,
        is_4k=slot.is_4k,
      )
    )

  assign_semantic_groups(
    channels,
    side_a_matches=side_a.entries,
    matcher=matcher,
    country=country_prefix,
    on_progress=on_progress,
    label=raw_lineup.provider or raw_lineup.lineup_id,
  )
  channels.sort(key=lambda c: dial_sort_key(c.chno, c.channel_number))

  meta_out = dict(raw_lineup.metadata)
  meta_out["iptv_org_revision"] = side_a.iptv_org_revision
  return CableLineup(
    lineup_id=raw_lineup.lineup_id,
    provider=raw_lineup.provider,
    market=raw_lineup.market,
    postal_prefix=raw_lineup.postal_prefix,
    retrieved_at=raw_lineup.retrieved_at,
    metadata=meta_out,
    channels=channels,
  )


def _extract_tech_tokens(
  tech_tags: Sequence[str], stream_name: str
) -> set[str]:
  tokens: set[str] = set()
  for raw_tag in tech_tags:
    norm = unicodedata.normalize("NFKC", raw_tag).upper()
    tokens.update(re.findall(r"[A-Z0-9]+", norm))
  norm_name = unicodedata.normalize("NFKC", stream_name)
  for m in _RAW_NAME_QUAL_RE.finditer(norm_name):
    tokens.add(m.group(1).upper())
  return tokens


def extract_quality_tier(tech_tags: Sequence[str], stream_name: str) -> str:
  """Classify stream quality tier (`4k`, `fhd`, `hd`, `sd`, or `unknown`)."""
  tokens = _extract_tech_tokens(tech_tags, stream_name)
  if tokens & {"4K", "UHD", "2160P", "3840P"}:
    return "4k"
  if tokens & {"FHD", "1080P"}:
    return "fhd"
  if tokens & {"HD", "720P"}:
    return "hd"
  if tokens & {"SD", "480P"}:
    return "sd"
  return "unknown"


UNPROBED_QUALITY_BONUS: dict[str, float] = {
  "4k": 15.0,
  "fhd": 14.0,
  "hd": 10.0,
  "unknown": 5.0,
  "sd": 0.0,
}
PROBED_QUALITY_BONUS: dict[str, float] = {
  "4k": 20.0,
  "fhd": 16.0,
  "hd": 11.0,
  "sd": 0.0,
}
PROBED_SD_LOW_BONUS = -4.0
PROBED_HFR_FPS_THRESHOLD = 48.0
PROBED_HFR_BONUS = 2.5
TITLE_60FPS_BONUS = 2.0
RAW_UNPROBED_BONUS = 3.0
RAW_PROBED_BONUS = 1.5
BACKUP_STREAM_PENALTY = 6.0
VALIDATED_HEALTHY_BONUS = 3.0

_BACKUP_NAME_RE = re.compile(
  r"\((?:BK\d*|BKUP|BKP|BACKUP|ALT\d*)\)"
  r"|\[(?:BK\d*|BKUP|BKP|BACKUP|ALT\d*)\]"
  r"|\b(?:BACKUP|BKUP)\b",
  re.IGNORECASE,
)
_BACKUP_TAG_TOKEN_RE = re.compile(
  r"^(?:BK\d*|BKUP|BKP|BACKUP|ALT\d*)$", re.IGNORECASE
)


def is_backup_stream(tech_tags: Sequence[str], stream_name: str) -> bool:
  """Return True when metadata marks a backup/alt feed (`(BK)`, `BACKUP`)."""
  for raw_tag in tech_tags:
    norm = unicodedata.normalize("NFKC", raw_tag).upper()
    for tok in re.findall(r"[A-Z0-9]+", norm):
      if _BACKUP_TAG_TOKEN_RE.match(tok):
        return True
  return bool(
    _BACKUP_NAME_RE.search(unicodedata.normalize("NFKC", stream_name))
  )


def is_4k_candidate_compatible(
  title_tier: str, probe: ProbeResult | None
) -> bool:
  """Return True when candidate meets strict 4K eligibility."""
  if probe is not None and probe.probed_quality_tier is not None:
    return probe.probed_quality_tier == "4k"
  return title_tier == "4k"


def score_probe_and_tech_modifiers(
  *,
  title_tier: str,
  probed_tier: str | None,
  probe: ProbeResult | None,
  has_raw: bool,
  has_title_60fps: bool,
  is_validated: bool,
  is_backup: bool = False,
) -> tuple[float, list[str]]:
  """Compute `(score_delta, reasons)` for quality tier, tech tags, & probe."""
  score_delta = 0.0
  reasons: list[str] = []

  if probed_tier is not None:
    if (
      probe is not None
      and probed_tier == "sd"
      and 0 < (probe.height or 0) < 480
    ):
      score_delta += PROBED_SD_LOW_BONUS
      reasons.append("quality:probed_sd_low")
    else:
      score_delta += PROBED_QUALITY_BONUS[probed_tier]
      reasons.append(f"quality:probed_{probed_tier}")
  else:
    score_delta += UNPROBED_QUALITY_BONUS.get(
      title_tier, UNPROBED_QUALITY_BONUS["unknown"]
    )
    reasons.append(f"quality:{title_tier}")

  if has_raw:
    if probed_tier == "sd":
      pass
    elif probed_tier is not None:
      score_delta += RAW_PROBED_BONUS
      reasons.append("tech:raw_probed")
    else:
      score_delta += RAW_UNPROBED_BONUS
      reasons.append("tech:raw")

  if probe is not None and probe.ok and probe.fps is not None and probe.fps > 0:
    if probe.fps >= PROBED_HFR_FPS_THRESHOLD:
      score_delta += PROBED_HFR_BONUS
      reasons.append("probed:hfr")
  elif has_title_60fps:
    score_delta += TITLE_60FPS_BONUS
    reasons.append("tech:60fps")

  if is_backup:
    score_delta -= BACKUP_STREAM_PENALTY
    reasons.append("tech:backup")

  if is_validated:
    score_delta += VALIDATED_HEALTHY_BONUS
    reasons.append("validated_healthy")

  return score_delta, reasons


def score_quality_and_tech(
  tech_tags: Sequence[str],
  stream_name: str,
  probe: ProbeResult | None,
  val_status: str,
) -> tuple[str, float, list[str]]:
  """Compute `(effective_tier, score_delta, reasons)` from probe or tags."""
  title_tier = extract_quality_tier(tech_tags, stream_name)
  probed_tier = probe.probed_quality_tier if probe is not None else None
  eff_tier = probed_tier if probed_tier is not None else title_tier

  norm_tags = [unicodedata.normalize("NFKC", t).upper() for t in tech_tags]
  norm_name_u = unicodedata.normalize("NFKC", stream_name).upper()
  has_raw = any("RAW" in t for t in norm_tags) or "RAW" in norm_name_u
  has_title_60fps = (
    any("60FPS" in t for t in norm_tags) or "60FPS" in norm_name_u
  )

  score_delta, reasons = score_probe_and_tech_modifiers(
    title_tier=title_tier,
    probed_tier=probed_tier,
    probe=probe,
    has_raw=has_raw,
    has_title_60fps=has_title_60fps,
    is_validated=val_status == "valid",
    is_backup=is_backup_stream(tech_tags, stream_name),
  )
  return eff_tier, score_delta, reasons


def _side_b_match_precision(sb: SideBCacheEntry) -> tuple[float, int, str]:
  """Return `(score_bonus, sort_rank, reason)` for Side B match precision."""
  step = sb.step or ""
  if sb.band == "Override" and sb.is_fallback:
    return (0.0, 5, "match:override_fallback")
  if sb.band == "Override":
    return (2.0, 1, "match:override")
  if sb.band == "Band1" and "primary" in step and "replaced" not in step:
    return (2.0, 1, "match:primary")
  if sb.band == "Band2" and "replaced" not in step:
    return (1.0, 2, "match:band2")
  if sb.band == "Band1":
    return (0.0, 3, "match:alt")
  return (0.0, 4, "match:band3")


def join_two_sided_candidates(
  unique_channels: Sequence[LineupChannel],
  catalog_streams: Sequence[XtreamStream],
  *,
  side_a: SideACacheDocument,
  side_b: SideBCacheDocument,
  matcher: ThreeBandMatcher,
  invalid_by_cid: Mapping[str | int, set[int]],
  globally_invalid_ids: set[int],
  prior_validation: Mapping[int, tuple[str, ProbeResult | None]],
  on_progress: PipelineProgressCallback | None = None,
) -> dict[str, list[MatchCandidate]]:
  """Join Side A (`iptv-org`) and Side B (`iptv-org`) matches per channel."""
  streams_by_cid: dict[str, list[tuple[XtreamStream, SideBCacheEntry]]] = (
    collections.defaultdict(list)
  )
  for s in catalog_streams:
    sb = side_b.entries.get((s.category_name, s.name))
    if sb is not None and sb.status == "matched" and sb.channel_id:
      streams_by_cid[sb.channel_id].append((s, sb))

  results: dict[str, list[MatchCandidate]] = {}

  for _idx, ch in iter_progress(
    unique_channels,
    stage="match",
    message="Joining SD & IPTV matches",
    unit="channels",
    cap=50,
    on_progress=on_progress,
  ):
    cid_invalid = invalid_by_cid.get(ch.channel_id, set())
    sa = side_a.entries.get(ch.gracenote_station_id or ch.channel_id)
    ranked: list[
      tuple[tuple[bool, bool, bool, float, int, int], MatchCandidate]
    ] = []
    seen_sids: set[int] = set()

    if sa is not None and sa.status == "matched" and sa.channel_id:
      sd_cid = sa.channel_id
      sd_fid = sa.feed_id
      for stream, sb in streams_by_cid.get(sd_cid, ()):
        if stream.stream_id in seen_sids:
          continue
        if not matcher.feeds_compatible(sd_cid, sd_fid, sb.feed_id):
          continue
        val_status, prior_probe = prior_validation.get(
          stream.stream_id, ("", None)
        )
        title_tier = extract_quality_tier(sb.tech_tags, stream.name)
        if ch.is_4k and not is_4k_candidate_compatible(title_tier, prior_probe):
          continue
        seen_sids.add(stream.stream_id)

        score = 100.0
        reasons = [f"two_sided:{sd_cid}"]
        if sd_fid is not None and sb.feed_id == sd_fid:
          score += 12.0
          reasons.append(f"feed_exact:{sd_fid}")
        elif (
          sd_fid is not None
          and sb.feed_id is not None
          and feed_res_stem(sb.feed_id) == feed_res_stem(sd_fid)
        ):
          score += 8.0
          reasons.append(f"feed_stem:{sb.feed_id}")
        else:
          score += 4.0
          reasons.append("feed_compat")

        q_tier, qt_score, qt_reasons = score_quality_and_tech(
          sb.tech_tags, stream.name, prior_probe, val_status
        )
        score += qt_score
        reasons.extend(qt_reasons)

        precision_bonus, precision_rank, precision_reason = (
          _side_b_match_precision(sb)
        )
        score += precision_bonus
        reasons.append(precision_reason)

        mc = MatchCandidate(
          stream=stream,
          score=round(score, 2),
          reasons=reasons,
          quality_tier=q_tier,
          is_fallback=sb.is_fallback,
        )
        ranked.append(
          (
            (
              stream.stream_id in globally_invalid_ids,
              stream.stream_id in cid_invalid,
              sb.is_fallback,
              -mc.score,
              precision_rank,
              stream.stream_id,
            ),
            mc,
          )
        )

    ranked.sort(key=lambda item: item[0])
    results[ch.channel_id] = [mc for _, mc in ranked]

  return results

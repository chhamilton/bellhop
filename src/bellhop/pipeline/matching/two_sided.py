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
  SUBCHANNEL_CHNO_BASE,
  SUBCHANNEL_MINOR_STRIDE,
  DialNumber,
  default_channel_number,
  dial_sort_key,
  encode_subchannel_chno,
  parse_sd_map_channel,
  resolve_channel_id,
)
from bellhop.common.text_utils import compact_alnum
from bellhop.pipeline.dial_grouping import (
  ISO3_TO_ISO1_LANG,
  assign_dial_contiguous_groups,
)
from bellhop.pipeline.lineup_loader import CableLineup, RawSdLineup
from bellhop.pipeline.matching.engine import ThreeBandMatcher, feed_res_stem
from bellhop.pipeline.matching.lineup_importer import (
  BCP47_TO_ISO639_3,
  select_station_logo,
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
  PipelineProgressEvent,
  ProbeResult,
)
from bellhop.xtream.client import XtreamStream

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


def _is_raw_station_hd(st: Mapping[str, Any]) -> bool:
  if st.get("isHD") is True:
    return True
  name = str(st.get("name") or "")
  callsign = str(st.get("callsign") or "")
  return bool(
    _HD_MARK_RE.search(name) or (callsign and _HD_CALLSIGN_RE.search(callsign))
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
) -> tuple[str, str] | None:
  if entry is None or entry.status != "matched" or not entry.channel_id:
    return None
  stem = feed_res_stem(entry.feed_id) if entry.feed_id else ""
  return (entry.channel_id, stem)


def _derive_sd_language_iso1(
  station: Mapping[str, Any],
  *,
  country_prefix: str,
) -> str:
  raw_langs = list(station.get("broadcastLanguage") or ())
  desc_langs = list(station.get("descriptionLanguage") or ())
  primary = ""
  for tag_list in (raw_langs, desc_langs):
    for raw in tag_list:
      tag = str(raw or "").strip()
      if not tag:
        continue
      part = re.split(r"[-_]", tag)[0].lower()
      iso3 = BCP47_TO_ISO639_3.get(part) or (part if len(part) == 3 else None)
      iso1 = ISO3_TO_ISO1_LANG.get(iso3 or "", part if len(part) == 2 else "")
      if iso1:
        if not primary:
          primary = iso1
        # Only promote desc language to non-en when broadcast is ["en"]
        # (matches SdLineupImporter._parse_languages).
        if iso1 != "en" and tag_list is desc_langs and primary == "en":
          return iso1
        break
    if primary and primary != "en":
      return primary
  if primary:
    return primary
  _ = country_prefix
  return "en"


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
    {"raw_digest": raw_lineup.raw_digest, "side_a": sa_pairs},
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
  pair_key: tuple[str, str] | None
  is_hd: bool


def apply_lineup_filters(
  lineup: CableLineup,
  *,
  excluded_channels: set[int] | None = None,
  exclude_audio: bool = False,
) -> CableLineup:
  """Apply per-lineup `excluded_channels` & `exclude_audio` filters."""
  excluded = excluded_channels or set()
  channels = list(lineup.channels)
  if excluded:
    channels = [
      c
      for c in channels
      if c.chno not in excluded
      and (c.sd_chno is None or c.sd_chno not in excluded)
    ]
  if exclude_audio:
    channels = [c for c in channels if "music & audio" not in c.group.lower()]
  return CableLineup(
    lineup_id=lineup.lineup_id,
    provider=lineup.provider,
    market=lineup.market,
    postal_prefix=lineup.postal_prefix,
    retrieved_at=lineup.retrieved_at,
    metadata=dict(lineup.metadata),
    channels=channels,
  )


def project_raw_sd_lineup(
  raw_lineup: RawSdLineup,
  *,
  side_a: SideACacheDocument,
  matcher: ThreeBandMatcher,
  on_progress: PipelineProgressCallback | None = None,
) -> CableLineup:
  """Project raw SD `map[]`/`stations[]` into grouped `CableLineup` channels.

  Executes post-Side-A same-dial simulcast collapse, cross-dial SD/HD pairing
  driven by Side A `iptv-org` station/feed identity, highest-quality logo
  selection, and MDL dial segmentation.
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
  home_reg = "ca" if country_prefix in {"CAN", "CA"} else "us"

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
      key_cur = _side_a_pair_key(side_a.entries.get(sid))
      matched_idx: int | None = None
      for c_idx, (_c_dial, c_sid, c_st) in enumerate(clusters):
        if sid == c_sid:
          matched_idx = c_idx
          break
        key_c = _side_a_pair_key(side_a.entries.get(c_sid))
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
        pair_key=_side_a_pair_key(sa_ent),
        is_hd=_is_raw_station_hd(st),
      )
    )

  slots.sort(key=lambda s: dial_sort_key(s.chno, s.display_num))

  # 2. Cross-dial SD/HD pairing driven purely by stationID or Side A match.
  by_chno: dict[int, _ProjectedSlot] = {s.chno: s for s in slots}
  consumed_sd_chnos: set[int] = set()
  sd_for_hd: dict[int, int] = {}

  def _can_pair(sd_s: _ProjectedSlot, hd_s: _ProjectedSlot) -> bool:
    if sd_s.sid == hd_s.sid:
      return True
    if sd_s.pair_key is None or hd_s.pair_key is None:
      return False
    if sd_s.pair_key != hd_s.pair_key:
      return False
    return hd_s.is_hd or not sd_s.is_hd

  whole_slots = [s for s in slots if s.chno < SUBCHANNEL_CHNO_BASE]
  for hd_s in whole_slots:
    cand_sd: int | None = None
    if hd_s.chno >= 1000:
      cand_sd = hd_s.chno - 1000
    elif hd_s.chno >= 600:
      cand_sd = hd_s.chno - 600
    if cand_sd is None or cand_sd <= 0 or cand_sd in consumed_sd_chnos:
      continue
    sd_s = by_chno.get(cand_sd)
    if sd_s is not None and _can_pair(sd_s, hd_s):
      consumed_sd_chnos.add(cand_sd)
      sd_for_hd[hd_s.chno] = cand_sd

  # Pass 2: same-tier (< 2000) unpaired SD -> HD by exact Side A key / SID.
  unpaired_sd_by_sid: dict[str, _ProjectedSlot] = {}
  unpaired_sd_by_pair: dict[tuple[str, str], _ProjectedSlot] = {}
  for s in whole_slots:
    if s.chno >= 2000 or s.chno in consumed_sd_chnos or s.is_hd:
      continue
    unpaired_sd_by_sid.setdefault(s.sid, s)
    if s.pair_key is not None:
      unpaired_sd_by_pair.setdefault(s.pair_key, s)

  for hd_s in whole_slots:
    if (
      hd_s.chno >= 2000
      or hd_s.chno in sd_for_hd
      or hd_s.chno in consumed_sd_chnos
      or not hd_s.is_hd
    ):
      continue
    sd_match = unpaired_sd_by_sid.get(hd_s.sid)
    if sd_match is None and hd_s.pair_key is not None:
      sd_match = unpaired_sd_by_pair.get(hd_s.pair_key)
    if (
      sd_match is not None
      and sd_match.chno < hd_s.chno
      and sd_match.chno not in consumed_sd_chnos
    ):
      consumed_sd_chnos.add(sd_match.chno)
      sd_for_hd[hd_s.chno] = sd_match.chno
      unpaired_sd_by_sid.pop(sd_match.sid, None)
      if sd_match.pair_key is not None:
        unpaired_sd_by_pair.pop(sd_match.pair_key, None)

  # 3. Construct canonical LineupChannel entries preserving raw SD fields.
  channels: list[LineupChannel] = []
  for slot in slots:
    if slot.chno in consumed_sd_chnos:
      continue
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
    logo = select_station_logo(st, iptv_logos, matched_fid)
    lang_iso1 = _derive_sd_language_iso1(st, country_prefix=country_prefix)
    ch_id = resolve_channel_id(gracenote_station_id=sid or None, chno=slot.chno)

    channels.append(
      LineupChannel(
        chno=slot.chno,
        channel_number=default_channel_number(slot.chno, slot.display_num),
        sd_chno=sd_for_hd.get(slot.chno),
        name=raw_name,
        group="General",
        language=lang_iso1,
        channel_id=ch_id,
        callsign=callsign,
        tvg_id=tvg_id,
        gracenote_station_id=sid or None,
        logo=logo,
        regions=[home_reg],
        aliases=[raw_name],
        exclude=[],
      )
    )

  assign_dial_contiguous_groups(
    channels,
    side_a_matches=side_a.entries,
    matcher=matcher,
    market=raw_lineup.market,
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


def extract_quality_tier(tech_tags: Sequence[str], stream_name: str) -> str:
  """Classify stream quality tier (`4k`, `fhd`, `hd`, `sd`, or `unknown`)."""
  tokens: set[str] = set()
  for raw_tag in tech_tags:
    norm = unicodedata.normalize("NFKC", raw_tag).upper()
    for part in re.findall(r"[A-Z0-9]+", norm):
      tokens.add(part)
  norm_name = unicodedata.normalize("NFKC", stream_name)
  for m in _RAW_NAME_QUAL_RE.finditer(norm_name):
    tokens.add(m.group(1).upper())

  if tokens & {"4K", "UHD", "2160P", "3840P"}:
    return "4k"
  if tokens & {"FHD", "1080P"}:
    return "fhd"
  if tokens & {"HD", "720P"}:
    return "hd"
  if tokens & {"SD", "480P"}:
    return "sd"
  return "unknown"


_QUALITY_BONUS: dict[str, float] = {
  "4k": 16.0,
  "fhd": 14.0,
  "hd": 10.0,
  "unknown": 5.0,
  "sd": 0.0,
}


def join_two_sided_candidates(
  unique_channels: Sequence[LineupChannel],
  catalog_streams: Sequence[XtreamStream],
  *,
  side_a: SideACacheDocument,
  side_b: SideBCacheDocument,
  matcher: ThreeBandMatcher,
  effective_pins: Mapping[str | int, int],
  invalid_by_cid: Mapping[str | int, set[int]],
  globally_invalid_ids: set[int],
  prior_validation: Mapping[int, tuple[str, ProbeResult | None]],
  max_candidates: int = 5,
  single_lineup_mode: bool = False,
  on_progress: PipelineProgressCallback | None = None,
) -> dict[str, list[MatchCandidate]]:
  """Join Side A (`iptv-org`) and Side B (`iptv-org`) matches per channel."""
  streams_by_id: dict[int, XtreamStream] = {
    s.stream_id: s for s in catalog_streams
  }
  streams_by_cid: dict[str, list[tuple[XtreamStream, SideBCacheEntry]]] = (
    collections.defaultdict(list)
  )
  for s in catalog_streams:
    sb = side_b.entries.get((s.category_name, s.name))
    if sb is not None and sb.status == "matched" and sb.channel_id:
      streams_by_cid[sb.channel_id].append((s, sb))

  max_cands = max(1, max_candidates)
  total = len(unique_channels)
  if on_progress is not None and total > 0:
    on_progress(
      PipelineProgressEvent(
        stage="match",
        message="Joining SD & IPTV matches",
        completed=0,
        total=total,
        detail=f"{total:,} channels",
      )
    )

  results: dict[str, list[MatchCandidate]] = {}
  step = max(1, min(50, total // 20)) if total else 1

  for idx, ch in enumerate(unique_channels, start=1):
    pinned_id = effective_pins.get(ch.channel_id)
    if pinned_id is None and single_lineup_mode:
      pinned_id = effective_pins.get(ch.chno)
    if pinned_id is None and single_lineup_mode and ch.sd_chno is not None:
      pinned_id = effective_pins.get(ch.sd_chno)

    cid_invalid = invalid_by_cid.get(ch.channel_id, set())
    sa = side_a.entries.get(ch.gracenote_station_id or ch.channel_id)
    ranked: list[
      tuple[tuple[bool, bool, bool, float, bool, int], MatchCandidate]
    ] = []
    seen_sids: set[int] = set()

    if pinned_id is not None and pinned_id in streams_by_id:
      pin_s = streams_by_id[pinned_id]
      sb_pin = side_b.entries.get((pin_s.category_name, pin_s.name))
      q_tier = extract_quality_tier(
        sb_pin.tech_tags if sb_pin else (), pin_s.name
      )
      has_epg = bool(pin_s.epg_channel_id.strip())
      mc_pin = MatchCandidate(
        stream=pin_s,
        score=1000.0,
        reasons=["pinned"],
        quality_tier=q_tier,
        has_native_epg=has_epg,
        is_rebrand=False,
        is_high_confidence=True,
      )
      seen_sids.add(pinned_id)
      ranked.append(
        (
          (False, False, False, -1000.0, not has_epg, pinned_id),
          mc_pin,
        )
      )

    if sa is not None and sa.status == "matched" and sa.channel_id:
      sd_cid = sa.channel_id
      sd_fid = sa.feed_id
      for stream, sb in streams_by_cid.get(sd_cid, ()):
        if stream.stream_id in seen_sids:
          continue
        if not matcher.feeds_compatible(sd_cid, sd_fid, sb.feed_id):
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

        q_tier = extract_quality_tier(sb.tech_tags, stream.name)
        score += _QUALITY_BONUS.get(q_tier, 5.0)
        reasons.append(f"quality:{q_tier}")

        norm_tags = [
          unicodedata.normalize("NFKC", t).upper() for t in sb.tech_tags
        ]
        norm_name_u = unicodedata.normalize("NFKC", stream.name).upper()
        if any("RAW" in t for t in norm_tags) or "RAW" in norm_name_u:
          score += 3.0
          reasons.append("tech:raw")
        if any("60FPS" in t for t in norm_tags) or "60FPS" in norm_name_u:
          score += 2.0
          reasons.append("tech:60fps")

        has_epg = bool(stream.epg_channel_id.strip())
        if has_epg:
          score += 4.0
          reasons.append("native_epg")

        val_status = prior_validation.get(stream.stream_id, ("", None))[0]
        if val_status == "valid":
          score += 3.0
          reasons.append("validated_healthy")

        mc = MatchCandidate(
          stream=stream,
          score=round(score, 2),
          reasons=reasons,
          quality_tier=q_tier,
          has_native_epg=has_epg,
          is_rebrand=False,
          is_high_confidence=True,
        )
        ranked.append(
          (
            (
              True,
              stream.stream_id in globally_invalid_ids,
              stream.stream_id in cid_invalid,
              -mc.score,
              not has_epg,
              stream.stream_id,
            ),
            mc,
          )
        )

    ranked.sort(key=lambda item: item[0])
    results[ch.channel_id] = [mc for _, mc in ranked[:max_cands]]

    if on_progress is not None and (idx % step == 0 or idx == total):
      on_progress(
        PipelineProgressEvent(
          stage="match",
          message="Joining SD & IPTV matches",
          completed=idx,
          total=total,
          detail=f"{idx}/{total} channels",
          finished=(idx >= total),
        )
      )

  return results

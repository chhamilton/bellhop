"""Core EPG schedule models, interval reconciliation, and store protocols."""

from __future__ import annotations

import contextlib
import gzip
import hashlib
import heapq
import json
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol, runtime_checkable

from bellhop.common.api_contracts import ProgramItemDict
from bellhop.common.dial import resolve_channel_id
from bellhop.epg.constants import MAX_XMLTV_DECOMPRESSED_BYTES

_BUMPER_OVERLAP_SEC = 300
DEFAULT_LINEUP_KEY = "default"

_SPORT_GENRES: frozenset[str] = frozenset(
  {
    "action sports",
    "archery",
    "arm wrestling",
    "auto racing",
    "badminton",
    "baseball",
    "basketball",
    "beach volleyball",
    "billiards",
    "bowling",
    "boxing",
    "classic sport event",
    "cricket",
    "curling",
    "cycling",
    "darts",
    "diving",
    "equestrian",
    "field hockey",
    "figure skating",
    "football",
    "footvolley",
    "freestyle skiing",
    "golf",
    "gymnastics",
    "handball",
    "hockey",
    "horse racing",
    "lacrosse",
    "martial arts",
    "mixed martial arts",
    "motorcycle racing",
    "motorsports",
    "mountain biking",
    "multi-sport event",
    "olympics",
    "pelota vasca",
    "pickleball",
    "playoff sports",
    "polo",
    "pro wrestling",
    "racquet",
    "rodeo",
    "rugby",
    "sailing",
    "shooting",
    "skateboarding",
    "skiing",
    "snooker",
    "snowboarding",
    "soccer",
    "softball",
    "sports",
    "sports event",
    "sumo wrestling",
    "surfing",
    "swimming",
    "table tennis",
    "tennis",
    "track/field",
    "triathlon",
    "volleyball",
    "water polo",
    "water skiing",
    "watersports",
    "weightlifting",
    "wrestling",
  }
)

_NON_MATCHUP_GENRES: frozenset[str] = frozenset(
  {
    "sports talk",
    "sports non-event",
    "documentary",
    "biography",
    "drama",
    "comedy",
    "comedy drama",
    "movie",
    "reality",
    "competition reality",
    "game show",
    "interview",
    "talk",
    "news",
    "newsmagazine",
    "sitcom",
    "animated",
    "children",
    "how-to",
    "travel",
    "history",
    "american history",
  }
)

_MATCHUP_SEP_RE = re.compile(
  r"\s+(?:vs\.?|v\.|at|@|c\.|contre|contra)\s+",
  re.IGNORECASE,
)
_EPISODE_PREFIX_RE = re.compile(
  r"^S\d+E\d+\s*[·•:\-–—]\s*",
  re.IGNORECASE,
)
_EPISODE_SEP_RE = re.compile(r"^\s*[·•:\-–—]\s*")
_CLAUSE_SPLIT_RE = re.compile(r"\s*[:;]\s*|\s+[-–—]{1,2}\s+")
_PLACEHOLDER_SIDES: frozenset[str] = frozenset(
  {
    "tbd",
    "tbc",
    "tba",
    "to be announced",
    "to be determined",
    "teams tba",
    "teams tbd",
  }
)


def _strip_episode_prefix(sub_title: str, episode_num: str = "") -> str:
  cleaned = sub_title.strip()
  ep = episode_num.strip()
  if ep:
    if cleaned.casefold() == ep.casefold():
      return ""
    if cleaned.casefold().startswith(ep.casefold()):
      rem = cleaned[len(ep) :]
      sep_match = _EPISODE_SEP_RE.match(rem)
      if sep_match is not None:
        return rem[sep_match.end() :].strip()
  return _EPISODE_PREFIX_RE.sub("", cleaned).strip()


def _is_placeholder_matchup(clause: str) -> bool:
  parts = _MATCHUP_SEP_RE.split(clause, maxsplit=1)
  if len(parts) != 2:
    return False
  left = parts[0].strip(" .").casefold()
  right = parts[1].strip(" .").casefold()
  return left in _PLACEHOLDER_SIDES and right in _PLACEHOLDER_SIDES


def extract_sports_matchup(
  sub_title: str,
  *,
  category: str = "",
  episode_num: str = "",
) -> str:
  """Extract a concise team/opponent matchup from a sports subtitle.

  Args:
    sub_title: Raw program subtitle string.
    category: Comma-delimited program genres.
    episode_num: Optional formatted season/episode code (`SxxExx`).

  Returns:
    The extracted matchup clause, or `""` when the entry is not a sports
    matchup or contains only placeholder opponents on both sides.
  """
  genres = {g.strip().casefold() for g in category.split(",") if g.strip()}
  if not (genres & _SPORT_GENRES) or (genres & _NON_MATCHUP_GENRES):
    return ""

  cleaned = _strip_episode_prefix(sub_title, episode_num)
  if not cleaned or _MATCHUP_SEP_RE.search(cleaned) is None:
    return ""

  clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(cleaned) if c.strip()]
  matchup = next(
    (c for c in reversed(clauses) if _MATCHUP_SEP_RE.search(c) is not None),
    cleaned,
  )
  if _is_placeholder_matchup(matchup):
    return ""
  return matchup


def format_display_title(
  title: str,
  sub_title: str = "",
  *,
  category: str = "",
  episode_num: str = "",
) -> str:
  """Promote extracted sports matchup opponents onto `title` at export time.

  Args:
    title: Raw program title stored in the EPG database.
    sub_title: Raw program subtitle.
    category: Comma-delimited program genres.
    episode_num: Optional formatted season/episode code (`SxxExx`).

  Returns:
    Display title (`"{title}: {matchup}"` for sports matchups), or stripped
    `title` unchanged.
  """
  base = title.strip()
  if not base:
    return ""
  matchup = extract_sports_matchup(
    sub_title,
    category=category,
    episode_num=episode_num,
  )
  if not matchup or matchup.casefold() in base.casefold():
    return base
  return f"{base}: {matchup}"


def parse_xmltv_ts(raw: str) -> int:
  """Parse an XMLTV `YYYYMMDDHHMMSS [±HHMM]` timestamp into a Unix epoch."""
  cleaned = raw.strip()
  if not cleaned:
    return 0
  parts = cleaned.split()
  dt_part = parts[0][:14]
  tz_part = parts[1] if len(parts) > 1 else "+0000"
  try:
    if len(dt_part) == 14 and len(tz_part) == 5 and tz_part[0] in "+-":
      dt = datetime.strptime(f"{dt_part} {tz_part}", "%Y%m%d%H%M%S %z")
    else:
      dt = datetime.strptime(dt_part.ljust(14, "0"), "%Y%m%d%H%M%S").replace(
        tzinfo=timezone.utc
      )
    return int(dt.timestamp())
  except ValueError:
    return 0


class _BinaryReadable(Protocol):
  def read(self, size: int = -1, /) -> bytes: ...


class _BoundedXmlStream:
  """Bounded binary reader defending `ET.iterparse` against zip/entity bombs."""

  def __init__(
    self,
    raw: _BinaryReadable,
    *,
    max_bytes: int = MAX_XMLTV_DECOMPRESSED_BYTES,
  ) -> None:
    self._raw = raw
    self._max_bytes = max(1, max_bytes)
    self._bytes_read = 0
    self._tail = b""

  def read(self, size: int = -1) -> bytes:
    remaining = self._max_bytes - self._bytes_read
    read_cap = (
      min(65536, remaining + 1) if size < 0 else min(size, remaining + 1)
    )
    if read_cap <= 0:
      raise ValueError(
        f"XMLTV stream exceeded decompressed safety limit ({self._max_bytes} bytes)."
      )
    chunk = self._raw.read(read_cap)
    if not chunk:
      return b""
    self._bytes_read += len(chunk)
    if self._bytes_read > self._max_bytes:
      raise ValueError(
        f"XMLTV stream exceeded decompressed safety limit ({self._max_bytes} bytes)."
      )
    scan_buf = (self._tail + chunk).lower()
    if b"<!entity" in scan_buf:
      raise ValueError(
        "XMLTV stream contains forbidden XML ENTITY declaration."
      )
    self._tail = chunk[-16:]
    return chunk


@contextlib.contextmanager
def open_xml_stream(
  path: Path,
  *,
  max_bytes: int = MAX_XMLTV_DECOMPRESSED_BYTES,
) -> Iterator[_BoundedXmlStream]:
  """Open a plain or gzip-compressed XMLTV file with bounded decompression."""
  with path.open("rb") as probe_fh:
    magic = probe_fh.read(2)
  if magic == b"\x1f\x8b":
    with gzip.open(path, "rb") as gz_fh:
      yield _BoundedXmlStream(gz_fh, max_bytes=max_bytes)
  else:
    with path.open("rb") as raw_fh:
      yield _BoundedXmlStream(raw_fh, max_bytes=max_bytes)


@dataclass(slots=True)
class ProgramItem:
  """Normalized EPG program schedule item."""

  id: str
  channel_id: str
  title: str
  sub_title: str = ""
  description: str = ""
  category: str = ""
  start_timestamp: int = 0
  stop_timestamp: int = 0
  episode_num: str = ""
  air_date: str = ""
  rating: str = ""
  is_new: bool = False
  is_live_airing: bool = False

  def to_dict(self, *, now_ts: int | None = None) -> ProgramItemDict:
    d: ProgramItemDict = {
      "id": self.id,
      "channel_id": self.channel_id,
      "title": self.title,
      "sub_title": self.sub_title,
      "description": self.description,
      "category": self.category,
      "start_timestamp": self.start_timestamp,
      "stop_timestamp": self.stop_timestamp,
    }
    if self.episode_num:
      d["episode_num"] = self.episode_num
    if self.air_date:
      d["air_date"] = self.air_date
    if self.rating:
      d["rating"] = self.rating
    if self.is_new:
      d["is_new"] = True
    if self.is_live_airing:
      d["is_live_airing"] = True
    if (
      now_ts is not None
      and self.start_timestamp > 0
      and self.stop_timestamp > self.start_timestamp
    ):
      if self.start_timestamp <= now_ts < self.stop_timestamp:
        pct = (
          (now_ts - self.start_timestamp)
          / (self.stop_timestamp - self.start_timestamp)
          * 100.0
        )
        d["progress_pct"] = round(min(100.0, max(0.0, pct)), 1)
        d["is_live"] = True
      else:
        d["is_live"] = False
    return d


def _program_quality_key(
  item: ProgramItem, seq_idx: int
) -> tuple[int, int, int, int]:
  return (
    1 if (item.is_live_airing or "live" in item.title.lower()) else 0,
    len(item.description),
    len(item.sub_title),
    seq_idx,
  )


def reconcile_non_overlapping_schedule(
  items: Sequence[ProgramItem],
) -> list[ProgramItem]:
  """Deduplicate and solve 1D weighted interval scheduling without overlaps.

  Args:
    items: Raw unsorted or overlapping `ProgramItem` candidates for one channel.

  Returns:
    Chronological, non-overlapping list of reconciled `ProgramItem` entries.
  """
  if not items:
    return []

  exact_map: dict[tuple[int, int, str], tuple[ProgramItem, int]] = {}
  open_ended: list[ProgramItem] = []
  for idx, p in enumerate(items):
    if p.start_timestamp <= 0 or not p.title:
      continue
    if p.stop_timestamp <= 0:
      open_ended.append(p)
      continue
    if p.stop_timestamp <= p.start_timestamp:
      continue
    key = (p.start_timestamp, p.stop_timestamp, p.title.casefold())
    prev = exact_map.get(key)
    if prev is None or _program_quality_key(p, idx) > _program_quality_key(
      prev[0], prev[1]
    ):
      exact_map[key] = (p, idx)

  if not exact_map:
    open_ended.sort(key=lambda p: (p.start_timestamp, p.id))
    return open_ended

  ordered_pairs = sorted(
    exact_map.values(),
    key=lambda pair: (
      pair[0].start_timestamp,
      pair[0].stop_timestamp,
      pair[1],
    ),
  )
  coalesced: list[tuple[ProgramItem, int]] = []
  for cand, idx in ordered_pairs:
    if coalesced:
      prev_p, prev_idx = coalesced[-1]
      if prev_p.title.casefold() == cand.title.casefold():
        ov = min(prev_p.stop_timestamp, cand.stop_timestamp) - max(
          prev_p.start_timestamp, cand.start_timestamp
        )
        min_dur = min(
          prev_p.stop_timestamp - prev_p.start_timestamp,
          cand.stop_timestamp - cand.start_timestamp,
        )
        if ov > 0 and ov >= 0.40 * min_dur:
          if _program_quality_key(cand, idx) >= _program_quality_key(
            prev_p, prev_idx
          ):
            coalesced[-1] = (cand, idx)
          continue
    coalesced.append((cand, idx))

  has_any_overlap = any(
    coalesced[i][0].stop_timestamp > coalesced[i + 1][0].start_timestamp
    for i in range(len(coalesced) - 1)
  )
  if not has_any_overlap:
    return [p for p, _ in coalesced]

  n = len(coalesced)
  dp = [0.0] * n
  parent = [-1] * n
  near_heap: list[tuple[int, int]] = []
  best_far_dp = -1.0
  best_far_idx = -1

  def _base_weight(p: ProgramItem, seq_idx: int) -> float:
    dur = float(p.stop_timestamp - p.start_timestamp)
    live_bonus = 300.0 if "live" in p.title.lower() else 0.0
    desc_bonus = float(min(180, len(p.description)) + min(60, len(p.sub_title)))
    return dur + live_bonus + desc_bonus + 0.01 * seq_idx

  for j in range(n):
    pj, idx_j = coalesced[j]
    dur_j = pj.stop_timestamp - pj.start_timestamp
    wj = _base_weight(pj, idx_j)
    cutoff_stop = pj.start_timestamp - 60
    while near_heap and near_heap[0][0] < cutoff_stop:
      _stop_k, k = heapq.heappop(near_heap)
      if dp[k] > best_far_dp or (dp[k] == best_far_dp and k > best_far_idx):
        best_far_dp = dp[k]
        best_far_idx = k

    best_val = wj
    best_prev = -1
    if best_far_idx != -1:
      cand_far = best_far_dp + wj
      if cand_far > best_val:
        best_val = cand_far
        best_prev = best_far_idx

    for _stop_i, i in near_heap:
      pi, _ = coalesced[i]
      if pi.start_timestamp >= pj.start_timestamp:
        continue
      if pj.stop_timestamp <= pi.stop_timestamp:
        continue
      ov = pi.stop_timestamp - pj.start_timestamp
      dur_i = pi.stop_timestamp - pi.start_timestamp
      if ov > 0 and (ov > _BUMPER_OVERLAP_SEC or ov > 0.20 * min(dur_i, dur_j)):
        continue
      trimmed_penalty = float(max(0, ov))
      contig_bonus = (
        240.0 if abs(pi.stop_timestamp - pj.start_timestamp) <= 60 else 0.0
      )
      cand_val = dp[i] + wj - trimmed_penalty + contig_bonus
      if cand_val > best_val or (
        cand_val == best_val and best_prev != -1 and i > best_prev
      ):
        best_val = cand_val
        best_prev = i
    dp[j] = best_val
    parent[j] = best_prev
    heapq.heappush(near_heap, (pj.stop_timestamp, j))

  best_end = max(range(n), key=lambda k: dp[k])
  chosen_rev: list[ProgramItem] = []
  cur = best_end
  while cur != -1:
    chosen_rev.append(coalesced[cur][0])
    cur = parent[cur]
  chosen = list(reversed(chosen_rev))

  result: list[ProgramItem] = []
  for idx, item in enumerate(chosen):
    if (
      idx + 1 < len(chosen)
      and item.stop_timestamp > chosen[idx + 1].start_timestamp
    ):
      item = replace(item, stop_timestamp=chosen[idx + 1].start_timestamp)
    if item.stop_timestamp > item.start_timestamp:
      result.append(item)
  return result


class GuideChannelProto(Protocol):
  """Minimal channel protocol consumed by `bellhop.epg` without Web UI."""

  @property
  def chno(self) -> int: ...

  @property
  def sd_chno(self) -> int | None: ...

  @property
  def name(self) -> str: ...

  @property
  def callsign(self) -> str | None: ...

  @property
  def logo(self) -> str: ...

  @property
  def language(self) -> str: ...

  @property
  def epg_channel_id(self) -> str: ...

  @property
  def epg_aliases(self) -> tuple[str, ...]: ...

  @property
  def gracenote_station_id(self) -> str: ...


class GuideSnapshotProto(Protocol):
  """Minimal lineup snapshot interface consumed by `bellhop.epg`."""

  @property
  def lineup_id(self) -> str: ...

  @property
  def provider(self) -> str: ...

  @property
  def market(self) -> str: ...

  @property
  def postal_prefix(self) -> str: ...

  @property
  def xmltv_url(self) -> str: ...

  @property
  def channels(self) -> Sequence[GuideChannelProto]: ...

  def build_epg_channel_lookup(self) -> dict[str, str]: ...

  def build_epg_candidate_chains(self) -> dict[str, tuple[str, ...]]: ...


class GuideStoreProto(Protocol):
  """Hot-reloading guide store protocol consumed by `EpgRefreshService`."""

  def get_snapshot(
    self, *, force_reload: bool = False
  ) -> GuideSnapshotProto: ...

  def touch_epg_revision(self, *, xmltv_url: str = "") -> None: ...


@runtime_checkable
class MultiGuideStoreProto(GuideStoreProto, Protocol):
  """Multi-lineup guide store extension returning all configured snapshots."""

  def get_all_snapshots(
    self, *, force_reload: bool = False
  ) -> Mapping[str, GuideSnapshotProto]: ...


def _collect_channel_bindings(
  channels: Sequence[GuideChannelProto],
  out: dict[str, tuple[str, str, str, list[str]]],
) -> None:
  for ch in channels:
    cid = channel_storage_id(ch)
    eid = ch.epg_channel_id.strip().lower()
    gn_id = ch.gracenote_station_id.strip()
    aliases = [a.strip().lower() for a in ch.epg_aliases if a.strip()]
    prev = out.get(cid)
    if prev is None:
      out[cid] = (cid, eid, gn_id, list(dict.fromkeys(aliases)))
    else:
      p_cid, p_eid, p_gn, p_aliases = prev
      merged_aliases = list(dict.fromkeys((*p_aliases, *aliases)))
      out[cid] = (p_cid, p_eid or eid, p_gn or gn_id, merged_aliases)


def _compute_raw_guide_fingerprint(snap: GuideSnapshotProto) -> str:
  """Compute uncached SHA-256 fingerprint of station-keyed EPG bindings."""
  by_cid: dict[str, tuple[str, str, str, list[str]]] = {}
  _collect_channel_bindings(snap.channels, by_cid)
  rows = [by_cid[k] for k in sorted(by_cid)]
  payload = json.dumps(rows, separators=(",", ":"), ensure_ascii=True)
  return hashlib.sha256(payload.encode("ascii")).hexdigest()[:24]


def compute_guide_fingerprint(snap: GuideSnapshotProto) -> str:
  """Compute a deterministic SHA-256 fingerprint of channel-to-EPG bindings.

  Unlike file `mtime_ns`, this fingerprint stays identical when `bellhop run`
  re-exports an unchanged lineup, allowing `bellhop run` and `bellhop serve`
  to share SQLite EPG refresh state cleanly.

  Args:
    snap: Active lineup snapshot exposing channels and guide bindings.

  Returns:
    24-character lowercase hex SHA-256 prefix identifying the guide bindings.
  """
  cached = getattr(snap, "_guide_fingerprint", "")
  if isinstance(cached, str) and cached:
    return cached
  return _compute_raw_guide_fingerprint(snap)


def channel_storage_id(ch: GuideChannelProto) -> str:
  """Return canonical `guide_airings.channel_id` for one channel."""
  return resolve_channel_id(
    channel_id=str(getattr(ch, "channel_id", "") or ""),
    gracenote_station_id=ch.gracenote_station_id,
    epg_channel_id=ch.epg_channel_id,
    chno=ch.chno,
  )


def compute_multi_guide_fingerprint(
  snapshots: Mapping[str, GuideSnapshotProto],
) -> str:
  """Compute deterministic fingerprint across one or more lineup snapshots."""
  if list(snapshots.keys()) == [DEFAULT_LINEUP_KEY]:
    return compute_guide_fingerprint(snapshots[DEFAULT_LINEUP_KEY])
  by_cid: dict[str, tuple[str, str, str, list[str]]] = {}
  for snap in snapshots.values():
    _collect_channel_bindings(snap.channels, by_cid)
  rows = [by_cid[k] for k in sorted(by_cid)]
  payload = json.dumps(rows, separators=(",", ":"), ensure_ascii=True)
  return hashlib.sha256(payload.encode("ascii")).hexdigest()[:24]

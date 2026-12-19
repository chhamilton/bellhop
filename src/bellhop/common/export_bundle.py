"""Typed reader and hot-reload cache for Phase (5) `output/xtream/` bundles.

Consumed by `bellhop.web.store.LineupGuideStore` (Web TV Guide UI),
`bellhop.xtream.server.XtreamExportStore` (Passthrough Xtream Codes API server),
and `bellhop.epg.sync` so bundle discovery, split-JSON fallbacks,
category synthesis, and mtime caching live in one place.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Generic, TypeVar

from bellhop.common.accounts import normalize_exp_date
from bellhop.common.api_contracts import MissingChannelDict
from bellhop.common.dial import (
  default_channel_number,
  dial_sort_key,
  resolve_channel_id,
)
from bellhop.common.text_utils import opt_int

BUNDLE_FILENAMES: tuple[str, ...] = ("bellhop_xtream_playlist.json",)


def as_str_dict(val: object) -> dict[str, Any]:
  """Return a shallow `dict[str, Any]` copy when `val` is a `Mapping`."""
  return dict(val) if isinstance(val, Mapping) else {}


def resolve_preferred_epg_base_id(
  *,
  chno: int,
  gracenote_station_id: str | None = "",
  official_tvg_id: str | None = "",
  raw_epg_channel_id: str | None = "",
) -> str:
  """Choose canonical XMLTV channel ID before collision disambiguation."""
  gn_id = (gracenote_station_id or "").strip()
  if gn_id:
    return f"sd.{gn_id}"
  raw_id = (raw_epg_channel_id or "").strip()
  if raw_id:
    return raw_id
  off_id = (official_tvg_id or "").strip()
  if off_id:
    return off_id
  return f"bellhop.{chno}.tv"


def assign_unique_slot_epg_ids(
  slots: Sequence[tuple[int, int | None, str]],
) -> dict[int, str]:
  """Assign unique case-insensitive XMLTV channel IDs across all channel slots.

  Primary/HD slots keep the unsuffixed base ID while secondary or colliding
  slots receive a `.{chno}` suffix so `/xmltv.php` never drops duplicates.
  """
  ordered = sorted(
    slots,
    key=lambda item: (
      1 if (item[1] is not None and item[0] == item[1]) else 0,
      item[0],
    ),
  )
  claimed_lower: set[str] = set()
  assigned: dict[int, str] = {}
  for chno, _sd_chno, base_id in ordered:
    base = base_id.strip() or f"bellhop.{chno}.tv"
    cand = base
    if cand.lower() in claimed_lower:
      cand = f"{base}.{chno}"
      suffix = 2
      while cand.lower() in claimed_lower:
        cand = f"{base}.{chno}.{suffix}"
        suffix += 1
    claimed_lower.add(cand.lower())
    assigned[chno] = cand
  return assigned


def build_epg_lookup_from_pairs(
  pairs: Iterable[tuple[str, Sequence[str]]],
) -> dict[str, str]:
  """Build lowercase channel ID -> canonical `epg_channel_id` lookup map."""
  lookup: dict[str, str] = {}
  cleaned_rows: list[tuple[str, Sequence[str]]] = []
  for raw_canonical, aliases in pairs:
    canonical = raw_canonical.strip()
    if not canonical:
      continue
    lookup[canonical.lower()] = canonical
    cleaned_rows.append((canonical, aliases))
  for canonical, aliases in cleaned_rows:
    for alias in aliases:
      cleaned = alias.strip()
      if cleaned and cleaned.lower() not in lookup:
        lookup[cleaned.lower()] = canonical
  return lookup


def build_epg_chains_from_pairs(
  pairs: Iterable[tuple[str, Sequence[str]]],
) -> dict[str, tuple[str, ...]]:
  """Build ordered `canonical_epg_id -> (primary, aliases...)` lookup map."""
  chains: dict[str, list[str]] = {}
  for raw_canonical, aliases in pairs:
    canonical = raw_canonical.strip()
    if not canonical:
      continue
    bucket = chains.setdefault(canonical, [])
    for cand in (canonical, *aliases):
      low = cand.strip().lower()
      if low and low not in bucket:
        bucket.append(low)
  return {k: tuple(v) for k, v in chains.items()}


@dataclass(slots=True)
class ExportCategoryRecord:
  """Normalized category parsed from an Xtream bundle."""

  category_id: str
  category_name: str
  parent_id: int = 0
  channel_count: int = 0


@dataclass(slots=True)
class ExportStreamRecord:
  """Normalized mapped channel record parsed from Phase (5) export artifacts."""

  num: int
  sd_chno: int | None
  name: str
  callsign: str | None
  stream_id: int
  stream_type: str
  stream_icon: str
  epg_channel_id: str
  epg_aliases: tuple[str, ...]
  added: str
  is_adult: int
  category_id: str
  category_ids: tuple[int, ...]
  category_name: str
  custom_sid: str
  tv_archive: int
  tv_archive_duration: int
  language: str
  quality_tier: str
  gracenote_station_id: str
  direct_source: str
  channel_number: str = ""
  channel_id: str = ""
  stream_icon_dark: str = ""
  stream_icon_light: str = ""
  upstream_stream_id: int = 0
  is_duplicate: bool = False
  canonical_chno: int = 0
  fallback_sources: tuple[str, ...] = ()
  fallback_stream_ids: tuple[int, ...] = ()

  def __post_init__(self) -> None:
    if not self.stream_icon_dark:
      self.stream_icon_dark = self.stream_icon
    if not self.stream_icon_light:
      self.stream_icon_light = self.stream_icon_dark
    if self.upstream_stream_id <= 0:
      self.upstream_stream_id = self.stream_id
    if self.canonical_chno <= 0:
      self.canonical_chno = self.num
    if not self.channel_number:
      self.channel_number = default_channel_number(self.num)
    if not self.channel_id:
      self.channel_id = resolve_channel_id(
        channel_id=self.channel_id,
        gracenote_station_id=self.gracenote_station_id,
        epg_channel_id=self.epg_channel_id,
        chno=self.num,
      )


@dataclass(slots=True)
class _ParsedStreamRow:
  num: int
  entry: dict[str, Any]
  guide: dict[str, Any]
  sd_chno: int | None
  gn_sid: str
  raw_epg_id: str
  official_tvg_id: str
  is_duplicate: bool
  canonical_chno: int


def _parse_raw_categories(
  raw_categories: Sequence[Any],
) -> tuple[list[ExportCategoryRecord], dict[str, ExportCategoryRecord]]:
  cat_by_id: dict[str, ExportCategoryRecord] = {}
  categories: list[ExportCategoryRecord] = []
  for raw_cat in raw_categories:
    item = as_str_dict(raw_cat)
    cid = str(item.get("category_id") or "").strip()
    cname = str(item.get("category_name") or "General").strip() or "General"
    if cid and cid not in cat_by_id:
      cat = ExportCategoryRecord(
        category_id=cid,
        category_name=cname,
        parent_id=int(item.get("parent_id") or 0),
      )
      cat_by_id[cid] = cat
      categories.append(cat)
  return categories, cat_by_id


def _parse_fallback_stream_ids(raw_fallback_ids: object) -> tuple[int, ...]:
  parsed: list[int] = []
  if not isinstance(raw_fallback_ids, list):
    return ()
  for raw_fid in raw_fallback_ids:
    if isinstance(raw_fid, bool):
      continue
    try:
      fid = int(raw_fid)
    except (TypeError, ValueError):
      continue
    if fid > 0 and fid not in parsed:
      parsed.append(fid)
  return tuple(parsed)


def _build_stream_record(
  row: _ParsedStreamRow,
  *,
  cat_id: str,
  cat_name: str,
  category_ids: tuple[int, ...],
  unique_epg_by_chno: Mapping[int, str],
  default_added: str,
) -> ExportStreamRecord:
  entry = row.entry
  guide = row.guide
  epg_lookup_num = (
    row.canonical_chno
    if (row.is_duplicate and row.canonical_chno in unique_epg_by_chno)
    else row.num
  )
  epg_id = unique_epg_by_chno.get(
    epg_lookup_num, row.raw_epg_id or f"bellhop.{epg_lookup_num}.tv"
  )
  aliases: list[str] = [epg_id]
  for alias in (
    row.raw_epg_id,
    row.official_tvg_id,
    str(guide.get("upstream_epg_channel_id") or "").strip(),
  ):
    if alias and alias not in aliases:
      aliases.append(alias)

  callsign_raw = entry.get("callsign") or guide.get("callsign")
  raw_fallbacks = guide.get("fallback_sources")
  fallbacks = (
    tuple(str(u) for u in raw_fallbacks if u and "***" not in str(u))
    if isinstance(raw_fallbacks, list)
    else ()
  )

  raw_stream_id = entry.get("stream_id")
  stream_id = int(raw_stream_id) if raw_stream_id is not None else 0
  raw_upstream_sid = guide.get("upstream_stream_id")
  upstream_stream_id = (
    int(raw_upstream_sid)
    if raw_upstream_sid is not None and int(raw_upstream_sid) > 0
    else stream_id
  )

  raw_chno_label = guide.get("channel_number") or entry.get("channel_number")
  channel_number = default_channel_number(
    row.num,
    str(raw_chno_label) if raw_chno_label is not None else None,
  )
  icon_dark = str(
    guide.get("official_logo_dark")
    or entry.get("stream_icon")
    or guide.get("official_logo")
    or ""
  )
  icon_light = str(
    guide.get("official_logo_light")
    or entry.get("stream_icon_light")
    or icon_dark
  )

  return ExportStreamRecord(
    num=row.num,
    sd_chno=row.sd_chno,
    name=str(entry.get("name") or f"Channel {row.num}"),
    callsign=str(callsign_raw) if callsign_raw else None,
    stream_id=stream_id,
    stream_type=str(entry.get("stream_type") or "live"),
    stream_icon=icon_dark,
    stream_icon_dark=icon_dark,
    stream_icon_light=icon_light,
    epg_channel_id=epg_id,
    epg_aliases=tuple(aliases),
    added=str(entry.get("added") or default_added),
    is_adult=int(entry.get("is_adult") or 0),
    category_id=cat_id,
    category_ids=category_ids,
    category_name=cat_name,
    custom_sid=str(entry.get("custom_sid") or channel_number),
    tv_archive=int(entry.get("tv_archive") or 0),
    tv_archive_duration=int(entry.get("tv_archive_duration") or 0),
    language=str(guide.get("language") or entry.get("language") or "").strip(),
    quality_tier=str(guide.get("quality_tier") or "unknown"),
    gracenote_station_id=row.gn_sid,
    direct_source=str(entry.get("direct_source") or "").strip(),
    channel_number=channel_number,
    channel_id=resolve_channel_id(
      channel_id=str(entry.get("channel_id") or guide.get("channel_id") or ""),
      gracenote_station_id=row.gn_sid,
      epg_channel_id=epg_id,
      chno=row.num,
    ),
    upstream_stream_id=upstream_stream_id,
    is_duplicate=row.is_duplicate,
    canonical_chno=row.canonical_chno,
    fallback_sources=fallbacks,
    fallback_stream_ids=_parse_fallback_stream_ids(
      guide.get("fallback_stream_ids")
    ),
  )


@dataclass(slots=True)
class ExportMissingChannelRecord:
  """Unavailable lineup channel parsed from a Phase (5) export bundle."""

  chno: int
  channel_number: str
  name: str
  callsign: str | None
  status: str
  reason: str = ""
  channel_id: str = ""

  def to_dict(self) -> MissingChannelDict:
    return {
      "channel_id": self.channel_id,
      "chno": self.chno,
      "channel_number": default_channel_number(self.chno, self.channel_number),
      "name": self.name,
      "callsign": self.callsign,
      "status": self.status,
      "reason": self.reason,
    }


@dataclass(frozen=True, slots=True)
class LineupBundleSpec:
  """Descriptor binding a configured lineup key to its export directory."""

  key: str
  label: str
  lineup_id: str
  xtream_dir: Path
  is_default: bool = False


def _parse_raw_missing_channels(
  raw_missing: Sequence[Any],
) -> list[ExportMissingChannelRecord]:
  records: list[ExportMissingChannelRecord] = []
  seen_chnos: set[int] = set()
  for raw_item in raw_missing:
    item = as_str_dict(raw_item)
    if not item:
      continue
    chno = opt_int(item.get("chno")) or 0
    if chno <= 0 or chno in seen_chnos:
      continue
    seen_chnos.add(chno)
    raw_label = item.get("channel_number")
    channel_number = default_channel_number(
      chno, str(raw_label) if raw_label is not None else None
    )
    cs_raw = item.get("callsign")
    callsign = str(cs_raw).strip() if cs_raw else None
    status = str(item.get("status") or "unmatched").strip().lower()
    if not status:
      status = "unmatched"
    records.append(
      ExportMissingChannelRecord(
        chno=chno,
        channel_number=channel_number,
        name=str(item.get("name") or f"Channel {chno}").strip()
        or f"Channel {chno}",
        callsign=callsign or None,
        status=status,
        reason=str(item.get("reason") or "").strip(),
        channel_id=str(item.get("channel_id") or "").strip(),
      )
    )
  records.sort(key=lambda r: dial_sort_key(r.chno, r.channel_number))
  return records


@dataclass(slots=True)
class ExportBundleData:
  """Typed in-memory representation of `output/xtream/` export files."""

  initialized: bool
  lineup_id: str = "UNINITIALIZED"
  provider: str = "Bellhop"
  market: str = ""
  postal_prefix: str = ""
  timezone: str = "UTC"
  max_connections: str = "1"
  allowed_output_formats: tuple[str, ...] = ("m3u8", "ts")
  exp_date: str | None = None
  is_trial: str = "0"
  account_username: str = ""
  xmltv_url: str = ""
  all_category_id: str = ""
  categories: list[ExportCategoryRecord] = field(default_factory=list)
  streams: list[ExportStreamRecord] = field(default_factory=list)
  missing_channels: list[ExportMissingChannelRecord] = field(
    default_factory=list
  )
  loaded_at: float = 0.0


class ExportBundleReader:
  """Mtime-aware shared cache for `output/xtream/` export bundles."""

  def __init__(
    self,
    xtream_dir: Path,
    *,
    fallback_xmltv_url: str = "",
    fallback_xmltv_url_provider: Callable[[], str] | None = None,
    extra_watched_files: Sequence[Path] = (),
  ) -> None:
    self.xtream_dir = xtream_dir.resolve()
    self._fallback_xmltv_url = fallback_xmltv_url.strip()
    self._fallback_xmltv_url_provider = fallback_xmltv_url_provider
    self._extra_watched_files = tuple(p.resolve() for p in extra_watched_files)
    self._lock = threading.RLock()
    self._cached_sig: tuple[float, ...] = ()
    self._cached_bundle: ExportBundleData | None = None
    self._cached_fallback: str = ""

  @property
  def fallback_xmltv_url(self) -> str:
    with self._lock:
      return self._resolve_fallback_xmltv_url()

  @fallback_xmltv_url.setter
  def fallback_xmltv_url(self, value: str) -> None:
    with self._lock:
      self._fallback_xmltv_url = value.strip()
      self._fallback_xmltv_url_provider = None

  def _resolve_fallback_xmltv_url(self, explicit: str = "") -> str:
    direct = explicit.strip()
    if direct:
      return direct
    if self._fallback_xmltv_url_provider is not None:
      return self._fallback_xmltv_url_provider().strip()
    return self._fallback_xmltv_url

  def read_cached(
    self,
    *,
    force_reload: bool = False,
    fallback_xmltv_url: str = "",
  ) -> tuple[tuple[float, ...], ExportBundleData]:
    """Return `(signature, bundle_data)`, reloading on mtime changes."""
    with self._lock:
      sig = self.compute_signature()
      eff_fallback = self._resolve_fallback_xmltv_url(fallback_xmltv_url)
      if (
        not force_reload
        and self._cached_bundle is not None
        and sig == self._cached_sig
        and self._cached_fallback == eff_fallback
        and (not eff_fallback or bool(self._cached_bundle.xmltv_url))
      ):
        return sig, self._cached_bundle
      bundle = self.read(fallback_xmltv_url=eff_fallback)
      self._cached_sig = sig
      self._cached_bundle = bundle
      self._cached_fallback = eff_fallback
      return sig, bundle

  def watched_files(self) -> list[Path]:
    """Return ordered list of files whose mtimes control hot-reload caching."""
    files = [
      *(self.xtream_dir / name for name in BUNDLE_FILENAMES),
      self.xtream_dir / "get_live_streams.json",
      self.xtream_dir / "get_live_categories.json",
    ]
    files.extend(self._extra_watched_files)
    return files

  def compute_signature(self) -> tuple[float, ...]:
    """Compute `(mtime_ns, size)` signature across all watched exports."""
    sig: list[float] = []
    for path in self.watched_files():
      try:
        if path.is_file():
          st = path.stat()
          sig.extend((float(st.st_mtime_ns), float(st.st_size)))
        else:
          sig.extend((0.0, 0.0))
      except OSError:
        sig.extend((0.0, 0.0))
    return tuple(sig)

  def read(self, *, fallback_xmltv_url: str = "") -> ExportBundleData:
    """Load and normalize the Phase (5) export bundle from disk.

    Args:
      fallback_xmltv_url: Default XMLTV URL used when the bundle omits one.

    Returns:
      Normalized `ExportBundleData` (`initialized=False` on an empty volume).
    """
    eff_fallback = self._resolve_fallback_xmltv_url(fallback_xmltv_url)
    bundle_path = next(
      (
        p
        for name in BUNDLE_FILENAMES
        if (p := self.xtream_dir / name).is_file()
      ),
      self.xtream_dir / BUNDLE_FILENAMES[0],
    )
    if bundle_path.is_file():
      raw_bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
      return self.parse_bundle_dict(
        as_str_dict(raw_bundle),
        fallback_xmltv_url=eff_fallback,
      )

    streams_path = self.xtream_dir / "get_live_streams.json"
    cats_path = self.xtream_dir / "get_live_categories.json"
    raw_categories: list[Any] = []
    raw_streams: list[Any] = []
    if cats_path.is_file():
      loaded_cats = json.loads(cats_path.read_text(encoding="utf-8"))
      if isinstance(loaded_cats, list):
        raw_categories = loaded_cats
    if streams_path.is_file():
      loaded_streams = json.loads(streams_path.read_text(encoding="utf-8"))
      if isinstance(loaded_streams, list):
        raw_streams = loaded_streams

    return self._normalize_parsed_bundle(
      lineup_info={},
      server_info={},
      user_info={},
      raw_categories=raw_categories,
      raw_streams=raw_streams,
      resolved_xmltv_url=eff_fallback,
    )

  @classmethod
  def parse_bundle_dict(
    cls,
    raw_bundle: Mapping[str, Any],
    *,
    fallback_xmltv_url: str = "",
  ) -> ExportBundleData:
    """Normalize an in-memory Xtream bundle dict into `ExportBundleData`."""
    bundle = as_str_dict(raw_bundle)
    lineup_info = as_str_dict(bundle.get("lineup_info"))
    server_info = as_str_dict(bundle.get("server_info"))
    user_info = as_str_dict(bundle.get("user_info"))
    epg_guide = as_str_dict(bundle.get("epg_guide"))
    bundle_xmltv_url = str(
      server_info.get("xmltv_url") or epg_guide.get("xmltv_url") or ""
    ).strip()
    raw_categories = list(bundle.get("live_categories") or [])
    raw_streams = list(bundle.get("live_streams") or [])
    raw_missing = list(bundle.get("missing_channels") or ())
    resolved_xmltv_url = bundle_xmltv_url or fallback_xmltv_url.strip()
    return cls._normalize_parsed_bundle(
      lineup_info=lineup_info,
      server_info=server_info,
      user_info=user_info,
      raw_categories=raw_categories,
      raw_streams=raw_streams,
      raw_missing=raw_missing,
      resolved_xmltv_url=resolved_xmltv_url,
    )

  @staticmethod
  def _normalize_parsed_bundle(
    *,
    lineup_info: Mapping[str, Any],
    server_info: Mapping[str, Any],
    user_info: Mapping[str, Any],
    raw_categories: Sequence[Any],
    raw_streams: Sequence[Any],
    raw_missing: Sequence[Any] = (),
    resolved_xmltv_url: str,
  ) -> ExportBundleData:
    now = time.time()
    missing_channels = _parse_raw_missing_channels(raw_missing)

    if not raw_streams:
      return ExportBundleData(
        initialized=False,
        lineup_id=str(lineup_info.get("lineup_id") or "UNINITIALIZED"),
        provider=str(lineup_info.get("provider") or "Bellhop"),
        market=str(lineup_info.get("market") or ""),
        postal_prefix=str(lineup_info.get("postal_prefix") or ""),
        timezone=str(server_info.get("timezone") or "UTC"),
        xmltv_url=resolved_xmltv_url,
        missing_channels=missing_channels,
        loaded_at=now,
      )

    categories, cat_by_id = _parse_raw_categories(raw_categories)

    streams: list[ExportStreamRecord] = []
    default_added = str(int(now))
    parsed_rows: list[_ParsedStreamRow] = []
    slot_specs: list[tuple[int, int | None, str]] = []

    for idx, raw_entry in enumerate(raw_streams):
      entry = as_str_dict(raw_entry)
      if not entry:
        continue
      num = int(entry.get("num") or (idx + 1))
      guide = as_str_dict(entry.get("guide"))
      sd_raw = guide.get("sd_chno")
      sd_chno = int(sd_raw) if sd_raw is not None else None
      is_duplicate = bool(guide.get("is_duplicate", False))
      canonical_chno = int(guide.get("canonical_chno") or num)
      raw_epg_id = str(
        entry.get("epg_channel_id") or guide.get("epg_channel_id") or ""
      ).strip()
      gn_sid = str(
        guide.get("gracenote_station_id")
        or entry.get("gracenote_station_id")
        or ""
      ).strip()
      official_tvg_id = str(guide.get("official_tvg_id") or "").strip()
      if not is_duplicate:
        base_epg_id = resolve_preferred_epg_base_id(
          chno=num,
          gracenote_station_id=gn_sid,
          official_tvg_id=official_tvg_id,
          raw_epg_channel_id=raw_epg_id,
        )
        slot_specs.append((num, sd_chno, base_epg_id))
      parsed_rows.append(
        _ParsedStreamRow(
          num=num,
          entry=entry,
          guide=guide,
          sd_chno=sd_chno,
          gn_sid=gn_sid,
          raw_epg_id=raw_epg_id,
          official_tvg_id=official_tvg_id,
          is_duplicate=is_duplicate,
          canonical_chno=canonical_chno,
        )
      )

    unique_epg_by_chno = assign_unique_slot_epg_ids(slot_specs)
    explicit_all_cat_id = str(lineup_info.get("all_category_id") or "").strip()
    inferred_all_cat_id = ""

    for row in parsed_rows:
      cat_id = str(row.entry.get("category_id") or "1")
      existing_cat = cat_by_id.get(cat_id)
      cat_name = str(
        row.entry.get("category_name")
        or row.guide.get("group_title")
        or (existing_cat.category_name if existing_cat is not None else None)
        or "General"
      )
      if existing_cat is None:
        existing_cat = ExportCategoryRecord(
          category_id=cat_id,
          category_name=cat_name,
        )
        cat_by_id[cat_id] = existing_cat
        categories.append(existing_cat)

      raw_cat_ids = row.entry.get("category_ids")
      if isinstance(raw_cat_ids, list) and raw_cat_ids:
        category_ids = tuple(int(x) for x in raw_cat_ids)
      elif cat_id.isdigit():
        category_ids = (int(cat_id),)
      else:
        category_ids = (1,)

      if not explicit_all_cat_id and not inferred_all_cat_id:
        first_cat = cat_by_id.get("1")
        if (
          first_cat is not None
          and first_cat.category_name.strip().lower() == "all"
          and 1 in category_ids
          and (len(category_ids) > 1 or row.is_duplicate)
        ):
          inferred_all_cat_id = "1"

      counted_cids: set[str] = set()
      for cid_int in category_ids:
        cid_str = str(cid_int)
        if cid_str in cat_by_id and cid_str not in counted_cids:
          cat_by_id[cid_str].channel_count += 1
          counted_cids.add(cid_str)
      if not counted_cids:
        existing_cat.channel_count += 1

      streams.append(
        _build_stream_record(
          row,
          cat_id=cat_id,
          cat_name=cat_name,
          category_ids=category_ids,
          unique_epg_by_chno=unique_epg_by_chno,
          default_added=default_added,
        )
      )

    streams.sort(key=lambda s: dial_sort_key(s.num, s.channel_number))
    raw_fmts = user_info.get("allowed_output_formats")
    allowed_formats = (
      tuple(str(f) for f in raw_fmts if f)
      if isinstance(raw_fmts, list) and raw_fmts
      else ("m3u8", "ts")
    )
    resolved_all_cat_id = explicit_all_cat_id or inferred_all_cat_id

    return ExportBundleData(
      initialized=True,
      lineup_id=str(lineup_info.get("lineup_id") or "UNINITIALIZED"),
      provider=str(lineup_info.get("provider") or "Bellhop"),
      market=str(lineup_info.get("market") or ""),
      postal_prefix=str(lineup_info.get("postal_prefix") or ""),
      timezone=str(server_info.get("timezone") or "UTC"),
      max_connections=str(user_info.get("max_connections") or "1"),
      allowed_output_formats=allowed_formats,
      exp_date=normalize_exp_date(user_info.get("exp_date")),
      is_trial=str(user_info.get("is_trial") or "0"),
      account_username=str(user_info.get("username") or "").strip(),
      xmltv_url=resolved_xmltv_url,
      all_category_id=resolved_all_cat_id,
      categories=categories,
      streams=streams,
      missing_channels=missing_channels,
      loaded_at=now,
    )


class MultiExportBundleReader:
  """Cache manager spanning one or more configured lineup export directories."""

  def __init__(
    self,
    specs: Sequence[LineupBundleSpec] = (),
    *,
    specs_provider: Callable[[], Sequence[LineupBundleSpec]] | None = None,
    fallback_xmltv_url: str = "",
    fallback_xmltv_url_provider: Callable[[], str] | None = None,
    extra_watched_files: Sequence[Path] = (),
    default_xtream_dir: Path | None = None,
  ) -> None:
    self._static_specs = tuple(specs)
    self._specs_provider = specs_provider
    self._fallback_xmltv_url = fallback_xmltv_url.strip()
    self._fallback_xmltv_url_provider = fallback_xmltv_url_provider
    self._extra_watched_files = tuple(extra_watched_files)
    self._default_xtream_dir = (
      default_xtream_dir.resolve()
      if default_xtream_dir is not None
      else Path("output/xtream").resolve()
    )
    self._lock = threading.RLock()
    self._readers: dict[tuple[str, Path], ExportBundleReader] = {}

  @property
  def fallback_xmltv_url(self) -> str:
    with self._lock:
      if self._fallback_xmltv_url_provider is not None:
        return self._fallback_xmltv_url_provider().strip()
      return self._fallback_xmltv_url

  @fallback_xmltv_url.setter
  def fallback_xmltv_url(self, value: str) -> None:
    cleaned = value.strip()
    with self._lock:
      self._fallback_xmltv_url = cleaned
      self._fallback_xmltv_url_provider = None
      for reader in self._readers.values():
        reader.fallback_xmltv_url = cleaned

  def specs(self) -> tuple[LineupBundleSpec, ...]:
    """Return active lineup bundle specifications in configured order."""
    raw = (
      tuple(self._specs_provider())
      if self._specs_provider is not None
      else self._static_specs
    )
    if raw:
      return raw
    return (
      LineupBundleSpec(
        key="default",
        label="",
        lineup_id="",
        xtream_dir=self._default_xtream_dir,
        is_default=True,
      ),
    )

  @staticmethod
  def _default_key_from(active: tuple[LineupBundleSpec, ...]) -> str:
    for spec in active:
      if spec.is_default:
        return spec.key
    return active[0].key

  @classmethod
  def _resolve_key_from(
    cls, active: tuple[LineupBundleSpec, ...], requested: str | None = None
  ) -> str:
    cleaned = (requested or "").strip().lower()
    if cleaned:
      for spec in active:
        if spec.key.lower() == cleaned:
          return spec.key
      for spec in active:
        if spec.lineup_id and spec.lineup_id.strip().lower() == cleaned:
          return spec.key
    return cls._default_key_from(active)

  @classmethod
  def _spec_for_from(
    cls, active: tuple[LineupBundleSpec, ...], requested: str | None = None
  ) -> LineupBundleSpec:
    resolved = cls._resolve_key_from(active, requested)
    for spec in active:
      if spec.key == resolved:
        return spec
    return active[0]

  def default_key(self) -> str:
    """Return the default lineup key."""
    return self._default_key_from(self.specs())

  def resolve_key(self, requested: str | None = None) -> str:
    """Resolve `requested` lineup key or Gracenote ID, else default key."""
    return self._resolve_key_from(self.specs(), requested)

  def _reader_for_spec_locked(
    self,
    spec: LineupBundleSpec,
    active: tuple[LineupBundleSpec, ...],
  ) -> ExportBundleReader:
    active_cache_keys = {(s.key, s.xtream_dir.resolve()) for s in active}
    for dead_key in list(self._readers):
      if dead_key not in active_cache_keys:
        self._readers.pop(dead_key, None)

    cache_key = (spec.key, spec.xtream_dir.resolve())
    reader = self._readers.get(cache_key)
    if reader is None:
      reader = ExportBundleReader(
        spec.xtream_dir,
        fallback_xmltv_url=self._fallback_xmltv_url,
        fallback_xmltv_url_provider=self._fallback_xmltv_url_provider,
        extra_watched_files=self._extra_watched_files,
      )
      self._readers[cache_key] = reader
    return reader

  def reader_for(self, requested: str | None = None) -> ExportBundleReader:
    """Return the cached `ExportBundleReader` for `requested` lineup."""
    with self._lock:
      active = self.specs()
      spec = self._spec_for_from(active, requested)
      return self._reader_for_spec_locked(spec, active)


TSnap = TypeVar("TSnap")


class CachedBundleStore(Generic[TSnap]):
  """Thread-safe mtime-cached snapshot manager over `ExportBundleReader`s."""

  def __init__(
    self,
    *,
    build_snapshot: Callable[[ExportBundleData], TSnap],
    xtream_dir: Path | None = None,
    fallback_xmltv_url: str = "",
    bundle_reader: ExportBundleReader | None = None,
    multi_reader: MultiExportBundleReader | None = None,
    default_key: str = "default",
    on_reload: Callable[[str, ExportBundleReader, TSnap, TSnap], None]
    | None = None,
  ) -> None:
    resolved_dir = (
      xtream_dir.resolve()
      if xtream_dir is not None
      else Path("output/xtream").resolve()
    )
    self.xtream_dir = resolved_dir
    self.default_key_name = default_key
    self._fallback_xmltv_url = fallback_xmltv_url.strip()
    self._multi_reader = multi_reader
    self._bundle_reader: ExportBundleReader | None = (
      None
      if multi_reader is not None
      else (
        bundle_reader
        or ExportBundleReader(
          resolved_dir,
          fallback_xmltv_url=self._fallback_xmltv_url,
        )
      )
    )
    self._build_snapshot = build_snapshot
    self._on_reload = on_reload
    self._cache_lock = threading.RLock()
    self._reload_lock = threading.RLock()
    self._snapshots: dict[str, tuple[tuple[tuple[float, ...], str], TSnap]] = {}

  @property
  def multi_reader(self) -> MultiExportBundleReader | None:
    return self._multi_reader

  @property
  def bundle_reader(self) -> ExportBundleReader | None:
    return self._bundle_reader

  @property
  def fallback_xmltv_url(self) -> str:
    with self._cache_lock:
      if self._multi_reader is not None:
        return self._multi_reader.fallback_xmltv_url
      if self._bundle_reader is not None:
        return self._bundle_reader.fallback_xmltv_url
      return self._fallback_xmltv_url

  @fallback_xmltv_url.setter
  def fallback_xmltv_url(self, value: str) -> None:
    cleaned = value.strip()
    with self._cache_lock:
      self._fallback_xmltv_url = cleaned
      if self._multi_reader is not None:
        self._multi_reader.fallback_xmltv_url = cleaned
      elif self._bundle_reader is not None:
        self._bundle_reader.fallback_xmltv_url = cleaned

  def default_lineup_key(self) -> str:
    """Return configured default lineup key."""
    if self._multi_reader is not None:
      return self._multi_reader.default_key()
    return self.default_key_name

  def resolve_lineup_key(self, requested: str | None = None) -> str:
    """Resolve `requested` key or Gracenote ID to an active lineup key."""
    if self._multi_reader is not None:
      return self._multi_reader.resolve_key(requested)
    return self.default_key_name

  def reader_for(
    self, lineup_key: str | None = None
  ) -> tuple[str, ExportBundleReader]:
    """Return `(resolved_key, ExportBundleReader)` for `lineup_key`."""
    if self._multi_reader is not None:
      active = self._multi_reader.specs()
      key = self._multi_reader._resolve_key_from(active, lineup_key)
      return key, self._multi_reader.reader_for(key)
    assert self._bundle_reader is not None
    return self.default_key_name, self._bundle_reader

  def cached_snapshots(self) -> dict[str, TSnap] | None:
    """Return an instant copy of in-memory snapshots if populated."""
    with self._cache_lock:
      if not self._snapshots:
        return None
      return {k: entry[1] for k, entry in self._snapshots.items()}

  def transform_cached_snapshots(
    self, updater: Callable[[TSnap], TSnap]
  ) -> bool:
    """Apply an atomic copy-on-write update across cached snapshots."""
    with self._cache_lock:
      if not self._snapshots:
        return False
      for key in list(self._snapshots):
        sig, snap = self._snapshots[key]
        self._snapshots[key] = (sig, updater(snap))
      return True

  def snapshot_pairs(self) -> list[tuple[LineupBundleSpec, TSnap]]:
    """Return ordered `(LineupBundleSpec, TSnap)` across active lineups."""
    if self._multi_reader is None:
      spec = LineupBundleSpec(
        key=self.default_key_name,
        label="",
        lineup_id="",
        xtream_dir=self.xtream_dir,
        is_default=True,
      )
      return [(spec, self.get_snapshot())]
    out: list[tuple[LineupBundleSpec, TSnap]] = []
    for spec in self._multi_reader.specs():
      out.append((spec, self.get_snapshot(lineup_key=spec.key)))
    return out

  def get_snapshot(
    self,
    *,
    lineup_key: str | None = None,
    force_reload: bool = False,
  ) -> TSnap:
    """Return snapshot for `lineup_key`, reloading safely on disk change."""
    key, reader = self.reader_for(lineup_key)
    sig = reader.compute_signature()
    with self._cache_lock:
      fb_override = self._fallback_xmltv_url
    eff_fb = fb_override or reader.fallback_xmltv_url
    cache_key = (sig, eff_fb)
    if not force_reload:
      with self._cache_lock:
        cached = self._snapshots.get(key)
        if cached is not None and cached[0] == cache_key:
          return cached[1]

    with self._reload_lock:
      key, reader = self.reader_for(lineup_key)
      sig = reader.compute_signature()
      with self._cache_lock:
        prev_entry = self._snapshots.get(key)
        fb_override = self._fallback_xmltv_url
      eff_fb = fb_override or reader.fallback_xmltv_url
      cache_key = (sig, eff_fb)
      if (
        not force_reload
        and prev_entry is not None
        and prev_entry[0] == cache_key
      ):
        return prev_entry[1]

      read_sig, bundle_data = reader.read_cached(
        force_reload=force_reload,
        fallback_xmltv_url=fb_override,
      )
      snap = self._build_snapshot(bundle_data)
      updated_cache_key = (read_sig, eff_fb)
      with self._cache_lock:
        prev_after = self._snapshots.get(key)
        self._snapshots[key] = (updated_cache_key, snap)
      if prev_after is not None and self._on_reload is not None:
        self._on_reload(key, reader, prev_after[1], snap)
      return snap

  async def async_get_snapshot(
    self,
    *,
    lineup_key: str | None = None,
    force_reload: bool = False,
  ) -> TSnap:
    """Async-safe snapshot retrieval offloading disk reloads."""
    key, reader = self.reader_for(lineup_key)
    sig = reader.compute_signature()
    with self._cache_lock:
      fb_override = self._fallback_xmltv_url
    eff_fb = fb_override or reader.fallback_xmltv_url
    cache_key = (sig, eff_fb)
    if not force_reload:
      with self._cache_lock:
        cached = self._snapshots.get(key)
        if cached is not None and cached[0] == cache_key:
          return cached[1]
    return await asyncio.to_thread(
      self.get_snapshot, lineup_key=key, force_reload=force_reload
    )

  def get_all_snapshots(
    self, *, force_reload: bool = False
  ) -> dict[str, TSnap]:
    """Return snapshots for all configured lineups, pruning dead keys."""
    if self._multi_reader is None:
      return {
        self.default_key_name: self.get_snapshot(force_reload=force_reload)
      }
    specs = self._multi_reader.specs()
    active_keys = {spec.key for spec in specs}
    out: dict[str, TSnap] = {}
    for spec in specs:
      out[spec.key] = self.get_snapshot(
        lineup_key=spec.key, force_reload=force_reload
      )
    with self._cache_lock:
      for dead_key in list(self._snapshots):
        if dead_key not in active_keys:
          self._snapshots.pop(dead_key, None)
    return out

"""Read-only store loading Xtream JSON / M3U8 outputs with hot-reload."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import quote

from bellhop.common.api_contracts import (
  GuideCategoryDict as GuideCategoryDict,
)
from bellhop.common.api_contracts import (
  LineupOptionDict as LineupOptionDict,
)
from bellhop.common.api_contracts import (
  MissingChannelDict as MissingChannelDict,
)
from bellhop.common.api_contracts import (
  ProgramItemDict as ProgramItemDict,
)
from bellhop.common.api_contracts import (
  PublicChannelDict as PublicChannelDict,
)
from bellhop.common.dial import (
  default_channel_number,
  dial_sort_key,
  resolve_channel_id,
)
from bellhop.common.export_bundle import (
  CachedBundleStore,
  ExportBundleData,
  ExportBundleReader,
  ExportMissingChannelRecord,
  MultiExportBundleReader,
  build_epg_chains_from_pairs,
  build_epg_lookup_from_pairs,
)
from bellhop.epg.constants import EPG_RECENT_FLOOR_SEC
from bellhop.epg.models import (
  DEFAULT_LINEUP_KEY,
  _compute_raw_guide_fingerprint,
)
from bellhop.epg.models import (
  ProgramItem as ProgramItem,
)
from bellhop.epg.models import (
  open_xml_stream as open_xml_stream,
)
from bellhop.epg.models import (
  parse_xmltv_ts as parse_xmltv_ts,
)
from bellhop.epg.models import (
  reconcile_non_overlapping_schedule as reconcile_non_overlapping_schedule,
)

logger = logging.getLogger("bellhop.web.store")


@dataclass(slots=True)
class GuideCategory:
  """Lineup category with live channel count for the Web Guide sidebar."""

  category_id: str
  category_name: str
  channel_count: int = 0

  def to_dict(self) -> GuideCategoryDict:
    return {
      "category_id": self.category_id,
      "category_name": self.category_name,
      "channel_count": self.channel_count,
    }


@dataclass(slots=True)
class WebChannel:
  """Mapped lineup channel prepared for web guide and local relay."""

  chno: int
  sd_chno: int | None
  name: str
  callsign: str | None
  logo: str
  category_id: str
  category_name: str
  language: str
  quality_tier: str
  epg_channel_id: str
  stream_id: int
  direct_source: str
  logo_light: str = ""
  fallback_sources: list[str] = field(default_factory=list)
  fallback_stream_ids: tuple[int, ...] = ()
  epg_aliases: tuple[str, ...] = ()
  gracenote_station_id: str = ""
  channel_number: str = ""
  channel_id: str = ""
  is_duplicate: bool = False

  def __post_init__(self) -> None:
    if not self.channel_id:
      self.channel_id = resolve_channel_id(
        channel_id=self.channel_id,
        gracenote_station_id=self.gracenote_station_id,
        epg_channel_id=self.epg_channel_id,
        chno=self.chno,
      )

  def to_public_dict(
    self,
    programs: list[ProgramItem],
    *,
    now_ts: int,
    upcoming_limit: int = 48,
  ) -> PublicChannelDict:
    """Serialize channel for UI without exposing upstream credentials."""
    now_prog: ProgramItemDict | None = None
    next_prog: ProgramItemDict | None = None
    upcoming: list[ProgramItemDict] = []
    recent_floor = now_ts - EPG_RECENT_FLOOR_SEC

    for p in programs:
      if p.stop_timestamp > 0 and p.stop_timestamp <= recent_floor:
        continue
      p_dict = p.to_dict(now_ts=now_ts)
      if now_prog is None and p.start_timestamp <= now_ts < p.stop_timestamp:
        now_prog = p_dict
      elif (
        now_prog is not None
        and next_prog is None
        and p.start_timestamp >= now_ts
        or now_prog is None
        and next_prog is None
        and p.start_timestamp > now_ts
      ):
        next_prog = p_dict

      if len(upcoming) < upcoming_limit:
        upcoming.append(p_dict)

    cid_q = quote(self.channel_id, safe="")
    return {
      "channel_id": self.channel_id,
      "chno": self.chno,
      "channel_number": default_channel_number(self.chno, self.channel_number),
      "sd_chno": self.sd_chno,
      "name": self.name,
      "callsign": self.callsign,
      "logo": self.logo,
      "logo_light": self.logo_light or self.logo,
      "category_id": self.category_id,
      "category_name": self.category_name,
      "language": self.language,
      "quality_tier": self.quality_tier,
      "epg_channel_id": self.epg_channel_id,
      "is_duplicate": self.is_duplicate,
      "stream_id": self.stream_id,
      "stream_url": f"/api/stream/{cid_q}.ts",
      "hls_url": f"/api/hls/{cid_q}/index.m3u8",
      "now_playing": now_prog,
      "up_next": next_prog,
      "schedule": upcoming,
    }


WebMissingChannel = ExportMissingChannelRecord


@dataclass(slots=True)
class LineupSnapshot:
  """Immutable in-memory snapshot of lineup categories and mapped channels."""

  lineup_id: str = ""
  provider: str = "Bellhop"
  market: str = ""
  postal_prefix: str = ""
  timezone: str = "UTC"
  loaded_at: float = 0.0
  xmltv_url: str = ""
  categories: list[GuideCategory] = field(default_factory=list)
  channels: list[WebChannel] = field(default_factory=list)
  missing_channels: list[WebMissingChannel] = field(default_factory=list)
  channels_by_chno: dict[int, WebChannel] = field(default_factory=dict)
  channels_by_id: dict[str, WebChannel] = field(default_factory=dict)
  _epg_lookup: dict[str, str] | None = field(
    default=None, init=False, repr=False
  )
  _epg_chains: dict[str, tuple[str, ...]] | None = field(
    default=None, init=False, repr=False
  )
  _guide_fingerprint: str = field(default="", init=False, repr=False)

  @property
  def guide_fingerprint(self) -> str:
    """Cached SHA-256 fingerprint of channel-to-EPG bindings."""
    if not self._guide_fingerprint:
      self._guide_fingerprint = _compute_raw_guide_fingerprint(self)
    return self._guide_fingerprint

  def build_epg_channel_lookup(self) -> dict[str, str]:
    """Build lowercase upstream channel ID to canonical EPG ID map."""
    if self._epg_lookup is None:
      self._epg_lookup = build_epg_lookup_from_pairs(
        (ch.epg_channel_id, ch.epg_aliases) for ch in self.channels
      )
    return self._epg_lookup

  def build_epg_candidate_chains(self) -> dict[str, tuple[str, ...]]:
    """Build ordered fallback chains `canonical_epg_id -> alias tuple`."""
    if self._epg_chains is None:
      self._epg_chains = build_epg_chains_from_pairs(
        (ch.epg_channel_id, ch.epg_aliases) for ch in self.channels
      )
    return self._epg_chains


class LineupGuideStore:
  """Loads Phase (5) Xtream JSON bundle outputs with thread-safe hot-reload."""

  def __init__(
    self,
    xtream_dir: Path | None = None,
    *,
    fallback_xmltv_url: str = "",
    bundle_reader: ExportBundleReader | None = None,
    multi_reader: MultiExportBundleReader | None = None,
  ) -> None:
    resolved_dir = (
      xtream_dir.resolve()
      if xtream_dir is not None
      else Path("output/xtream").resolve()
    )
    self.xtream_dir = resolved_dir
    self._stamp_lock = threading.Lock()
    self._last_updated_at: float = 0.0
    self._epg_overlay_url: str = ""
    self._cache: CachedBundleStore[LineupSnapshot] = CachedBundleStore(
      build_snapshot=self._bundle_to_snapshot,
      xtream_dir=resolved_dir,
      fallback_xmltv_url=fallback_xmltv_url,
      bundle_reader=bundle_reader,
      multi_reader=multi_reader,
      default_key=DEFAULT_LINEUP_KEY,
      on_reload=self._log_reload,
    )

  @property
  def fallback_xmltv_url(self) -> str:
    return self._cache.fallback_xmltv_url

  @fallback_xmltv_url.setter
  def fallback_xmltv_url(self, value: str) -> None:
    self._cache.fallback_xmltv_url = value

  def _next_updated_at(self) -> float:
    with self._stamp_lock:
      candidate = round(time.time(), 3)
      if candidate <= self._last_updated_at:
        candidate = round(self._last_updated_at + 0.001, 3)
      self._last_updated_at = candidate
      return candidate

  def _log_reload(
    self,
    key: str,
    reader: ExportBundleReader,
    prev_snap: LineupSnapshot,
    snap: LineupSnapshot,
  ) -> None:
    delta = len(snap.channels) - len(prev_snap.channels)
    delta_str = f" ({delta:+d})" if delta else ""
    logger.info(
      "Reloaded Web Guide lineup [%s] from %s: %d channels%s across %d categories [%s].",
      key,
      reader.xtream_dir,
      len(snap.channels),
      delta_str,
      len(snap.categories),
      snap.lineup_id,
    )

  def default_lineup_key(self) -> str:
    """Return configured default lineup key (`"default"` in single-lineup)."""
    return self._cache.default_lineup_key()

  def resolve_lineup_key(self, requested: str | None = None) -> str:
    """Resolve `requested` key/Gracenote ID to an active lineup key."""
    return self._cache.resolve_lineup_key(requested)

  def _bundle_to_snapshot(
    self, bundle_data: ExportBundleData
  ) -> LineupSnapshot:
    with self._stamp_lock:
      overlay_url = self._epg_overlay_url
    if not bundle_data.initialized:
      return LineupSnapshot(
        lineup_id=bundle_data.lineup_id,
        provider=bundle_data.provider,
        market=bundle_data.market,
        postal_prefix=bundle_data.postal_prefix,
        timezone=bundle_data.timezone,
        loaded_at=self._next_updated_at(),
        xmltv_url=bundle_data.xmltv_url or overlay_url,
      )

    normalized_cats = [
      GuideCategory(
        category_id=cat.category_id,
        category_name=cat.category_name,
        channel_count=cat.channel_count,
      )
      for cat in bundle_data.categories
      if not (
        bundle_data.all_category_id
        and cat.category_id == bundle_data.all_category_id
      )
    ]

    channels: list[WebChannel] = []
    channels_by_chno: dict[int, WebChannel] = {}
    channels_by_id: dict[str, WebChannel] = {}

    for rec in bundle_data.streams:
      logo_dark = rec.stream_icon_dark or rec.stream_icon
      logo_light = rec.stream_icon_light or logo_dark
      web_ch = WebChannel(
        chno=rec.num,
        sd_chno=rec.sd_chno,
        name=rec.name,
        callsign=rec.callsign,
        logo=logo_dark,
        logo_light=logo_light,
        category_id=rec.category_id,
        category_name=rec.category_name,
        language=rec.language or "en",
        quality_tier=rec.quality_tier,
        epg_channel_id=rec.epg_channel_id,
        stream_id=rec.upstream_stream_id or rec.stream_id,
        direct_source=rec.direct_source,
        fallback_sources=list(rec.fallback_sources),
        fallback_stream_ids=rec.fallback_stream_ids,
        epg_aliases=rec.epg_aliases,
        gracenote_station_id=rec.gracenote_station_id,
        channel_number=rec.channel_number,
        channel_id=rec.channel_id,
        is_duplicate=rec.is_duplicate,
      )
      channels.append(web_ch)
      channels_by_chno[rec.num] = web_ch
      existing = channels_by_id.get(web_ch.channel_id)
      if existing is None or (
        existing.is_duplicate and not web_ch.is_duplicate
      ):
        channels_by_id[web_ch.channel_id] = web_ch

    channels.sort(key=lambda c: dial_sort_key(c.chno, c.channel_number))
    missing_channels = [
      m for m in bundle_data.missing_channels if m.chno not in channels_by_chno
    ]

    snap = LineupSnapshot(
      lineup_id=bundle_data.lineup_id,
      provider=bundle_data.provider,
      market=bundle_data.market,
      postal_prefix=bundle_data.postal_prefix,
      timezone=bundle_data.timezone,
      loaded_at=self._next_updated_at(),
      xmltv_url=bundle_data.xmltv_url or overlay_url,
      categories=normalized_cats,
      channels=channels,
      missing_channels=missing_channels,
      channels_by_chno=channels_by_chno,
      channels_by_id=channels_by_id,
    )
    snap.build_epg_channel_lookup()
    snap.build_epg_candidate_chains()
    _ = snap.guide_fingerprint
    return snap

  def cached_snapshots(self) -> dict[str, LineupSnapshot] | None:
    """Return an instant copy of in-memory snapshots if populated."""
    return self._cache.cached_snapshots()

  def get_snapshot(
    self,
    *,
    lineup_key: str | None = None,
    force_reload: bool = False,
  ) -> LineupSnapshot:
    """Return `LineupSnapshot` for `lineup_key`, reloading on disk change."""
    return self._cache.get_snapshot(
      lineup_key=lineup_key, force_reload=force_reload
    )

  async def async_get_snapshot(
    self,
    *,
    lineup_key: str | None = None,
    force_reload: bool = False,
  ) -> LineupSnapshot:
    """Async-safe snapshot retrieval offloading disk reloads."""
    return await self._cache.async_get_snapshot(
      lineup_key=lineup_key, force_reload=force_reload
    )

  def get_all_snapshots(
    self, *, force_reload: bool = False
  ) -> dict[str, LineupSnapshot]:
    """Return snapshots for all active lineups keyed by lineup identifier."""
    return self._cache.get_all_snapshots(force_reload=force_reload)

  async def async_resolve_channel(
    self,
    raw_ref: str,
    *,
    lineup_key: str | None = None,
  ) -> WebChannel | None:
    """Resolve `raw_ref` in active lineup (ID then dial) before cross-lineup."""
    clean = raw_ref.strip()
    if not clean:
      return None
    active_snap = await self._cache.async_get_snapshot(lineup_key=lineup_key)
    hit = active_snap.channels_by_id.get(clean)
    if hit is not None:
      return hit
    if clean.isdigit():
      hit = active_snap.channels_by_chno.get(int(clean))
      if hit is not None:
        return hit
    if self._cache.multi_reader is not None:
      all_snaps = await asyncio.to_thread(self._cache.get_all_snapshots)
      for snap in all_snaps.values():
        hit = snap.channels_by_id.get(clean)
        if hit is not None:
          return hit
    return None

  def list_lineup_options(self) -> list[LineupOptionDict]:
    """Return serialized `LineupOptionDict` choices for UI & Account drawers."""
    out: list[LineupOptionDict] = []
    for spec, snap in self._cache.snapshot_pairs():
      label = spec.label.strip()
      if not label:
        label = (
          f"{snap.provider} — {snap.market}"
          if snap.market
          else (snap.provider or spec.key)
        )
      out.append(
        {
          "key": spec.key,
          "label": label,
          "lineup_id": snap.lineup_id or spec.lineup_id,
          "provider": snap.provider,
          "market": snap.market,
          "channel_count": sum(1 for c in snap.channels if not c.is_duplicate),
          "is_default": spec.is_default,
        }
      )
    return out

  async def async_list_lineup_options(self) -> list[LineupOptionDict]:
    """Async-safe wrapper around `list_lineup_options`."""
    return await asyncio.to_thread(self.list_lineup_options)

  def touch_epg_revision(self, *, xmltv_url: str = "") -> None:
    """Bump snapshot revision timestamps after a SQLite EPG commit."""
    cleaned_url = xmltv_url.strip()
    if cleaned_url:
      with self._stamp_lock:
        self._epg_overlay_url = cleaned_url
    next_ts = self._next_updated_at()

    def _bump(snap: LineupSnapshot) -> LineupSnapshot:
      if cleaned_url:
        return replace(snap, xmltv_url=cleaned_url, loaded_at=next_ts)
      return replace(snap, loaded_at=next_ts)

    if not self._cache.transform_cached_snapshots(_bump):
      self._cache.get_snapshot()
      self._cache.transform_cached_snapshots(_bump)

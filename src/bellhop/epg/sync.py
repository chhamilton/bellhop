"""Factory wiring `AppConfig` + `ExportBundleReader` into `EpgRefreshService`.

Used by both `bellhop.pipeline.runner` (`bellhop run`) and `bellhop.serve`
(`bellhop serve`) without pulling HTTP server modules into the pipeline.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from bellhop.common.dial import dial_sort_key, resolve_channel_id
from bellhop.common.export_bundle import (
  CachedBundleStore,
  ExportBundleData,
  ExportBundleReader,
  MultiExportBundleReader,
  build_epg_chains_from_pairs,
  build_epg_lookup_from_pairs,
)
from bellhop.common.http_utils import ClientSessionFactory
from bellhop.config import DEFAULT_SD_BASE_URL, AppConfig
from bellhop.epg.models import (
  DEFAULT_LINEUP_KEY,
  GuideStoreProto,
  _compute_raw_guide_fingerprint,
)
from bellhop.epg.refresh import (
  EpgRefreshConfig,
  EpgRefreshOutcomeCallback,
  EpgRefreshService,
)
from bellhop.epg.sd_epg import SchedulesDirectEpgConfig
from bellhop.epg.xmltv import build_passthrough_xmltv_url


@dataclass(slots=True)
class BundleGuideChannel:
  """Headless channel binding record read directly from `ExportBundleReader`."""

  chno: int
  sd_chno: int | None
  name: str
  callsign: str | None
  logo: str
  logo_light: str = ""
  language: str = ""
  epg_channel_id: str = ""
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


@dataclass(slots=True)
class BundleGuideSnapshot:
  """Headless lineup snapshot read directly from `ExportBundleReader`."""

  lineup_id: str = ""
  provider: str = "Bellhop"
  market: str = ""
  postal_prefix: str = ""
  xmltv_url: str = ""
  channels: list[BundleGuideChannel] = field(default_factory=list)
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
    if self._epg_lookup is None:
      self._epg_lookup = build_epg_lookup_from_pairs(
        (ch.epg_channel_id, ch.epg_aliases) for ch in self.channels
      )
    return self._epg_lookup

  def build_epg_candidate_chains(self) -> dict[str, tuple[str, ...]]:
    if self._epg_chains is None:
      self._epg_chains = build_epg_chains_from_pairs(
        (ch.epg_channel_id, ch.epg_aliases) for ch in self.channels
      )
    return self._epg_chains


class ExportBundleGuideStore:
  """Headless multi-lineup `GuideStoreProto` adapter over bundle readers."""

  def __init__(
    self,
    xtream_dir: Path | None = None,
    *,
    fallback_xmltv_url: str = "",
    bundle_reader: ExportBundleReader | None = None,
    multi_reader: MultiExportBundleReader | None = None,
  ) -> None:
    self._overlay_url = ""
    self._cache = CachedBundleStore[BundleGuideSnapshot](
      build_snapshot=self._bundle_to_snapshot,
      xtream_dir=xtream_dir,
      fallback_xmltv_url=fallback_xmltv_url,
      bundle_reader=bundle_reader,
      multi_reader=multi_reader,
    )

  @property
  def fallback_xmltv_url(self) -> str:
    return self._cache.fallback_xmltv_url

  @fallback_xmltv_url.setter
  def fallback_xmltv_url(self, value: str) -> None:
    self._cache.fallback_xmltv_url = value

  @staticmethod
  def bundle_to_snapshot(
    bundle: ExportBundleData, *, overlay_url: str = ""
  ) -> BundleGuideSnapshot:
    """Convert an `ExportBundleData` record into a `BundleGuideSnapshot`."""
    channels = [
      BundleGuideChannel(
        chno=rec.num,
        sd_chno=rec.sd_chno,
        name=rec.name,
        callsign=rec.callsign,
        logo=rec.stream_icon_dark or rec.stream_icon,
        logo_light=(
          rec.stream_icon_light or rec.stream_icon_dark or rec.stream_icon
        ),
        language=rec.language,
        epg_channel_id=rec.epg_channel_id,
        epg_aliases=rec.epg_aliases,
        gracenote_station_id=rec.gracenote_station_id,
        channel_number=rec.channel_number,
        channel_id=rec.channel_id,
        is_duplicate=rec.is_duplicate,
      )
      for rec in bundle.streams
    ]
    channels.sort(key=lambda c: dial_sort_key(c.chno, c.channel_number))
    snap = BundleGuideSnapshot(
      lineup_id=bundle.lineup_id,
      provider=bundle.provider,
      market=bundle.market,
      postal_prefix=bundle.postal_prefix,
      xmltv_url=bundle.xmltv_url or overlay_url,
      channels=channels,
    )
    snap.build_epg_channel_lookup()
    snap.build_epg_candidate_chains()
    _ = snap.guide_fingerprint
    return snap

  def _bundle_to_snapshot(
    self, bundle: ExportBundleData
  ) -> BundleGuideSnapshot:
    return self.bundle_to_snapshot(bundle, overlay_url=self._overlay_url)

  def cached_snapshots(self) -> dict[str, BundleGuideSnapshot] | None:
    """Return in-memory snapshots without triggering disk I/O."""
    return self._cache.cached_snapshots()

  def get_all_snapshots(
    self, *, force_reload: bool = False
  ) -> dict[str, BundleGuideSnapshot]:
    """Return all configured lineup snapshots keyed by lineup identifier."""
    return self._cache.get_all_snapshots(force_reload=force_reload)

  def get_snapshot(self, *, force_reload: bool = False) -> BundleGuideSnapshot:
    return self._cache.get_snapshot(force_reload=force_reload)

  def touch_epg_revision(self, *, xmltv_url: str = "") -> None:
    if xmltv_url:
      self._overlay_url = xmltv_url
      self._cache.transform_cached_snapshots(
        lambda snap: (
          snap if snap.xmltv_url else replace(snap, xmltv_url=xmltv_url)
        )
      )


class StaticGuideStore:
  """In-memory multi-lineup `GuideStoreProto` used for pre-flip EPG sync."""

  def __init__(
    self,
    snapshots: Mapping[str, BundleGuideSnapshot],
    *,
    default_key: str = DEFAULT_LINEUP_KEY,
    fallback_xmltv_url: str = "",
  ) -> None:
    self._snapshots: dict[str, BundleGuideSnapshot] = dict(snapshots)
    self._default_key = (
      default_key
      if default_key in self._snapshots
      else (
        next(iter(self._snapshots)) if self._snapshots else DEFAULT_LINEUP_KEY
      )
    )
    self.fallback_xmltv_url = fallback_xmltv_url.strip()

  def cached_snapshots(self) -> dict[str, BundleGuideSnapshot]:
    return dict(self._snapshots)

  def get_all_snapshots(
    self, *, force_reload: bool = False
  ) -> dict[str, BundleGuideSnapshot]:
    _ = force_reload
    return dict(self._snapshots)

  def get_snapshot(self, *, force_reload: bool = False) -> BundleGuideSnapshot:
    _ = force_reload
    if self._default_key in self._snapshots:
      return self._snapshots[self._default_key]
    if self._snapshots:
      return next(iter(self._snapshots.values()))
    return BundleGuideSnapshot(xmltv_url=self.fallback_xmltv_url)

  def touch_epg_revision(self, *, xmltv_url: str = "") -> None:
    cleaned = xmltv_url.strip()
    if cleaned:
      self.fallback_xmltv_url = cleaned
      self._snapshots = {
        key: (snap if snap.xmltv_url else replace(snap, xmltv_url=cleaned))
        for key, snap in self._snapshots.items()
      }


def build_static_guide_store_from_bundles(
  bundles: Mapping[str, Mapping[str, Any]],
  *,
  default_key: str = DEFAULT_LINEUP_KEY,
  fallback_xmltv_url: str = "",
) -> StaticGuideStore:
  """Build a `StaticGuideStore` directly from staged in-memory bundle dicts."""
  snaps = {
    key: ExportBundleGuideStore.bundle_to_snapshot(
      ExportBundleReader.parse_bundle_dict(
        raw_bundle, fallback_xmltv_url=fallback_xmltv_url
      ),
      overlay_url=fallback_xmltv_url,
    )
    for key, raw_bundle in bundles.items()
  }
  return StaticGuideStore(
    snaps, default_key=default_key, fallback_xmltv_url=fallback_xmltv_url
  )


def build_epg_refresher_from_config(
  config: AppConfig,
  store: GuideStoreProto | None = None,
  *,
  session_factory: ClientSessionFactory | None = None,
  enabled: bool = True,
  sd_base_url: str = DEFAULT_SD_BASE_URL,
  xmltv_url_provider: Callable[[], str] | None = None,
  on_refresh_outcome: EpgRefreshOutcomeCallback | None = None,
) -> EpgRefreshService:
  """Construct an `EpgRefreshService` wired to `config`'s SD-JSON & XMLTV.

  Args:
    config: Loaded application configuration.
    store: Optional guide store (defaults to `ExportBundleGuideStore`).
    session_factory: Optional `aiohttp.ClientSession` factory override.
    enabled: Whether background refresh timers are enabled on startup.
    sd_base_url: Schedules Direct API base URL (overridable in tests).
    xmltv_url_provider: Optional callable resolving live XMLTV URLs dynamically.
    on_refresh_outcome: Optional async callback receiving refresh outcomes.

  Returns:
    Configured `EpgRefreshService` backed by `cache/epg.sqlite3`.
  """
  xmltv_override = (
    config.resolve_path(config.epg.xmltv_file)
    if config.epg.xmltv_file is not None
    else None
  )
  cache_dir = config.resolve_path(config.cache_dir)
  epg_db_file = cache_dir / "epg.sqlite3"
  fallback_xmltv_url = build_passthrough_xmltv_url(config, redact_secret=False)
  if store is None:
    multi_reader = MultiExportBundleReader(
      config.lineup_bundle_specs(),
      fallback_xmltv_url=fallback_xmltv_url,
      default_xtream_dir=config.resolve_path(config.output.xtream_dir),
    )
    store = ExportBundleGuideStore(
      fallback_xmltv_url=fallback_xmltv_url,
      multi_reader=multi_reader,
    )

  preferred_ids = tuple(
    dict.fromkeys(
      lid.strip()
      for lid in (
        *(lu.lineup_id for lu in config.lineups.values()),
        config.lineup.lineup_id,
      )
      if lid.strip()
    )
  )
  postal_codes = tuple(
    dict.fromkeys(
      pc.strip()
      for pc in (
        *(lu.postal_code for lu in config.lineups.values()),
        config.lineup.postal_code,
      )
      if pc.strip()
    )
  )
  sd_raw = next(
    (
      lu.schedules_direct
      for lu in (config.lineup, *config.lineups.values())
      if lu.schedules_direct.username.strip()
    ),
    config.lineup.schedules_direct,
  )
  sd_auto_add = any(
    lu.schedules_direct.auto_add_lineup for lu in config.lineups.values()
  )
  sd_epg_cfg = SchedulesDirectEpgConfig(
    username=sd_raw.username,
    password=sd_raw.password,
    base_url=sd_base_url,
    auto_add_lineup=sd_auto_add,
    preferred_lineup_id=config.lineup.lineup_id,
    preferred_lineup_ids=preferred_ids,
    postal_code=config.lineup.postal_code,
    postal_codes=postal_codes,
    timeout_sec=config.xtream.request_timeout_sec,
    token_cache_file=cache_dir / "sd_token.json",
  )
  return EpgRefreshService(
    store,
    EpgRefreshConfig(
      enabled=enabled,
      refresh_hours=config.epg.refresh_hours,
      request_timeout_sec=config.xtream.request_timeout_sec,
      xmltv_url=fallback_xmltv_url,
      xmltv_url_provider=xmltv_url_provider,
      xmltv_file=xmltv_override,
      cache_file=epg_db_file,
      sd_epg=sd_epg_cfg,
    ),
    session_factory=session_factory,
    on_refresh_outcome=on_refresh_outcome,
  )

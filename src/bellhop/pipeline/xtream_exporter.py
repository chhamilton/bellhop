"""Phase (5): Export the mapped lineup as Xtream Codes JSON artifacts.

Exported Directory Layout (`output/xtream/<key>/`)
--------------------------------------------------
1. `get_live_categories.json` (`list[ExportedCategoryDict]`):
   ```json
   [
     { "category_id": "1", "category_name": "All", "parent_id": 0 },
     { "category_id": "2", "category_name": "French - Sports", "parent_id": 0 }
   ]
   ```
2. `get_live_streams.json` (`list[ExportedLiveStream]`):
   ```json
   [
     {
       "num": 1108,
       "name": "RDS HD",
       "stream_type": "live",
       "stream_id": 1108,
       "stream_icon": "https://.../rds-ca.png",
       "epg_channel_id": "sd.58592",
       "added": "1763510400",
       "is_adult": 0,
       "category_id": "2",
       "category_ids": [1, 2],
       "category_name": "French - Sports",
       "custom_sid": "1108",
       "tv_archive": 0,
       "direct_source": "",
       "tv_archive_duration": 0,
       "callsign": "RDSHD",
       "guide": {
         "lineup_id": "CAN-0000001-X",
         "provider": "Sample Fiber TV",
         "market": "Sample Market",
         "postal_prefix": "",
         "chno": 1108,
         "hd_chno": 1108,
         "sd_chno": null,
         "official_name": "RDS HD",
         "callsign": "RDSHD",
         "official_logo": "https://.../rds-ca.png",
         "group_title": "French - Sports",
         "language": "fr",
         "epg_channel_id": "sd.58592",
         "official_tvg_id": "RDS.ca",
         "upstream_epg_channel_id": "RDS.ca",
         "upstream_stream_id": 410108,
         "gracenote_station_id": "58592",
         "is_duplicate": false,
         "canonical_chno": 1108,
         "quality_tier": "fhd",
         "fallback_sources": []
       }
     }
   ]
   ```
3. `bellhop_xtream_playlist.json` (`XtreamExportBundle`):
   Unified bundle containing `user_info`, `server_info` (with passthrough
   `xmltv_url`), `lineup_info`, `categories`, `live_categories`, `live_streams`,
   `available_channels`, and `epg_guide` (`mode: "passthrough"`, `verification`,
   `channels`).
"""

from __future__ import annotations

import contextlib
import os
import time
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypedDict
from urllib.parse import ParseResult, urlparse

import aiohttp

from bellhop.common.accounts import UserAccount, normalize_upstream_base_url
from bellhop.common.dial import default_channel_number, dial_sort_key
from bellhop.common.export_bundle import (
  ExportMissingChannelRecord,
  assign_unique_slot_epg_ids,
  resolve_preferred_epg_base_id,
)
from bellhop.common.file_utils import (
  ensure_private_dir,
  stage_private_json,
  write_private_json,
)
from bellhop.config import AppConfig
from bellhop.epg.xmltv import (
  EpgVerificationResult,
  build_passthrough_xmltv_url,
  verify_epg_endpoint,
)
from bellhop.pipeline.lineup_loader import CableLineup
from bellhop.pipeline.models import (
  LineupChannel,
  MappedChannel,
  XtreamAccountInfo,
)
from bellhop.pipeline.playlist import (
  resolve_playback_url,
  resolve_stream_url,
)
from bellhop.pipeline.semantic_grouping import resolve_emitted_groups_and_dedup

ALL_CATEGORY_ID = "1"
ALL_CATEGORY_INT = 1
ALL_CATEGORY_NAME = "All"


class ExportedCategoryDict(TypedDict):
  """Xtream `get_live_categories` JSON entry."""

  category_id: str
  category_name: str
  parent_id: int


@dataclass(slots=True)
class ExportedCategory:
  """Lineup category exported for Xtream Codes `get_live_categories`."""

  category_id: str
  category_name: str
  parent_id: int = 0

  def to_dict(self) -> ExportedCategoryDict:
    return {
      "category_id": self.category_id,
      "category_name": self.category_name,
      "parent_id": self.parent_id,
    }


@dataclass(slots=True)
class ExportedStreamGuideMeta:
  """Enriched cable-lineup metadata under `guide` on exported streams."""

  lineup_id: str
  provider: str
  market: str
  postal_prefix: str
  chno: int
  channel_number: str
  hd_chno: int
  sd_chno: int | None
  official_name: str
  callsign: str | None
  official_logo: str
  group_title: str
  language: str
  epg_channel_id: str
  official_tvg_id: str | None
  gracenote_station_id: str | None
  quality_tier: str
  upstream_epg_channel_id: str | None = None
  channel_id: str = ""
  official_logo_dark: str = ""
  official_logo_light: str = ""
  upstream_stream_id: int = 0
  is_duplicate: bool = False
  canonical_chno: int = 0
  fallback_sources: list[str] = field(default_factory=list)
  fallback_stream_ids: list[int] = field(default_factory=list)

  def to_dict(self) -> dict[str, Any]:
    return asdict(self)


@dataclass(slots=True)
class ExportedLiveStream:
  """Single dial slot entry written to `get_live_streams.json`."""

  num: int
  name: str
  stream_id: int
  stream_icon: str
  epg_channel_id: str
  added: str
  category_id: str
  category_ids: list[int]
  category_name: str
  custom_sid: str
  tv_archive: int
  direct_source: str
  callsign: str | None
  guide: ExportedStreamGuideMeta
  channel_id: str = ""
  stream_type: str = "live"
  is_adult: int = 0
  tv_archive_duration: int = 0

  def to_dict(self) -> dict[str, Any]:
    return {
      "channel_id": self.channel_id,
      "num": self.num,
      "name": self.name,
      "stream_type": self.stream_type,
      "stream_id": self.stream_id,
      "stream_icon": self.stream_icon,
      "epg_channel_id": self.epg_channel_id,
      "added": self.added,
      "is_adult": self.is_adult,
      "category_id": self.category_id,
      "category_ids": list(self.category_ids),
      "category_name": self.category_name,
      "custom_sid": self.custom_sid,
      "tv_archive": self.tv_archive,
      "direct_source": self.direct_source,
      "tv_archive_duration": self.tv_archive_duration,
      "callsign": self.callsign,
      "guide": self.guide.to_dict(),
    }


@dataclass(slots=True)
class ExportedChannelGuideBinding:
  """Canonical EPG channel entry stored in `epg_guide.channels`."""

  epg_channel_id: str
  chno: int
  chnos: list[int]
  name: str
  callsign: str | None
  icon: str
  group: str
  language: str
  gracenote_station_id: str | None

  def register_dial_position(
    self,
    chno: int,
    *,
    is_primary_hd: bool,
    display_name: str,
  ) -> None:
    if chno not in self.chnos:
      self.chnos.append(chno)
    if is_primary_hd:
      self.chno = chno
      self.name = display_name

  def to_dict(self) -> dict[str, Any]:
    return asdict(self)


@dataclass(slots=True)
class XtreamExportBundle:
  """Structured representation of `bellhop_xtream_playlist.json`."""

  user_info: dict[str, Any]
  server_info: dict[str, Any]
  lineup_info: dict[str, Any]
  categories: list[ExportedCategory]
  streams: list[ExportedLiveStream]
  epg_xmltv_url: str
  epg_verification: EpgVerificationResult | None
  channel_guides: dict[str, ExportedChannelGuideBinding]
  missing_channels: list[ExportMissingChannelRecord] = field(
    default_factory=list
  )

  def to_export_tuple(
    self,
  ) -> tuple[dict[str, Any], list[ExportedCategoryDict], list[dict[str, Any]]]:
    cat_dicts = [c.to_dict() for c in self.categories]
    stream_dicts = [s.to_dict() for s in self.streams]
    available_channels = {str(s["num"]): s for s in stream_dicts}
    epg_guide_block: dict[str, Any] = {
      "mode": "passthrough",
      "xmltv_url": self.epg_xmltv_url,
      "verified": bool(self.epg_verification.verified)
      if self.epg_verification
      else None,
      "verification": self.epg_verification.to_dict()
      if self.epg_verification
      else None,
      "channels": {cid: g.to_dict() for cid, g in self.channel_guides.items()},
    }
    bundle_dict: dict[str, Any] = {
      "user_info": self.user_info,
      "server_info": self.server_info,
      "lineup_info": self.lineup_info,
      "categories": {"live": cat_dicts},
      "live_categories": cat_dicts,
      "live_streams": stream_dicts,
      "available_channels": available_channels,
      "epg_guide": epg_guide_block,
      "missing_channels": [m.to_dict() for m in self.missing_channels],
    }
    return bundle_dict, cat_dicts, stream_dicts


@dataclass(slots=True)
class XtreamExportResult:
  """Paths and statistics produced by Phase (5) Xtream JSON playlist export."""

  bundle_path: Path
  live_streams_path: Path
  live_categories_path: Path
  emitted_streams: int
  emitted_categories: int
  channels_with_official_logo: int
  channels_with_guide_id: int
  xmltv_url: str = ""
  xmltv_url_redacted: str = ""
  epg_verification: EpgVerificationResult | None = None

  @property
  def epg_verified(self) -> bool:
    return bool(self.epg_verification and self.epg_verification.verified)


def _resolve_canonical_epg_id(
  mapped: MappedChannel, *, chno: int | None = None
) -> str:
  """Choose canonical EPG channel ID for Xtream JSON passthrough."""
  ch = mapped.channel
  return resolve_preferred_epg_base_id(
    chno=chno if chno is not None else ch.chno,
    gracenote_station_id=ch.gracenote_station_id,
    official_tvg_id=ch.tvg_id or "",
  )


def _collect_fallback_candidates(
  mapped: MappedChannel,
  *,
  active_stream_id: int,
  playback_url: str,
  config: AppConfig,
  account: UserAccount | None,
) -> tuple[list[str], list[int]]:
  fallback_sources: list[str] = []
  fallback_stream_ids: list[int] = []
  use_server_url = bool(config.xtream.server_url)
  for alt_cand in mapped.candidates:
    alt_id = alt_cand.stream.stream_id
    if (
      alt_id
      and alt_id != active_stream_id
      and alt_id not in fallback_stream_ids
    ):
      fallback_stream_ids.append(alt_id)
    alt_url = (
      alt_cand.stream.direct_source
      if use_server_url
      else resolve_stream_url(alt_cand.stream, config, account=account)
    )
    if alt_url and alt_url != playback_url and alt_url not in fallback_sources:
      fallback_sources.append(alt_url)
  return fallback_sources, fallback_stream_ids


def _build_bundle_info_blocks(
  lineup: CableLineup,
  *,
  account: XtreamAccountInfo | None,
  pipe_acct: UserAccount | None,
  parsed_url: ParseResult,
  now_epoch: int,
  now_iso: str,
  upstream_xmltv_url: str,
  distinct_count: int,
  stream_count: int,
  category_count: int,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
  acc = account or XtreamAccountInfo(
    username=(pipe_acct.upstream_username if pipe_acct else "bellhop_user"),
    status="Active",
  )
  user_info: dict[str, Any] = {
    "username": acc.username,
    "message": f"{lineup.provider} ({lineup.market}) [{lineup.lineup_id}]",
    "auth": 1,
    "status": acc.status,
    "exp_date": acc.exp_date,
    "is_trial": "1" if acc.is_trial else "0",
    "active_cons": str(acc.active_connections),
    "created_at": str(now_epoch),
    "max_connections": str(acc.max_connections),
    "allowed_output_formats": list(acc.allowed_output_formats),
  }
  exported_timezone = (
    acc.timezone or os.environ.get("TZ") or "UTC"
  ).strip() or "UTC"
  server_info: dict[str, Any] = {
    "url": parsed_url.hostname or "localhost",
    "port": str(
      parsed_url.port
      or acc.server_port
      or (443 if parsed_url.scheme == "https" else 80)
    ),
    "https_port": "443",
    "server_protocol": parsed_url.scheme or acc.server_protocol or "http",
    "timezone": exported_timezone,
    "timestamp_now": now_epoch,
    "time_now": now_iso,
    "process": True,
    "xmltv_url": upstream_xmltv_url,
  }
  lineup_info: dict[str, Any] = {
    "lineup_id": lineup.lineup_id,
    "provider": lineup.provider,
    "market": lineup.market,
    "postal_prefix": lineup.postal_prefix,
    "all_category_id": ALL_CATEGORY_ID,
    "distinct_channels": distinct_count,
    "emitted_channels": stream_count,
    "emitted_categories": category_count,
  }
  return user_info, server_info, lineup_info


def _classify_missing_mapping(
  mapped: MappedChannel,
  *,
  dropped_station_ids: AbstractSet[str],
  failed_reasons: Mapping[str, str],
) -> tuple[str, str]:
  ch = mapped.channel
  if mapped.candidates:
    detail = failed_reasons.get(ch.channel_id, "").strip()
    reason = (
      f"Stream validation failed: {detail}"
      if detail
      else "Candidate stream(s) failed validation"
    )
    return "failed_validation", reason
  gn_sid = (ch.gracenote_station_id or "").strip()
  if gn_sid and gn_sid in dropped_station_ids:
    return "dropped", "Dropped by lineup filter or override"
  if ch.tvg_id:
    return (
      "no_stream",
      f"No matching stream in provider catalog ({ch.tvg_id})",
    )
  return "unmatched", "No match in iptv-org database"


def _collect_missing_channels(
  mappings: Sequence[MappedChannel],
  active_chnos: AbstractSet[int],
  *,
  excluded_channels: Sequence[tuple[LineupChannel, str]] = (),
  dropped_station_ids: AbstractSet[str] = frozenset(),
  failed_reasons: Mapping[str, str] | None = None,
) -> list[ExportMissingChannelRecord]:
  reasons_map = failed_reasons or {}
  out: list[ExportMissingChannelRecord] = []
  seen_chnos: set[int] = set()

  def _append_missing(ch: LineupChannel, status: str, reason: str) -> None:
    if ch.chno in active_chnos or ch.chno in seen_chnos:
      return
    seen_chnos.add(ch.chno)
    out.append(
      ExportMissingChannelRecord(
        chno=ch.chno,
        channel_number=ch.channel_number or default_channel_number(ch.chno),
        name=ch.name,
        callsign=ch.callsign,
        status=status,
        reason=reason,
        channel_id=ch.channel_id,
      )
    )

  for mapped in mappings:
    if mapped.selected is not None:
      continue
    status, reason = _classify_missing_mapping(
      mapped,
      dropped_station_ids=dropped_station_ids,
      failed_reasons=reasons_map,
    )
    _append_missing(mapped.channel, status, reason)
  for ch, excl_reason in excluded_channels:
    _append_missing(
      ch, "excluded", excl_reason or "Excluded by lineup configuration"
    )
  out.sort(key=lambda item: dial_sort_key(item.chno, item.channel_number))
  return out


def build_xtream_export_bundle(
  lineup: CableLineup,
  mappings: list[MappedChannel],
  config: AppConfig,
  *,
  account: XtreamAccountInfo | None = None,
  epg_verification: EpgVerificationResult | None = None,
  excluded_channels: Sequence[tuple[LineupChannel, str]] = (),
  dropped_station_ids: AbstractSet[str] = frozenset(),
  failed_reasons: Mapping[str, str] | None = None,
) -> XtreamExportBundle:
  """Build a typed `XtreamExportBundle` from mapped channels and lineup."""
  now_epoch = int(time.time())
  now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

  active_mappings = sorted(
    (m for m in mappings if m.selected is not None),
    key=lambda m: dial_sort_key(m.channel.chno, m.channel.channel_number),
  )
  plan = resolve_emitted_groups_and_dedup(active_mappings)

  categories: list[ExportedCategory] = [
    ExportedCategory(
      category_id=ALL_CATEGORY_ID,
      category_name=ALL_CATEGORY_NAME,
      parent_id=0,
    )
  ]
  category_id_by_group: dict[str, str] = {ALL_CATEGORY_NAME: ALL_CATEGORY_ID}
  for grp in plan.semantic_categories:
    if grp not in category_id_by_group:
      cat_id = str(len(categories) + 1)
      category_id_by_group[grp] = cat_id
      categories.append(
        ExportedCategory(category_id=cat_id, category_name=grp, parent_id=0)
      )

  xt = config.xtream
  pipe_acct = config.pipeline_account
  base_url = (
    normalize_upstream_base_url(xt.server_url)
    if xt.server_url
    else "http://localhost"
  )
  parsed_url = urlparse(base_url)
  upstream_xmltv_url = ""

  distinct_winners = [
    m for m in active_mappings if not plan.is_duplicate_by_chno[m.channel.chno]
  ]
  unique_epg_by_chno = assign_unique_slot_epg_ids(
    [
      (
        winner.channel.chno,
        None,
        _resolve_canonical_epg_id(winner, chno=winner.channel.chno),
      )
      for winner in distinct_winners
    ]
  )

  streams: list[ExportedLiveStream] = []
  channel_guides: dict[str, ExportedChannelGuideBinding] = {}

  for mapped in active_mappings:
    assert mapped.selected is not None
    ch = mapped.channel
    cand = mapped.selected
    stream = cand.stream
    canon = plan.canonical_by_chno[ch.chno]
    canon_ch = canon.channel
    is_dup = plan.is_duplicate_by_chno[ch.chno]

    sem_label = plan.semantic_group_by_chno[ch.chno]
    sem_cat_id = category_id_by_group[sem_label]
    sem_cat_int = int(sem_cat_id)
    if is_dup:
      cat_id = ALL_CATEGORY_ID
      cat_ids = [ALL_CATEGORY_INT]
    else:
      cat_id = sem_cat_id
      cat_ids = (
        [ALL_CATEGORY_INT]
        if sem_cat_int == ALL_CATEGORY_INT
        else [ALL_CATEGORY_INT, sem_cat_int]
      )

    ch_label = ch.channel_number or default_channel_number(ch.chno)
    official_logo = ch.logo or canon_ch.logo or ""
    official_logo_light = ch.logo_light or canon_ch.logo_light or official_logo
    canonical_epg_id = unique_epg_by_chno.get(
      canon_ch.chno, _resolve_canonical_epg_id(canon, chno=canon_ch.chno)
    )
    playback_url = (
      stream.direct_source
      if xt.server_url
      else resolve_playback_url(mapped, config, account=pipe_acct)
    )
    fallback_sources, fallback_stream_ids = _collect_fallback_candidates(
      mapped,
      active_stream_id=stream.stream_id,
      playback_url=playback_url,
      config=config,
      account=pipe_acct,
    )

    guide_meta = ExportedStreamGuideMeta(
      lineup_id=lineup.lineup_id,
      provider=lineup.provider,
      market=lineup.market,
      postal_prefix=lineup.postal_prefix,
      chno=ch.chno,
      channel_number=ch_label,
      hd_chno=canon_ch.chno,
      sd_chno=None,
      official_name=ch.name,
      callsign=ch.callsign,
      official_logo=official_logo,
      group_title=sem_label,
      language=canon_ch.language or ch.language,
      epg_channel_id=canonical_epg_id,
      official_tvg_id=canon_ch.tvg_id or ch.tvg_id,
      upstream_epg_channel_id=(
        (stream.epg_channel_id or None) if not cand.is_fallback else None
      ),
      gracenote_station_id=(
        canon_ch.gracenote_station_id or ch.gracenote_station_id
      ),
      quality_tier=cand.quality_tier,
      channel_id=canon_ch.channel_id,
      official_logo_dark=official_logo,
      official_logo_light=official_logo_light,
      upstream_stream_id=stream.stream_id,
      is_duplicate=is_dup,
      canonical_chno=canon_ch.chno,
      fallback_sources=fallback_sources,
      fallback_stream_ids=fallback_stream_ids,
    )

    streams.append(
      ExportedLiveStream(
        num=ch.chno,
        name=ch.name,
        stream_id=ch.chno,
        stream_icon=official_logo,
        epg_channel_id=canonical_epg_id,
        added=str(now_epoch),
        category_id=cat_id,
        category_ids=cat_ids,
        category_name=sem_label,
        custom_sid=ch_label,
        tv_archive=1 if stream.tv_archive else 0,
        direct_source=playback_url,
        callsign=ch.callsign,
        guide=guide_meta,
        channel_id=canon_ch.channel_id,
      )
    )

    existing_guide = channel_guides.get(canonical_epg_id)
    if existing_guide is None:
      channel_guides[canonical_epg_id] = ExportedChannelGuideBinding(
        epg_channel_id=canonical_epg_id,
        chno=canon_ch.chno,
        chnos=[ch.chno],
        name=canon_ch.name,
        callsign=canon_ch.callsign,
        icon=canon_ch.logo or official_logo,
        group=sem_label,
        language=canon_ch.language or ch.language,
        gracenote_station_id=(
          canon_ch.gracenote_station_id or ch.gracenote_station_id
        ),
      )
    else:
      existing_guide.register_dial_position(
        ch.chno,
        is_primary_hd=(ch.chno == canon_ch.chno),
        display_name=ch.name,
      )

  user_info, server_info, lineup_info = _build_bundle_info_blocks(
    lineup,
    account=account,
    pipe_acct=pipe_acct,
    parsed_url=parsed_url,
    now_epoch=now_epoch,
    now_iso=now_iso,
    upstream_xmltv_url=upstream_xmltv_url,
    distinct_count=len(distinct_winners),
    stream_count=len(streams),
    category_count=len(categories),
  )

  active_chnos = {s.num for s in streams}
  missing_channels = _collect_missing_channels(
    mappings,
    active_chnos,
    excluded_channels=excluded_channels,
    dropped_station_ids=dropped_station_ids,
    failed_reasons=failed_reasons,
  )

  return XtreamExportBundle(
    user_info=user_info,
    server_info=server_info,
    lineup_info=lineup_info,
    categories=categories,
    streams=streams,
    epg_xmltv_url=upstream_xmltv_url,
    epg_verification=epg_verification,
    channel_guides=channel_guides,
    missing_channels=missing_channels,
  )


@dataclass(slots=True)
class StagedXtreamExport:
  """Pre-built Xtream JSON export awaiting an atomic bundle replace."""

  bundle_path: Path
  staged_bundle_path: Path
  bundle_dict: dict[str, Any]
  result: XtreamExportResult
  _committed: bool = False

  def commit(self) -> None:
    """Atomically replace `bellhop_xtream_playlist.json` from staged file."""
    if self._committed:
      return
    os.replace(self.staged_bundle_path, self.bundle_path)
    self._committed = True

  def cleanup(self) -> None:
    """Remove any uncommitted staged temporary bundle file."""
    if self._committed:
      return
    with contextlib.suppress(OSError):
      self.staged_bundle_path.unlink(missing_ok=True)


async def stage_xtream_playlist_and_guide(
  lineup: CableLineup,
  mappings: list[MappedChannel],
  config: AppConfig,
  *,
  account: XtreamAccountInfo | None = None,
  output_dir: Path | None = None,
  verify_epg: bool | None = None,
  client: aiohttp.ClientSession | None = None,
  excluded_channels: Sequence[tuple[LineupChannel, str]] = (),
  dropped_station_ids: AbstractSet[str] = frozenset(),
  failed_reasons: Mapping[str, str] | None = None,
) -> StagedXtreamExport:
  """Write live streams/categories and stage `bellhop_xtream_playlist.json`."""
  dest_dir = config.resolve_path(output_dir or config.output.xtream_dir)
  ensure_private_dir(dest_dir)

  should_verify = config.epg.verify if verify_epg is None else verify_epg
  if should_verify:
    epg_ver = await verify_epg_endpoint(config, client=client)
  else:
    epg_ver = EpgVerificationResult(
      url=build_passthrough_xmltv_url(config, redact_secret=False),
      url_redacted=build_passthrough_xmltv_url(config, redact_secret=True),
      verified=False,
      skipped=True,
    )

  bundle_dict, live_categories, live_streams = build_xtream_export_bundle(
    lineup,
    mappings,
    config,
    account=account,
    epg_verification=epg_ver,
    excluded_channels=excluded_channels,
    dropped_station_ids=dropped_station_ids,
    failed_reasons=failed_reasons,
  ).to_export_tuple()

  bundle_path = dest_dir / "bellhop_xtream_playlist.json"
  streams_path = dest_dir / "get_live_streams.json"
  cats_path = dest_dir / "get_live_categories.json"

  # Commit auxiliary feeds first, leaving `bellhop_xtream_playlist.json` staged
  # so `os.replace` flips the bundle atomically after pre-flip EPG sync.
  write_private_json(streams_path, live_streams, trailing_newline=True)
  write_private_json(cats_path, live_categories, trailing_newline=True)
  staged_bundle = stage_private_json(
    bundle_path, bundle_dict, trailing_newline=True
  )

  official_logo_count = sum(
    1 for m in mappings if m.selected is not None and bool(m.channel.logo)
  )
  guide_id_count = sum(
    1 for item in live_streams if bool(item.get("epg_channel_id"))
  )

  result = XtreamExportResult(
    bundle_path=bundle_path,
    live_streams_path=streams_path,
    live_categories_path=cats_path,
    emitted_streams=len(live_streams),
    emitted_categories=len(live_categories),
    channels_with_official_logo=official_logo_count,
    channels_with_guide_id=guide_id_count,
    xmltv_url=build_passthrough_xmltv_url(config, redact_secret=False),
    xmltv_url_redacted=build_passthrough_xmltv_url(config, redact_secret=True),
    epg_verification=epg_ver,
  )
  return StagedXtreamExport(
    bundle_path=bundle_path,
    staged_bundle_path=staged_bundle,
    bundle_dict=bundle_dict,
    result=result,
  )


async def export_xtream_playlist_and_guide(
  lineup: CableLineup,
  mappings: list[MappedChannel],
  config: AppConfig,
  *,
  account: XtreamAccountInfo | None = None,
  output_dir: Path | None = None,
  verify_epg: bool | None = None,
  client: aiohttp.ClientSession | None = None,
  excluded_channels: Sequence[tuple[LineupChannel, str]] = (),
  dropped_station_ids: AbstractSet[str] = frozenset(),
  failed_reasons: Mapping[str, str] | None = None,
) -> XtreamExportResult:
  """Phase (5): Verify XMLTV passthrough and export Xtream JSON feeds."""
  staged = await stage_xtream_playlist_and_guide(
    lineup,
    mappings,
    config,
    account=account,
    output_dir=output_dir,
    verify_epg=verify_epg,
    client=client,
    excluded_channels=excluded_channels,
    dropped_station_ids=dropped_station_ids,
    failed_reasons=failed_reasons,
  )
  try:
    staged.commit()
  except BaseException:
    staged.cleanup()
    raise
  return staged.result

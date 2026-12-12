"""Core typed domain models and candidate helpers for the logo cache."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any, Literal, Protocol, TypeVar

from bellhop.common.accounts import (
  VALID_LOGO_THEMES as VALID_LOGO_THEMES,
)
from bellhop.common.accounts import (
  LogoTheme as LogoTheme,
)
from bellhop.common.accounts import (
  effective_logo_theme as effective_logo_theme,
)
from bellhop.common.text_utils import safe_float, safe_int

LogoSource = Literal["sd", "iptv_org", "upstream"]
BgMatteKind = Literal["none", "white", "dark", "badge"]
AssetStatus = Literal["ok", "error"]

LOGO_ROUTE_PREFIX = "/logos/"
ASSET_FILENAME_RE = re.compile(r"^[0-9a-f]{16}\.png$")
MAX_UPSTREAM_ICON_STATION_REUSE = 2

_SOURCE_RANK: dict[LogoSource, int] = {"sd": 2, "iptv_org": 1, "upstream": 0}
_FORMAT_RANK: dict[str, int] = {
  "PNG": 4,
  "WEBP": 3,
  "JPEG": 2,
  "JPG": 2,
  "SVG": 1,
}
_MONOCHROME_TAGS = frozenset({"white", "black", "dark", "gray", "monochrome"})
_BG_MATTE_MAP: dict[str, BgMatteKind] = {
  "none": "none",
  "white": "white",
  "dark": "dark",
  "badge": "badge",
}
_SD_CAT_ORDER: dict[str, int] = {
  "dark": 3,
  "light": 2,
  "gray": 1,
  "white": 0,
}


def resolve_logo_url(path_or_url: str, base_url: str = "") -> str:
  """Prefix relative `/logos/<hash>.png` paths with `base_url` when set."""
  cleaned = path_or_url.strip()
  if cleaned.startswith(LOGO_ROUTE_PREFIX) and base_url:
    return f"{base_url.rstrip('/')}{cleaned}"
  return cleaned


def _infer_url_format(url: str, raw_fmt: str = "") -> str:
  fmt = raw_fmt.strip().upper()
  if fmt:
    return fmt
  low_path = url.split("?", 1)[0].lower()
  for ext, norm in (
    (".png", "PNG"),
    (".webp", "WEBP"),
    (".jpg", "JPEG"),
    (".jpeg", "JPEG"),
    (".svg", "SVG"),
  ):
    if low_path.endswith(ext):
      return norm
  return ""


class IptvLogoProto(Protocol):
  """Structural protocol for `iptv-org` logo rows without pipeline imports."""

  @property
  def url(self) -> str: ...

  @property
  def fmt(self) -> str: ...

  @property
  def width(self) -> int: ...

  @property
  def height(self) -> int: ...

  @property
  def feed(self) -> str | None: ...

  @property
  def in_use(self) -> bool: ...

  @property
  def tags(self) -> tuple[str, ...]: ...


@dataclass(frozen=True, slots=True)
class LogoCandidate:
  """Normalized candidate logo URL paired with source metadata."""

  url: str
  source: LogoSource
  fmt_hint: str = ""
  width_hint: int = 0
  height_hint: int = 0
  feed_exact: bool = False
  in_use: bool = True
  is_monochrome_hint: bool = False
  sd_category: str = ""


@dataclass(frozen=True, slots=True)
class LogoMetrics:
  """Pixel-inspected characteristics of a normalized RGBA logo PNG."""

  width: int
  height: int
  trim_width: int
  trim_height: int
  has_alpha: bool
  border_transparent_ratio: float
  bg_matte: BgMatteKind
  mean_luminance: float
  mean_saturation: float
  dark_ink_ratio: float
  light_ink_ratio: float
  chromatic_ratio: float
  is_monochrome: bool
  from_svg: bool = False

  def to_dict(self) -> dict[str, Any]:
    return asdict(self)

  @classmethod
  def from_dict(cls, raw: Mapping[str, Any]) -> LogoMetrics:
    bg_matte = _BG_MATTE_MAP.get(str(raw.get("bg_matte") or "badge"), "badge")
    return cls(
      width=max(1, safe_int(raw.get("width"), 1)),
      height=max(1, safe_int(raw.get("height"), 1)),
      trim_width=max(1, safe_int(raw.get("trim_width"), 1)),
      trim_height=max(1, safe_int(raw.get("trim_height"), 1)),
      has_alpha=bool(raw.get("has_alpha", False)),
      border_transparent_ratio=safe_float(raw.get("border_transparent_ratio")),
      bg_matte=bg_matte,
      mean_luminance=safe_float(raw.get("mean_luminance")),
      mean_saturation=safe_float(raw.get("mean_saturation")),
      dark_ink_ratio=safe_float(raw.get("dark_ink_ratio")),
      light_ink_ratio=safe_float(raw.get("light_ink_ratio")),
      chromatic_ratio=safe_float(raw.get("chromatic_ratio")),
      is_monochrome=bool(raw.get("is_monochrome", False)),
      from_svg=bool(raw.get("from_svg", False)),
    )


@dataclass(frozen=True, slots=True)
class CachedAssetEntry:
  """Persisted fetch & inspection status for a single upstream logo URL."""

  url: str
  status: AssetStatus
  asset_hash: str = ""
  metrics: LogoMetrics | None = None
  fetched_at: float = 0.0
  etag: str = ""
  last_modified: str = ""
  error: str = ""

  def to_dict(self) -> dict[str, Any]:
    data: dict[str, Any] = {
      "url": self.url,
      "status": self.status,
      "asset_hash": self.asset_hash,
      "fetched_at": self.fetched_at,
      "etag": self.etag,
      "last_modified": self.last_modified,
      "error": self.error,
    }
    if self.metrics is not None:
      data["metrics"] = self.metrics.to_dict()
    return data

  @classmethod
  def from_dict(cls, raw: Mapping[str, Any]) -> CachedAssetEntry:
    raw_status = str(raw.get("status") or "error")
    status: AssetStatus = "ok" if raw_status == "ok" else "error"
    raw_metrics = raw.get("metrics")
    metrics = (
      LogoMetrics.from_dict(raw_metrics)
      if isinstance(raw_metrics, Mapping)
      else None
    )
    return cls(
      url=str(raw.get("url") or "").strip(),
      status=status,
      asset_hash=str(raw.get("asset_hash") or "").strip(),
      metrics=metrics,
      fetched_at=safe_float(raw.get("fetched_at")),
      etag=str(raw.get("etag") or ""),
      last_modified=str(raw.get("last_modified") or ""),
      error=str(raw.get("error") or ""),
    )


@dataclass(frozen=True, slots=True)
class StationLogoPair:
  """Resolved dark-background and light-background logo URLs/paths."""

  dark_url: str = ""
  light_url: str = ""

  def for_theme(self, theme: str | None) -> str:
    """Return the URL suited to `theme` (`'dark'` default or `'light'`)."""
    if effective_logo_theme(theme) == "light":
      return self.light_url or self.dark_url
    return self.dark_url or self.light_url


@dataclass(frozen=True, slots=True)
class LogoSyncConfig:
  """Runtime tuning knobs for logo downloading and SVG/Pillow inspection."""

  enabled: bool = True
  refresh_days: float = 30.0
  retry_failed_hours: float = 24.0
  concurrency: int = 6
  per_host_concurrency: int = 2
  timeout_sec: float = 10.0
  max_dimension: int = 512
  svg_rasterize: bool = True


@dataclass(slots=True)
class LogoSyncStats:
  """Summary metrics from running `LogoCacheService.sync_stations()`."""

  stations_total: int = 0
  urls_considered: int = 0
  downloaded: int = 0
  not_modified: int = 0
  cache_hits: int = 0
  svg_rasterized: int = 0
  failed: int = 0
  stations_with_local_logo: int = 0
  synthesized_variants: int = 0
  pruned_files: int = 0


_LogoT = TypeVar("_LogoT", bound=IptvLogoProto)


def filter_iptv_org_logos(
  logos: Sequence[_LogoT],
  feed_id: str | None = None,
) -> list[_LogoT]:
  """Select `iptv-org` logos matching `feed_id`, preferring feedless ones."""
  if not logos:
    return []
  if feed_id is None:
    return [lg for lg in logos if lg.feed is None] or list(logos)
  return [lg for lg in logos if lg.feed is None or lg.feed == feed_id] or list(
    logos
  )


def _merge_candidate(
  existing: LogoCandidate, cand: LogoCandidate
) -> LogoCandidate:
  new_rank = _SOURCE_RANK[cand.source]
  old_rank = _SOURCE_RANK[existing.source]
  promote = new_rank > old_rank or (
    new_rank == old_rank
    and (
      (cand.feed_exact and not existing.feed_exact)
      or (
        cand.source == "sd"
        and not existing.sd_category
        and bool(cand.sd_category)
      )
    )
  )
  base = cand if promote else existing
  return LogoCandidate(
    url=base.url,
    source=base.source,
    fmt_hint=base.fmt_hint,
    width_hint=base.width_hint,
    height_hint=base.height_hint,
    feed_exact=cand.feed_exact or existing.feed_exact,
    in_use=cand.in_use or existing.in_use,
    is_monochrome_hint=base.is_monochrome_hint,
    sd_category=cand.sd_category or existing.sd_category,
  )


def merge_logo_candidates(
  *groups: Sequence[LogoCandidate],
) -> tuple[LogoCandidate, ...]:
  """Deduplicate HTTP(S) `LogoCandidate` sequences, keeping highest source."""
  by_url: dict[str, LogoCandidate] = {}
  for group in groups:
    for cand in group:
      if not cand.url.startswith(("http://", "https://")):
        continue
      existing = by_url.get(cand.url)
      by_url[cand.url] = (
        cand if existing is None else _merge_candidate(existing, cand)
      )
  return tuple(by_url.values())


def collect_station_logo_candidates(
  raw_station: Mapping[str, Any] | None,
  iptv_org_logos: Sequence[IptvLogoProto] = (),
  matched_feed_id: str | None = None,
  fallback_stream_icon: str = "",
) -> tuple[LogoCandidate, ...]:
  """Collect unique HTTP(S) logo candidates from SD, `iptv-org`, & stream."""
  collected: list[LogoCandidate] = []
  for lg in iptv_org_logos:
    url = lg.url.strip()
    if url:
      collected.append(
        LogoCandidate(
          url=url,
          source="iptv_org",
          fmt_hint=_infer_url_format(url, lg.fmt),
          width_hint=max(0, lg.width),
          height_hint=max(0, lg.height),
          feed_exact=bool(matched_feed_id and lg.feed == matched_feed_id),
          in_use=bool(lg.in_use),
          is_monochrome_hint=bool(set(lg.tags) & _MONOCHROME_TAGS),
        )
      )

  if raw_station is not None:
    raw_slogos = raw_station.get("stationLogo") or ()
    slogos_seq: list[Mapping[str, Any]] = [
      entry for entry in raw_slogos if isinstance(entry, Mapping)
    ]
    if not slogos_seq and isinstance(raw_station.get("logo"), Mapping):
      slogos_seq = [raw_station["logo"]]

    for entry in slogos_seq:
      url = str(entry.get("URL") or "").strip()
      if url:
        cat = str(entry.get("category") or "").strip().lower()
        collected.append(
          LogoCandidate(
            url=url,
            source="sd",
            fmt_hint=_infer_url_format(url),
            width_hint=max(0, safe_int(entry.get("width"), 360)),
            height_hint=max(0, safe_int(entry.get("height"), 270)),
            feed_exact=False,
            in_use=True,
            is_monochrome_hint=cat in {"white", "gray"},
            sd_category=cat,
          )
        )

  fb = fallback_stream_icon.strip()
  if fb:
    collected.append(
      LogoCandidate(
        url=fb,
        source="upstream",
        fmt_hint=_infer_url_format(fb),
        in_use=True,
      )
    )

  return merge_logo_candidates(collected)


def pick_fallback_logo_url(candidates: Sequence[LogoCandidate]) -> str | None:
  """Select best metadata-only logo URL respecting strict tier priority."""
  best: tuple[tuple[int, int, int, int, int, int, int], str] | None = None
  for cand in candidates:
    if not cand.url.startswith(("http://", "https://")):
      continue
    src_rank = _SOURCE_RANK[cand.source]
    in_use = 1 if cand.in_use else 0
    fmt_rank = _FORMAT_RANK.get(cand.fmt_hint, 0)
    not_mono = 0 if cand.is_monochrome_hint else 1
    cat_rank = (
      _SD_CAT_ORDER.get(cand.sd_category, 2) if cand.source == "sd" else 0
    )
    feed_exact = 1 if cand.feed_exact else 0
    area = (
      min(cand.width_hint, 512) * min(cand.height_hint, 512)
      if (cand.width_hint > 0 and cand.height_hint > 0)
      else 0
    )
    key = (src_rank, in_use, fmt_rank, not_mono, cat_rank, feed_exact, area)
    if best is None or key > best[0]:
      best = (key, cand.url)
  return best[1] if best is not None else None


def filter_generic_upstream_candidates(
  station_candidates: Mapping[str, Sequence[LogoCandidate]],
  *,
  max_station_reuse: int = MAX_UPSTREAM_ICON_STATION_REUSE,
) -> dict[str, tuple[LogoCandidate, ...]]:
  """Drop `upstream` placeholder URLs shared across multiple stations."""
  url_counts: dict[str, int] = {}
  for cands in station_candidates.values():
    upstream_urls = {cand.url for cand in cands if cand.source == "upstream"}
    for url in upstream_urls:
      url_counts[url] = url_counts.get(url, 0) + 1

  limit = max(0, max_station_reuse)
  filtered: dict[str, tuple[LogoCandidate, ...]] = {}
  for station_key, cands in station_candidates.items():
    filtered[station_key] = tuple(
      cand
      for cand in cands
      if cand.source != "upstream" or url_counts.get(cand.url, 0) <= limit
    )
  return filtered

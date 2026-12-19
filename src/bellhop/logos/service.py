"""Async polite logo downloader, pixel inspector, and disk cache service."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aiohttp

from bellhop import __version__
from bellhop.common.file_utils import (
  ensure_private_dir,
  read_json_mapping,
  write_private_bytes,
  write_private_json,
)
from bellhop.common.http_utils import (
  UPSTREAM_ERRORS,
  ClientSessionFactory,
  UpstreamTargetBlockedError,
  default_session_factory,
  open_upstream_url,
)
from bellhop.common.schedule import ScheduleWindow, is_cache_fresh
from bellhop.logos.inspect import (
  MAX_LOGO_BYTES,
  LogoInspectError,
  SubprocessRunner,
  is_readable_on_theme,
  normalize_and_inspect_image,
  select_station_logo_pair,
)
from bellhop.logos.models import (
  ASSET_FILENAME_RE,
  CachedAssetEntry,
  LogoCandidate,
  LogoSource,
  LogoSyncConfig,
  LogoSyncStats,
  StationLogoPair,
  filter_generic_upstream_candidates,
  pick_fallback_logo_url,
)

logger = logging.getLogger("bellhop.logos")

INDEX_SCHEMA_VERSION = 1
_MAX_RETRY_AFTER_SEC = 2.0
_STREAM_CHUNK_BYTES = 32768
_FALLBACK_STAGE_TIERS: tuple[tuple[LogoSource, tuple[LogoSource, ...]], ...] = (
  ("iptv_org", ("sd",)),
  ("upstream", ("sd", "iptv_org")),
)


class LogoCacheService:
  """Downloads, rasterizes, inspects, and caches lineup station logos."""

  def __init__(
    self,
    logos_dir: Path,
    config: LogoSyncConfig | None = None,
    *,
    session_factory: ClientSessionFactory | None = None,
    clock: Callable[[], float] | None = None,
    svg_rasterizer: tuple[str, str] | None = None,
    svg_runner: SubprocessRunner | None = None,
  ) -> None:
    self.logos_dir = logos_dir
    self.assets_dir = logos_dir / "assets"
    self.index_path = logos_dir / "index.json"
    self.config = config or LogoSyncConfig()
    self._session_factory = session_factory or default_session_factory
    self._clock = clock or time.time
    self._svg_rasterizer = svg_rasterizer
    self._svg_runner = svg_runner
    self._pending_prune: tuple[set[str], set[str]] | None = None

  def _asset_path(self, asset_hash: str) -> Path:
    return self.assets_dir / f"{asset_hash}.png"

  def _asset_exists(self, asset_hash: str) -> bool:
    if not ASSET_FILENAME_RE.fullmatch(f"{asset_hash}.png"):
      return False
    return self._asset_path(asset_hash).is_file()

  def _read_asset_bytes(self, asset_hash: str) -> bytes | None:
    if not self._asset_exists(asset_hash):
      return None
    try:
      return self._asset_path(asset_hash).read_bytes()
    except OSError:
      return None

  def _store_asset_bytes(self, png_bytes: bytes) -> str:
    asset_hash = hashlib.sha256(png_bytes).hexdigest()[:16]
    dest = self._asset_path(asset_hash)
    if not dest.is_file():
      ensure_private_dir(self.assets_dir)
      write_private_bytes(dest, png_bytes)
    return asset_hash

  def _load_index(self) -> dict[str, CachedAssetEntry]:
    raw = read_json_mapping(self.index_path)
    if raw is None or raw.get("schema_version") != INDEX_SCHEMA_VERSION:
      return {}
    raw_entries = raw.get("entries")
    if not isinstance(raw_entries, Mapping):
      return {}
    loaded: dict[str, CachedAssetEntry] = {}
    for url_key, item in raw_entries.items():
      if isinstance(url_key, str) and isinstance(item, Mapping):
        entry = CachedAssetEntry.from_dict(item)
        if entry.url:
          loaded[entry.url] = entry
    return loaded

  def _save_index(self, entries: Mapping[str, CachedAssetEntry]) -> None:
    ensure_private_dir(self.logos_dir)
    payload: dict[str, Any] = {
      "schema_version": INDEX_SCHEMA_VERSION,
      "entries": {
        url: entries[url].to_dict() for url in sorted(entries.keys())
      },
    }
    write_private_json(self.index_path, payload)

  def _prune_orphans(
    self,
    entries: dict[str, CachedAssetEntry],
    active_urls: set[str],
    protected_hashes: set[str],
  ) -> int:
    for stale_url in [u for u in entries if u not in active_urls]:
      del entries[stale_url]
    keep_hashes = set(protected_hashes)
    for entry in entries.values():
      if entry.status == "ok" and entry.asset_hash:
        keep_hashes.add(entry.asset_hash)
    if not self.assets_dir.is_dir():
      return 0
    pruned = 0
    for png_file in self.assets_dir.glob("*.png"):
      if png_file.stem not in keep_hashes:
        try:
          png_file.unlink()
          pruned += 1
        except OSError:
          pass
    return pruned

  def _is_usable(self, entry: CachedAssetEntry | None) -> bool:
    return (
      entry is not None
      and entry.status == "ok"
      and entry.metrics is not None
      and self._asset_exists(entry.asset_hash)
    )

  def _stage_sd_fallback_urls(
    self,
    filtered_candidates: Mapping[str, Sequence[LogoCandidate]],
    entries: Mapping[str, CachedAssetEntry],
  ) -> list[str]:
    urls: list[str] = []
    for cands in filtered_candidates.values():
      sd_cands = [cand for cand in cands if cand.source == "sd"]
      if not sd_cands:
        continue
      has_dark = False
      has_light = False
      for cand in sd_cands:
        entry = entries.get(cand.url)
        if self._is_usable(entry) and entry is not None and entry.metrics:
          if is_readable_on_theme(entry.metrics, "dark"):
            has_dark = True
          if is_readable_on_theme(entry.metrics, "light"):
            has_light = True
      if not (has_dark and has_light):
        urls.extend(cand.url for cand in sd_cands)
    return urls

  def _stage_tier_urls(
    self,
    filtered_candidates: Mapping[str, Sequence[LogoCandidate]],
    entries: Mapping[str, CachedAssetEntry],
    *,
    target: LogoSource,
    satisfied_by: Collection[LogoSource],
  ) -> list[str]:
    urls: list[str] = []
    for cands in filtered_candidates.values():
      if any(
        cand.source in satisfied_by and self._is_usable(entries.get(cand.url))
        for cand in cands
      ):
        continue
      urls.extend(cand.url for cand in cands if cand.source == target)
    return urls

  async def _read_bounded_response(self, resp: aiohttp.ClientResponse) -> bytes:
    if resp.content_length is not None and resp.content_length > MAX_LOGO_BYTES:
      raise LogoInspectError(
        f"Content-Length {resp.content_length} exceeds {MAX_LOGO_BYTES} cap."
      )
    buf = bytearray()
    async for chunk in resp.content.iter_chunked(_STREAM_CHUNK_BYTES):
      if not chunk:
        continue
      buf.extend(chunk)
      if len(buf) > MAX_LOGO_BYTES:
        raise LogoInspectError(
          f"Streamed response exceeds {MAX_LOGO_BYTES} byte cap."
        )
    return bytes(buf)

  async def _fetch_one(
    self,
    session: aiohttp.ClientSession,
    url: str,
    *,
    existing: CachedAssetEntry | None,
    now: float,
    allow_private_origins: Collection[tuple[str, int]],
  ) -> tuple[CachedAssetEntry, bool, bool]:
    """Fetch and inspect `url`, returning `(entry, not_modified, from_svg)`."""
    has_cached_asset = self._is_usable(existing)
    cond_headers: dict[str, str] = {}
    if has_cached_asset and existing is not None:
      if existing.etag:
        cond_headers["If-None-Match"] = existing.etag
      if existing.last_modified:
        cond_headers["If-Modified-Since"] = existing.last_modified

    def _err(
      exc: BaseException | str, *, transient: bool = False
    ) -> tuple[CachedAssetEntry, bool, bool]:
      msg = str(exc)[:240]
      if transient and has_cached_asset and existing is not None:
        return (
          CachedAssetEntry(
            url=url,
            status="ok",
            asset_hash=existing.asset_hash,
            metrics=existing.metrics,
            fetched_at=now,
            etag=existing.etag,
            last_modified=existing.last_modified,
            error=msg,
          ),
          False,
          False,
        )
      return (
        CachedAssetEntry(
          url=url,
          status="error",
          fetched_at=now,
          error=msg,
        ),
        False,
        False,
      )

    for attempt in range(2):
      try:
        async with open_upstream_url(
          session,
          url,
          allowed_private_origins=allow_private_origins,
          headers=cond_headers or None,
        ) as resp:
          if resp.status == 429:
            if attempt == 0:
              raw_retry = (resp.headers.get("Retry-After") or "").strip()
              try:
                delay = max(0.05, min(_MAX_RETRY_AFTER_SEC, float(raw_retry)))
              except ValueError:
                delay = 0.5
              await asyncio.sleep(delay)
              continue
            break

          if resp.status == 304 and has_cached_asset and existing is not None:
            refreshed = CachedAssetEntry(
              url=url,
              status="ok",
              asset_hash=existing.asset_hash,
              metrics=existing.metrics,
              fetched_at=now,
              etag=resp.headers.get("ETag") or existing.etag,
              last_modified=(
                resp.headers.get("Last-Modified") or existing.last_modified
              ),
              error="",
            )
            return refreshed, True, False

          if resp.status >= 400:
            return _err(f"HTTP {resp.status}", transient=(resp.status >= 500))

          raw_bytes = await self._read_bounded_response(resp)
          ctype = resp.headers.get("Content-Type") or ""
          etag = resp.headers.get("ETag") or ""
          last_mod = resp.headers.get("Last-Modified") or ""
          png_bytes, metrics = await asyncio.to_thread(
            normalize_and_inspect_image,
            raw_bytes,
            content_type=ctype,
            url=url,
            max_dim=self.config.max_dimension,
            svg_rasterize=self.config.svg_rasterize,
            svg_rasterizer=self._svg_rasterizer,
            svg_runner=self._svg_runner,
          )
          asset_hash = await asyncio.to_thread(
            self._store_asset_bytes, png_bytes
          )
          return (
            CachedAssetEntry(
              url=url,
              status="ok",
              asset_hash=asset_hash,
              metrics=metrics,
              fetched_at=now,
              etag=etag,
              last_modified=last_mod,
              error="",
            ),
            False,
            metrics.from_svg,
          )
      except (LogoInspectError, UpstreamTargetBlockedError) as exc:
        return _err(exc)
      except UPSTREAM_ERRORS as exc:
        return _err(exc, transient=True)
      except OSError as exc:
        return _err(
          exc, transient=isinstance(exc, (TimeoutError, ConnectionError))
        )

    return _err("HTTP 429 rate limited", transient=True)

  async def sync_stations(
    self,
    station_candidates: Mapping[str, Sequence[LogoCandidate]],
    *,
    force_refresh: bool = False,
    dry_run: bool = False,
    allow_network: bool = True,
    prune: bool = True,
    allow_private_origins: Collection[tuple[str, int]] = (),
    schedule_window: ScheduleWindow | None = None,
    on_progress: Callable[[int, int, str], None] | None = None,
  ) -> tuple[dict[str, StationLogoPair], LogoSyncStats]:
    """Download/reuse station logos by tier and return `(pairs, stats)`.

    When `allow_network=False`, cached assets are reused and missing monochrome
    variants are synthesized locally without HTTP fetches or creating an empty
    index file on disk.
    """
    filtered_candidates = filter_generic_upstream_candidates(station_candidates)
    stats = LogoSyncStats(stations_total=len(filtered_candidates))
    if not self.config.enabled:
      pairs = {
        key: StationLogoPair(
          dark_url=(fb := pick_fallback_logo_url(cands) or ""),
          light_url=fb,
        )
        for key, cands in filtered_candidates.items()
      }
      return pairs, stats

    entries = self._load_index()
    now = self._clock()
    refresh_sec = max(0.0, self.config.refresh_days) * 86400.0
    retry_err_sec = max(0.0, self.config.retry_failed_hours) * 3600.0

    active_urls: set[str] = set()
    any_fetched = False
    completed = 0
    total_fetch = 0
    global_sem = asyncio.Semaphore(max(1, self.config.concurrency))
    host_sems: dict[str, asyncio.Semaphore] = {}

    async with AsyncExitStack() as stack:
      session: aiohttp.ClientSession | None = None

      async def _sync_url_batch(urls: Sequence[str]) -> None:
        nonlocal any_fetched, completed, total_fetch, session
        batch: list[str] = []
        for url in urls:
          if url not in active_urls:
            active_urls.add(url)
            batch.append(url)
        if not batch:
          return
        stats.urls_considered += len(batch)

        stage_to_fetch: list[str] = []
        for url in batch:
          existing = entries.get(url)
          if not force_refresh and existing is not None:
            age_sec = max(0.0, now - existing.fetched_at)
            if (
              (existing.status == "error" or bool(existing.error))
              and retry_err_sec > 0
              and age_sec <= retry_err_sec
            ):
              stats.failed += 1
              continue
            is_fresh = refresh_sec <= 0 or is_cache_fresh(
              existing.fetched_at,
              refresh_sec,
              now=now,
              schedule_window=schedule_window,
            )
            if self._is_usable(existing) and not existing.error and is_fresh:
              stats.cache_hits += 1
              continue
          stage_to_fetch.append(url)

        if dry_run or not allow_network or not stage_to_fetch:
          return

        any_fetched = True
        if session is None:
          timeout = aiohttp.ClientTimeout(
            total=max(1.0, self.config.timeout_sec)
          )
          headers = {"User-Agent": f"Bellhop/{__version__} (logo-cache)"}
          session = await stack.enter_async_context(
            self._session_factory(timeout=timeout, headers=headers)
          )
          ensure_private_dir(self.assets_dir)

        total_fetch += len(stage_to_fetch)
        active_session = session

        async def _worker(url: str) -> None:
          nonlocal completed
          host = (urlsplit(url).hostname or "").strip().lower()
          hsem = host_sems.setdefault(
            host, asyncio.Semaphore(max(1, self.config.per_host_concurrency))
          )
          async with global_sem, hsem:
            entry, is_304, from_svg = await self._fetch_one(
              active_session,
              url,
              existing=entries.get(url),
              now=now,
              allow_private_origins=allow_private_origins,
            )
          entries[url] = entry
          if entry.status == "ok" and not entry.error:
            if is_304:
              stats.not_modified += 1
            else:
              stats.downloaded += 1
              if from_svg:
                stats.svg_rasterized += 1
          else:
            stats.failed += 1
          completed += 1
          if on_progress is not None:
            on_progress(completed, total_fetch, url)

        await asyncio.gather(*(_worker(u) for u in stage_to_fetch))

      await _sync_url_batch(
        [
          cand.url
          for cands in filtered_candidates.values()
          for cand in cands
          if cand.source == "sd" and cand.sd_category not in {"white", "gray"}
        ]
      )
      await _sync_url_batch(
        self._stage_sd_fallback_urls(filtered_candidates, entries)
      )
      for target, satisfied_by in _FALLBACK_STAGE_TIERS:
        await _sync_url_batch(
          self._stage_tier_urls(
            filtered_candidates,
            entries,
            target=target,
            satisfied_by=satisfied_by,
          )
        )

    entries_before = len(entries)
    available_entries = {u: e for u, e in entries.items() if self._is_usable(e)}
    pairs_out: dict[str, StationLogoPair] = {}
    protected_hashes: set[str] = set()
    for key, cands in filtered_candidates.items():
      pair, synth = select_station_logo_pair(
        cands,
        available_entries,
        read_asset_bytes=self._read_asset_bytes,
        store_asset_bytes=self._store_asset_bytes,
        allow_synthesize=not dry_run,
      )
      pairs_out[key] = pair
      if synth:
        stats.synthesized_variants += 1
      for chosen in (pair.dark_url, pair.light_url):
        if chosen.startswith("/logos/") and chosen.endswith(".png"):
          protected_hashes.add(chosen[len("/logos/") : -4])
      if pair.dark_url.startswith("/logos/") or pair.light_url.startswith(
        "/logos/"
      ):
        stats.stations_with_local_logo += 1

    if not dry_run:
      if prune:
        self._pending_prune = None
        stats.pruned_files = self._prune_orphans(
          entries, active_urls, protected_hashes
        )
      else:
        self._pending_prune = (set(active_urls), set(protected_hashes))
      if (
        any_fetched
        or stats.pruned_files
        or len(entries) != entries_before
        or (allow_network and not self.index_path.is_file())
      ):
        self._save_index(entries)

    return pairs_out, stats

  def prune_deferred_orphans(self) -> int:
    """Prune orphan logo entries & PNGs captured during `prune=False` sync."""
    pending = self._pending_prune
    if pending is None:
      return 0
    self._pending_prune = None
    active_urls, protected_hashes = pending
    entries = self._load_index()
    entries_before = len(entries)
    pruned = self._prune_orphans(entries, active_urls, protected_hashes)
    if pruned > 0 or len(entries) != entries_before:
      self._save_index(entries)
    return pruned

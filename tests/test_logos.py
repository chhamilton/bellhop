"""Tests for `bellhop.logos`: models, inspection, cache service, & HTTP."""

from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image, ImageDraw

from bellhop.common.http_utils import create_web_app
from bellhop.logos import (
  MAX_LOGO_BYTES,
  MAX_SVG_BYTES,
  CachedAssetEntry,
  LogoCacheService,
  LogoCandidate,
  LogoInspectError,
  LogoMetrics,
  LogoSyncConfig,
  StationLogoPair,
  add_logo_routes,
  collect_station_logo_candidates,
  effective_logo_theme,
  filter_generic_upstream_candidates,
  filter_iptv_org_logos,
  find_svg_rasterizer,
  is_readable_on_theme,
  is_svg_payload,
  merge_logo_candidates,
  normalize_and_inspect_image,
  pick_fallback_logo_url,
  rasterize_svg_bytes,
  resolve_logo_url,
  score_logo_for_theme,
  select_station_logo_pair,
  synthesize_monochrome_variant,
  validate_svg_payload,
)
from tests.http_mock import MockHttpServer


@dataclass(slots=True)
class _FakeIptvLogo:
  url: str
  fmt: str = "PNG"
  width: int = 200
  height: int = 100
  feed: str | None = None
  in_use: bool = True
  tags: tuple[str, ...] = ()


def _make_png_bytes(
  size: tuple[int, int] = (96, 96),
  *,
  bg: tuple[int, int, int, int] = (0, 0, 0, 0),
  fg: tuple[int, int, int, int] = (20, 20, 20, 255),
  margin: int = 16,
  exif_orientation: int | None = None,
) -> bytes:
  img = Image.new("RGBA", size, bg)
  draw = ImageDraw.Draw(img)
  w, h = size
  if bg[3] == 0 and w >= 24 and h >= 24:
    # Draw a "+" glyph so tight alpha cropping retains transparent corners.
    cx, cy = w // 2, h // 2
    arm = max(3, min(w, h) // 8)
    draw.rectangle([margin, cy - arm, w - margin - 1, cy + arm], fill=fg)
    draw.rectangle([cx - arm, margin, cx + arm, h - margin - 1], fill=fg)
  else:
    draw.rectangle([margin, margin, w - margin - 1, h - margin - 1], fill=fg)
  buf = BytesIO()
  if exif_orientation is not None:
    exif = Image.Exif()
    exif[0x0112] = exif_orientation
    img.convert("RGB").save(buf, format="PNG", exif=exif)
  else:
    img.save(buf, format="PNG")
  return buf.getvalue()


def _make_multitone_mono_png(size: tuple[int, int] = (96, 96)) -> bytes:
  """Build transparent outer ring + dark box + inner white square logo."""
  img = Image.new("RGBA", size, (0, 0, 0, 0))
  draw = ImageDraw.Draw(img)
  draw.rectangle([10, 10, size[0] - 11, size[1] - 11], fill=(12, 12, 12, 255))
  draw.rectangle(
    [30, 30, size[0] - 31, size[1] - 31], fill=(245, 245, 245, 255)
  )
  buf = BytesIO()
  img.save(buf, format="PNG")
  return buf.getvalue()


# ---------------------------------------------------------------------------
# models.py
# ---------------------------------------------------------------------------


def test_models_candidates_fallback_and_serialization() -> None:
  assert effective_logo_theme("LIGHT") == "light"
  assert effective_logo_theme("unknown") == "dark"
  assert resolve_logo_url(
    "  /logos/0123456789abcdef.png ", "http://h:8080/"
  ) == ("http://h:8080/logos/0123456789abcdef.png")
  assert (
    resolve_logo_url("https://cdn.example/a.png", "http://h:8080")
    == "https://cdn.example/a.png"
  )

  pair = StationLogoPair(
    dark_url="/logos/1111111111111111.png",
    light_url="/logos/2222222222222222.png",
  )
  assert pair.for_theme("dark") == "/logos/1111111111111111.png"
  assert pair.for_theme("light") == "/logos/2222222222222222.png"
  assert StationLogoPair(dark_url="/logos/aaaa.png").for_theme("light") == (
    "/logos/aaaa.png"
  )

  raw_station: dict[str, Any] = {
    "stationLogo": [
      {"URL": "ftp://skip.example/bad.png"},
      {
        "URL": "https://sd.example/logo.png",
        "width": "360",
        "category": "Dark",
      },
      {"URL": "https://sd.example/mono.png", "category": "white"},
      {"URL": ""},
    ]
  }
  iptv_logos = [
    _FakeIptvLogo(url="https://sd.example/logo.png", feed="HD", fmt=""),
    _FakeIptvLogo(url="https://iptv.example/icon.svg", fmt="", tags=("black",)),
    _FakeIptvLogo(url="", fmt="PNG"),
  ]
  cands = collect_station_logo_candidates(
    raw_station,
    iptv_logos,
    matched_feed_id="HD",
    fallback_stream_icon="https://upstream.example/fallback.jpg",
  )
  urls = [c.url for c in cands]
  assert "ftp://skip.example/bad.png" not in urls
  assert "https://iptv.example/icon.svg" in urls
  assert "https://upstream.example/fallback.jpg" in urls
  # Matching feed_exact promotes existing candidate while keeping `sd` source
  sd_cand = next(c for c in cands if c.url == "https://sd.example/logo.png")
  assert sd_cand.source == "sd"
  assert sd_cand.sd_category == "dark"
  assert sd_cand.feed_exact is True

  # Legacy `raw_station["logo"]` single dict fallback & fallback priority
  legacy_cands = collect_station_logo_candidates(
    {"logo": {"URL": "https://sd.example/single.webp", "height": 180}},
    [],
    fallback_stream_icon="https://sd.example/single.webp",
  )
  assert len(legacy_cands) == 1
  assert legacy_cands[0].source == "sd"
  assert pick_fallback_logo_url(cands) == "https://sd.example/logo.png"
  assert (
    pick_fallback_logo_url(
      [
        LogoCandidate(url="ftp://skip.example/a.png", source="sd"),
        LogoCandidate(url="https://ext.example/logo", source="upstream"),
      ]
    )
    == "https://ext.example/logo"
  )
  assert pick_fallback_logo_url([]) is None

  # Round-trip serialization edge cases
  m = LogoMetrics(
    width=100,
    height=80,
    trim_width=90,
    trim_height=70,
    has_alpha=True,
    border_transparent_ratio=0.8,
    bg_matte="none",
    mean_luminance=0.5,
    mean_saturation=0.4,
    dark_ink_ratio=0.1,
    light_ink_ratio=0.2,
    chromatic_ratio=0.6,
    is_monochrome=False,
    from_svg=True,
  )
  m2 = LogoMetrics.from_dict(m.to_dict())
  assert m2 == m
  # Invalid fields fall back safely
  m_bad = LogoMetrics.from_dict(
    {
      "width": True,
      "height": "bad",
      "bg_matte": "weird",
      "mean_luminance": True,
      "mean_saturation": "x",
    }
  )
  assert m_bad.width == 1
  assert m_bad.bg_matte == "badge"
  assert m_bad.mean_luminance == 0.0

  entry = CachedAssetEntry(
    url="https://cdn.example/a.png",
    status="ok",
    asset_hash="0123456789abcdef",
    metrics=m,
    fetched_at=1234.5,
    etag='"v1"',
  )
  assert CachedAssetEntry.from_dict(entry.to_dict()) == entry
  err_entry = CachedAssetEntry.from_dict({"url": "x", "status": "bogus"})
  assert err_entry.status == "error"


# ---------------------------------------------------------------------------
# inspect.py
# ---------------------------------------------------------------------------


def test_inspect_svg_validation_and_rasterization(
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  svg = b'<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64"><rect width="64" height="64" fill="#fff"/></svg>'
  assert is_svg_payload(svg) is True
  assert is_svg_payload(b"<x/>", content_type="image/svg+xml; charset=utf-8")
  assert is_svg_payload(b"<?xml version='1.0'?><svg/>")
  assert is_svg_payload(b"PNG", url="https://cdn.example/logo.svg?v=1")
  assert is_svg_payload(b"\x89PNG\r\n\x1a\n") is False

  validate_svg_payload(svg)
  for bad, pat in (
    (b"", "Empty SVG"),
    (b"<svg>" + b"a" * MAX_SVG_BYTES, "safety limit"),
    (b"<svg><!ENTITY x SYSTEM 'foo'></svg>", "ENTITY"),
    (b"<svg><image href='file:///etc/passwd'/></svg>", "file://"),
    (b"<html><body>no svg</body></html>", "<svg>"),
  ):
    with pytest.raises(LogoInspectError, match=pat):
      validate_svg_payload(bad)

  monkeypatch.setattr(
    "bellhop.logos.inspect.shutil.which",
    lambda n: f"/usr/bin/{n}" if n == "resvg" else None,
  )
  assert find_svg_rasterizer() == ("resvg", "/usr/bin/resvg")

  monkeypatch.setattr("bellhop.logos.inspect.shutil.which", lambda _n: None)
  assert find_svg_rasterizer() is None
  with pytest.raises(LogoInspectError, match="No SVG rasterizer"):
    rasterize_svg_bytes(svg)

  sample_png = _make_png_bytes((64, 64), fg=(240, 240, 240, 255))

  def _ok_rsvg(
    cmd: list[str], stdin_bytes: bytes, timeout: float
  ) -> subprocess.CompletedProcess[bytes]:
    assert "rsvg-convert" in cmd[0]
    assert stdin_bytes == svg
    assert timeout > 0
    return subprocess.CompletedProcess(cmd, 0, stdout=sample_png, stderr=b"")

  assert (
    rasterize_svg_bytes(
      svg, rasterizer=("rsvg-convert", "/bin/rsvg-convert"), runner=_ok_rsvg
    )
    == sample_png
  )

  def _ok_resvg(
    cmd: list[str], _stdin: bytes, _t: float
  ) -> subprocess.CompletedProcess[bytes]:
    Path(cmd[-1]).write_bytes(sample_png)
    return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

  assert (
    rasterize_svg_bytes(
      svg, rasterizer=("resvg", "/bin/resvg"), runner=_ok_resvg
    )
    == sample_png
  )

  def _fail_run(
    cmd: list[str], _stdin: bytes, _t: float
  ) -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"bad svg")

  with pytest.raises(LogoInspectError, match="rsvg-convert failed"):
    rasterize_svg_bytes(
      svg, rasterizer=("rsvg-convert", "/bin/rsvg-convert"), runner=_fail_run
    )
  with pytest.raises(LogoInspectError, match="resvg failed"):
    rasterize_svg_bytes(
      svg, rasterizer=("resvg", "/bin/resvg"), runner=_fail_run
    )

  def _timeout_run(
    cmd: list[str], _stdin: bytes, timeout: float
  ) -> subprocess.CompletedProcess[bytes]:
    raise subprocess.TimeoutExpired(cmd, timeout)

  with pytest.raises(LogoInspectError, match="timed out"):
    rasterize_svg_bytes(
      svg, rasterizer=("rsvg-convert", "/bin/rsvg-convert"), runner=_timeout_run
    )

  def _oserr_run(
    _cmd: list[str], _stdin: bytes, _t: float
  ) -> subprocess.CompletedProcess[bytes]:
    raise OSError("missing binary")

  with pytest.raises(LogoInspectError, match="execution failed"):
    rasterize_svg_bytes(
      svg, rasterizer=("rsvg-convert", "/bin/rsvg-convert"), runner=_oserr_run
    )

  # SVG enabled + disabled inside normalize_and_inspect_image
  norm_svg_png, m_svg = normalize_and_inspect_image(
    svg,
    url="https://cdn.example/icon.svg",
    svg_rasterize=True,
    svg_rasterizer=("rsvg-convert", "/bin/rsvg-convert"),
    svg_runner=_ok_rsvg,
  )
  assert m_svg.from_svg is True
  assert len(norm_svg_png) > 0
  with pytest.raises(LogoInspectError, match="disabled"):
    normalize_and_inspect_image(svg, svg_rasterize=False)


def test_inspect_image_normalization_matte_scoring_and_synthesis() -> None:
  # Errors: empty, oversize, corrupt, fully transparent, oversized header dim
  with pytest.raises(LogoInspectError, match="Empty"):
    normalize_and_inspect_image(b"")
  with pytest.raises(LogoInspectError, match="byte limit"):
    normalize_and_inspect_image(b"x" * (MAX_LOGO_BYTES + 1))
  with pytest.raises(LogoInspectError, match="Unrecognized or corrupt"):
    normalize_and_inspect_image(b"not an image at all")
  blank = Image.new("RGBA", (32, 32), (0, 0, 0, 0))
  buf = BytesIO()
  blank.save(buf, format="PNG")
  with pytest.raises(LogoInspectError, match="completely transparent"):
    normalize_and_inspect_image(buf.getvalue())

  # Downscale & crop + EXIF transpose
  large_raw = _make_png_bytes(
    (800, 600), bg=(0, 0, 0, 0), fg=(220, 40, 40, 255), margin=100
  )
  norm_large, m_color = normalize_and_inspect_image(large_raw, max_dim=128)
  assert m_color.has_alpha is True
  assert m_color.bg_matte == "none"
  assert m_color.is_monochrome is False
  assert m_color.chromatic_ratio > 0.8
  assert max(m_color.trim_width, m_color.trim_height) == 128
  assert is_readable_on_theme(m_color, "dark") is True
  assert is_readable_on_theme(m_color, "light") is True
  assert len(norm_large) > 0

  exif_raw = _make_png_bytes(
    (40, 20),
    bg=(250, 250, 250, 255),
    fg=(20, 20, 20, 255),
    margin=4,
    exif_orientation=6,
  )
  _norm_exif, m_white = normalize_and_inspect_image(exif_raw)
  assert m_white.width == 20 and m_white.height == 40
  assert m_white.bg_matte == "white"
  assert is_readable_on_theme(m_white, "dark") is False
  assert is_readable_on_theme(m_white, "light") is True

  dark_matte_raw = _make_png_bytes(
    (64, 64), bg=(10, 10, 10, 255), fg=(240, 240, 240, 255), margin=12
  )
  _norm_dark_bg, m_dark_bg = normalize_and_inspect_image(dark_matte_raw)
  assert m_dark_bg.bg_matte == "dark"
  assert is_readable_on_theme(m_dark_bg, "dark") is True
  assert is_readable_on_theme(m_dark_bg, "light") is False

  badge_raw = _make_png_bytes(
    (64, 64), bg=(20, 90, 200, 255), fg=(255, 255, 255, 255), margin=12
  )
  _norm_badge, m_badge = normalize_and_inspect_image(badge_raw)
  assert m_badge.bg_matte == "badge"
  assert is_readable_on_theme(m_badge, "dark") is True
  assert is_readable_on_theme(m_badge, "light") is True

  # Monochrome dark ink on transparent bg + synthesis (flat & multi-tone)
  mono_dark_raw = _make_png_bytes(
    (80, 80), bg=(0, 0, 0, 0), fg=(15, 20, 25, 255), margin=12
  )
  mono_dark_norm, m_mono_dark = normalize_and_inspect_image(mono_dark_raw)
  assert m_mono_dark.bg_matte == "none"
  assert m_mono_dark.is_monochrome is True
  assert m_mono_dark.dark_ink_ratio > 0.8
  assert is_readable_on_theme(m_mono_dark, "light") is True
  assert is_readable_on_theme(m_mono_dark, "dark") is False

  synth_light_ink = synthesize_monochrome_variant(
    mono_dark_norm, target_theme="dark"
  )
  _sn, m_synth_light = normalize_and_inspect_image(synth_light_ink)
  assert m_synth_light.light_ink_ratio > 0.8
  assert is_readable_on_theme(m_synth_light, "dark") is True

  # Multi-tone monochrome badge preserves internal black+white contrast!
  multi_raw = _make_multitone_mono_png()
  multi_inv = synthesize_monochrome_variant(multi_raw, target_theme="dark")
  with Image.open(BytesIO(multi_inv)) as inv_img:
    outer = inv_img.getpixel((15, 15))
    inner = inv_img.getpixel((48, 48))
    corner = inv_img.getpixel((2, 2))
    assert isinstance(outer, tuple) and isinstance(inner, tuple)
    assert isinstance(corner, tuple)
    assert outer[0] > 200  # black border inverted to light
    assert inner[0] < 40  # white center inverted to dark
    assert corner[3] == 0  # transparent margin preserved

  # Scoring & pair selection + synthesis
  stored: dict[str, bytes] = {}

  def _store(data: bytes) -> str:
    h = hashlib.sha256(data).hexdigest()[:16]
    stored[h] = data
    return h

  h_mono = _store(mono_dark_norm)
  cand = LogoCandidate(
    url="https://cdn.example/mono.png",
    source="sd",
    fmt_hint="PNG",
    feed_exact=True,
  )
  assert score_logo_for_theme(
    cand, m_mono_dark, "light"
  ) > score_logo_for_theme(cand, m_mono_dark, "dark")

  assets = {
    cand.url: CachedAssetEntry(
      url=cand.url, status="ok", asset_hash=h_mono, metrics=m_mono_dark
    )
  }
  pair, synthesized = select_station_logo_pair(
    [cand],
    assets,
    read_asset_bytes=lambda h: stored.get(h),
    store_asset_bytes=_store,
    allow_synthesize=True,
  )
  assert synthesized is True
  assert pair.light_url == f"/logos/{h_mono}.png"
  assert pair.dark_url.startswith("/logos/")
  assert pair.dark_url != pair.light_url

  pair_no_synth, synth_flag = select_station_logo_pair(
    [cand],
    assets,
    read_asset_bytes=lambda h: stored.get(h),
    store_asset_bytes=_store,
    allow_synthesize=False,
  )
  assert synth_flag is False
  assert pair_no_synth.dark_url == f"/logos/{h_mono}.png"

  fb_pair, fb_synth = select_station_logo_pair(
    [cand],
    {},
    read_asset_bytes=lambda _h: None,
    store_asset_bytes=_store,
  )
  assert fb_synth is False
  assert fb_pair.dark_url == cand.url


def test_inspect_rejects_oversize_dimensions(
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  monkeypatch.setattr("bellhop.logos.inspect.MAX_DECODE_DIM", 32)
  raw = _make_png_bytes((64, 64))
  with pytest.raises(LogoInspectError, match="exceed 32px cap"):
    normalize_and_inspect_image(raw)


# ---------------------------------------------------------------------------
# service.py & http.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_logo_cache_service_end_to_end(tmp_path: Path) -> None:
  dark_png = _make_png_bytes(
    (80, 80), bg=(0, 0, 0, 0), fg=(15, 15, 15, 255), margin=12
  )
  hits: dict[str, int] = {}
  rate_state = {"remaining_429": 1}

  async def _handler(request: web.Request) -> web.StreamResponse:
    p = request.path
    hits[p] = hits.get(p, 0) + 1
    if p == "/flaky429.png":
      if rate_state["remaining_429"] > 0:
        rate_state["remaining_429"] -= 1
        return web.Response(status=429, headers={"Retry-After": "0.05"})
      return web.Response(body=dark_png, content_type="image/png")
    if p == "/always429.png":
      return web.Response(status=429, headers={"Retry-After": "invalid"})
    if p == "/notfound.png":
      return web.Response(status=404)
    if p == "/huge_hdr.png":
      return web.Response(
        body=b"tiny",
        headers={"Content-Length": str(MAX_LOGO_BYTES + 10)},
      )
    if p == "/huge_stream.png":
      resp = web.StreamResponse(status=200)
      await resp.prepare(request)
      chunk = b"x" * 1024 * 512
      for _ in range(11):
        await resp.write(chunk)
      await resp.write_eof()
      return resp
    if p == "/dark.png":
      inm = request.headers.get("If-None-Match", "")
      if inm == '"etag-1"':
        return web.Response(status=304, headers={"ETag": '"etag-2"'})
      return web.Response(
        body=dark_png,
        content_type="image/png",
        headers={"ETag": '"etag-1"', "Last-Modified": "Wed, 01 Jan 2025"},
      )
    return web.Response(status=404)

  async with MockHttpServer(_handler) as srv:
    now_box = {"t": 1000.0}
    logos_dir = tmp_path / "cache" / "logos"
    svc = LogoCacheService(
      logos_dir,
      config=LogoSyncConfig(
        refresh_days=10.0,
        retry_failed_hours=2.0,
        concurrency=4,
        per_host_concurrency=2,
      ),
      session_factory=srv.session_factory,
      clock=lambda: now_box["t"],
    )
    allowed = {("127.0.0.1", srv.port)}

    # 1. Enabled=False falls back without network
    disabled_svc = LogoCacheService(
      tmp_path / "disabled_logos",
      config=LogoSyncConfig(enabled=False),
    )
    dpairs, dstats = await disabled_svc.sync_stations(
      {"S1": [LogoCandidate(url=f"{srv.base_url}/dark.png", source="sd")]}
    )
    assert dpairs["S1"].dark_url == f"{srv.base_url}/dark.png"
    assert dstats.downloaded == 0

    # 2. SSRF block when allow_private_origins is empty
    blocked_pairs, blocked_stats = await svc.sync_stations(
      {"S1": [LogoCandidate(url=f"{srv.base_url}/dark.png", source="sd")]},
      allow_private_origins=(),
    )
    assert blocked_stats.failed == 1
    assert blocked_pairs["S1"].dark_url == f"{srv.base_url}/dark.png"
    assert hits.get("/dark.png", 0) == 0

    # 3. Real download + synthesis + 429 retry + oversize/404 handling
    now_box["t"] += 3 * 3600.0  # past negative error TTL
    cands = {
      "S1": [LogoCandidate(url=f"{srv.base_url}/dark.png", source="sd")],
      "S2": [
        LogoCandidate(url=f"{srv.base_url}/flaky429.png", source="iptv_org")
      ],
      "S_ERR": [
        LogoCandidate(url=f"{srv.base_url}/notfound.png", source="upstream"),
        LogoCandidate(url=f"{srv.base_url}/huge_hdr.png", source="upstream"),
        LogoCandidate(url=f"{srv.base_url}/huge_stream.png", source="upstream"),
        LogoCandidate(url=f"{srv.base_url}/always429.png", source="upstream"),
      ],
    }
    pairs1, st1 = await svc.sync_stations(cands, allow_private_origins=allowed)
    assert st1.downloaded == 2
    assert st1.failed == 4
    assert st1.synthesized_variants == 2
    assert pairs1["S1"].light_url.startswith("/logos/")
    assert pairs1["S1"].dark_url != pairs1["S1"].light_url

    # 4. Warm cache hit & negative cache hit make zero HTTP requests
    hits_before = dict(hits)
    pairs2, st2 = await svc.sync_stations(cands, allow_private_origins=allowed)
    assert st2.cache_hits == 2
    assert st2.failed == 4
    assert pairs2["S1"] == pairs1["S1"]
    assert hits == hits_before

    # 5. Force refresh gets 304 Not Modified while preserving ETag update
    pairs3, st3 = await svc.sync_stations(
      {"S1": cands["S1"]},
      force_refresh=True,
      allow_private_origins=allowed,
    )
    assert st3.not_modified == 1
    assert pairs3["S1"] == pairs1["S1"]
    # Orphans from S2 (flaky429 + synthesized variant) & S_ERR pruned!
    idx = svc._load_index()
    assert set(idx.keys()) == {f"{srv.base_url}/dark.png"}
    assert idx[f"{srv.base_url}/dark.png"].etag == '"etag-2"'

    # Drop an unreferenced orphan PNG and confirm it is pruned.
    orphan = svc.assets_dir / "deadbeefdeadbeef.png"
    orphan.write_bytes(b"orphan")
    _, st4 = await svc.sync_stations(
      {"S1": cands["S1"]},
      force_refresh=False,
      allow_private_origins=allowed,
    )
    assert st4.pruned_files == 1
    assert not orphan.exists()

    # 6. dry_run never writes files or exposes missing disk assets
    dry_dir = tmp_path / "dry_logos"
    dry_svc = LogoCacheService(dry_dir, session_factory=srv.session_factory)
    dry_pairs, _ = await dry_svc.sync_stations(
      {"S1": cands["S1"]}, dry_run=True, allow_private_origins=allowed
    )
    assert dry_pairs["S1"].dark_url == cands["S1"][0].url
    assert not dry_dir.exists()


@pytest.mark.asyncio
async def test_logo_http_routes_caching_and_guards(tmp_path: Path) -> None:
  logos_dir = tmp_path / "logos"
  assets_dir = logos_dir / "assets"
  assets_dir.mkdir(parents=True)
  png = _make_png_bytes((32, 32), margin=4)
  asset_hash = hashlib.sha256(png).hexdigest()[:16]
  filename = f"{asset_hash}.png"
  (assets_dir / filename).write_bytes(png)

  app = create_web_app()
  add_logo_routes(app, logos_dir)
  add_logo_routes(app, logos_dir)  # idempotent check

  async with TestClient(TestServer(app)) as client:
    r = await client.get(f"/logos/{filename}")
    assert r.status == 200
    assert r.headers["Content-Type"].startswith("image/png")
    assert r.headers["ETag"] == f'"{asset_hash}"'
    assert "immutable" in r.headers["Cache-Control"]
    assert await r.read() == png

    # HEAD
    rh = await client.head(f"/logos/{filename}")
    assert rh.status == 200

    # 304 variants
    for inm in (f'"{asset_hash}"', f'W/"{asset_hash}"', "*"):
      r304 = await client.get(
        f"/logos/{filename}", headers={"If-None-Match": inm}
      )
      assert r304.status == 304

    # Non-matching / empty If-None-Match returns 200
    assert (
      await client.get(f"/logos/{filename}", headers={"If-None-Match": "   "})
    ).status == 200
    assert (
      await client.get(
        f"/logos/{filename}",
        headers={"If-None-Match": '"other", W/"other2"'},
      )
    ).status == 200

    # 404s for missing valid hash & invalid/traversal filenames
    assert (await client.get("/logos/0000000000000000.png")).status == 404
    assert (await client.get("/logos/bad.png")).status == 404
    assert (await client.get("/logos/..%2Fsecret.png")).status == 404


def test_filter_generic_upstream_candidates_preserves_higher_tiers() -> None:
  shared_up = "https://provider.example/15462.png"
  pair_up = "https://provider.example/2station.png"
  shared_iptv = "https://iptv.example/network.png"
  shared_sd = "https://sd.example/network.png"

  station_map: dict[str, list[LogoCandidate]] = {
    "S1": [
      LogoCandidate(url=shared_up, source="upstream"),
      LogoCandidate(url=shared_up, source="upstream"),  # duplicate on same key
      LogoCandidate(url=pair_up, source="upstream"),
      LogoCandidate(url=shared_iptv, source="iptv_org"),
      LogoCandidate(url=shared_sd, source="sd", sd_category="dark"),
    ],
    "S2": [
      LogoCandidate(url=shared_up, source="upstream"),
      LogoCandidate(url=pair_up, source="upstream"),
      LogoCandidate(url=shared_iptv, source="iptv_org"),
      LogoCandidate(url=shared_sd, source="sd", sd_category="dark"),
    ],
    "S3": [
      LogoCandidate(url=shared_up, source="upstream"),
      LogoCandidate(url=shared_iptv, source="iptv_org"),
      LogoCandidate(url=shared_sd, source="sd", sd_category="dark"),
    ],
    "S4": [
      LogoCandidate(url=shared_iptv, source="iptv_org"),
      LogoCandidate(url=shared_sd, source="sd", sd_category="dark"),
    ],
  }

  filtered = filter_generic_upstream_candidates(station_map)
  for key in ("S1", "S2", "S3"):
    urls = {c.url for c in filtered[key]}
    assert shared_up not in urls
    assert shared_iptv in urls
    assert shared_sd in urls
  assert any(c.url == pair_up for c in filtered["S1"])
  assert any(c.url == pair_up for c in filtered["S2"])
  assert any(c.url == shared_iptv for c in filtered["S4"])
  assert any(c.url == shared_sd for c in filtered["S4"])


def test_dual_polarity_readability_and_strict_tiering() -> None:
  def _metrics(
    *,
    w: int = 200,
    h: int = 80,
    bg_matte: str = "none",
    dk: float = 0.0,
    lt: float = 0.0,
    ch: float = 0.0,
    mono: bool = True,
    from_svg: bool = False,
  ) -> LogoMetrics:
    return LogoMetrics(
      width=w,
      height=h,
      trim_width=w,
      trim_height=h,
      has_alpha=(bg_matte == "none"),
      border_transparent_ratio=1.0 if bg_matte == "none" else 0.0,
      bg_matte="none" if bg_matte == "none" else "white",
      mean_luminance=0.5,
      mean_saturation=0.0 if mono else 0.7,
      dark_ink_ratio=dk,
      light_ink_ratio=lt,
      chromatic_ratio=ch,
      is_monochrome=mono,
      from_svg=from_svg,
    )

  # Dual-polarity black+white logo ink is legible on both themes.
  dual_bw = _metrics(dk=0.55, lt=0.40, ch=0.0, mono=True)
  dual_wb = _metrics(dk=0.40, lt=0.55, ch=0.0, mono=True)
  assert is_readable_on_theme(dual_bw, "dark") is True
  assert is_readable_on_theme(dual_bw, "light") is True
  assert is_readable_on_theme(dual_wb, "dark") is True
  assert is_readable_on_theme(dual_wb, "light") is True
  pure_dark = _metrics(dk=0.90, lt=0.05, ch=0.0, mono=True)
  assert is_readable_on_theme(pure_dark, "dark") is False
  assert is_readable_on_theme(pure_dark, "light") is True

  stored: dict[str, bytes] = {}

  def _store(data: bytes) -> str:
    h = hashlib.sha256(data).hexdigest()[:16]
    stored[h] = data
    return h

  sd_dark_raw = _make_png_bytes(
    (240, 80), bg=(0, 0, 0, 0), fg=(235, 240, 245, 255), margin=8
  )
  sd_light_raw = _make_png_bytes(
    (240, 80), bg=(0, 0, 0, 0), fg=(20, 25, 30, 255), margin=8
  )
  iptv_svg_raw = _make_png_bytes(
    (512, 512), bg=(0, 0, 0, 0), fg=(30, 140, 220, 255), margin=12
  )
  upstream_att_raw = _make_png_bytes(
    (88, 30), bg=(0, 0, 0, 0), fg=(15, 15, 15, 255), margin=4
  )

  sd_dark_norm, m_sd_dark = normalize_and_inspect_image(sd_dark_raw)
  sd_light_norm, m_sd_light = normalize_and_inspect_image(sd_light_raw)
  iptv_norm, m_iptv = normalize_and_inspect_image(iptv_svg_raw)
  up_norm, m_up = normalize_and_inspect_image(upstream_att_raw)

  h_sd_dark = _store(sd_dark_norm)
  h_sd_light = _store(sd_light_norm)
  h_iptv = _store(iptv_norm)
  h_up = _store(up_norm)

  c_sd_dark = LogoCandidate(
    url="https://sd.example/dark.png", source="sd", sd_category="dark"
  )
  c_sd_light = LogoCandidate(
    url="https://sd.example/light.png", source="sd", sd_category="light"
  )
  c_iptv = LogoCandidate(
    url="https://iptv.example/big.svg",
    source="iptv_org",
    fmt_hint="SVG",
    feed_exact=True,
  )
  c_up = LogoCandidate(
    url="https://upstream.example/att.png", source="upstream"
  )

  assets = {
    c_sd_dark.url: CachedAssetEntry(
      url=c_sd_dark.url, status="ok", asset_hash=h_sd_dark, metrics=m_sd_dark
    ),
    c_sd_light.url: CachedAssetEntry(
      url=c_sd_light.url, status="ok", asset_hash=h_sd_light, metrics=m_sd_light
    ),
    c_iptv.url: CachedAssetEntry(
      url=c_iptv.url, status="ok", asset_hash=h_iptv, metrics=m_iptv
    ),
    c_up.url: CachedAssetEntry(
      url=c_up.url, status="ok", asset_hash=h_up, metrics=m_up
    ),
  }

  pair, synth = select_station_logo_pair(
    [c_sd_dark, c_sd_light, c_iptv, c_up],
    assets,
    read_asset_bytes=lambda h: stored.get(h),
    store_asset_bytes=_store,
  )
  assert synth is False
  assert pair.dark_url == f"/logos/{h_sd_dark}.png"
  assert pair.light_url == f"/logos/{h_sd_light}.png"

  # Unreadable SD light + SD white monochrome stays inside Tier 1 & synthesizes.
  sd_white_raw = _make_png_bytes(
    (240, 80), bg=(0, 0, 0, 0), fg=(250, 250, 250, 255), margin=8
  )
  sd_white_norm, m_sd_white = normalize_and_inspect_image(sd_white_raw)
  h_sd_white = _store(sd_white_norm)
  c_sd_white = LogoCandidate(
    url="https://sd.example/white.png", source="sd", sd_category="white"
  )
  c_sd_bad_light = LogoCandidate(
    url="https://sd.example/bad_light.png", source="sd", sd_category="light"
  )
  assets_synth = {
    c_sd_dark.url: assets[c_sd_dark.url],
    c_sd_bad_light.url: CachedAssetEntry(
      url=c_sd_bad_light.url,
      status="ok",
      asset_hash=h_sd_white,
      metrics=m_sd_white,
    ),
    c_sd_white.url: CachedAssetEntry(
      url=c_sd_white.url,
      status="ok",
      asset_hash=h_sd_white,
      metrics=m_sd_white,
    ),
    c_iptv.url: assets[c_iptv.url],
  }
  pair_synth, did_synth = select_station_logo_pair(
    [c_sd_dark, c_sd_bad_light, c_sd_white, c_iptv],
    assets_synth,
    read_asset_bytes=lambda h: stored.get(h),
    store_asset_bytes=_store,
  )
  assert did_synth is True
  assert pair_synth.dark_url == f"/logos/{h_sd_dark}.png"
  assert pair_synth.light_url not in {
    f"/logos/{h_iptv}.png",
    f"/logos/{h_sd_white}.png",
  }


def test_non_sd_pair_consistency() -> None:
  stored: dict[str, bytes] = {}

  def _store(data: bytes) -> str:
    h = hashlib.sha256(data).hexdigest()[:16]
    stored[h] = data
    return h

  both_norm, m_both = normalize_and_inspect_image(
    _make_png_bytes((220, 90), bg=(0, 0, 0, 0), fg=(30, 140, 220, 255))
  )
  mono_w_norm, m_mono_w = normalize_and_inspect_image(
    _make_png_bytes((240, 60), bg=(0, 0, 0, 0), fg=(245, 245, 245, 255))
  )
  matte_w_norm, m_matte_w = normalize_and_inspect_image(
    _make_png_bytes((120, 120), bg=(250, 250, 250, 255), fg=(20, 20, 20, 255))
  )

  h_both = _store(both_norm)
  h_mono_w = _store(mono_w_norm)
  h_matte_w = _store(matte_w_norm)

  c_both = LogoCandidate(
    url="https://iptv.example/color.png", source="iptv_org"
  )
  c_mono_w = LogoCandidate(
    url="https://iptv.example/white.png", source="iptv_org"
  )
  c_matte_w = LogoCandidate(
    url="https://iptv.example/square_matte.png", source="iptv_org"
  )

  assets = {
    c_both.url: CachedAssetEntry(
      url=c_both.url, status="ok", asset_hash=h_both, metrics=m_both
    ),
    c_mono_w.url: CachedAssetEntry(
      url=c_mono_w.url, status="ok", asset_hash=h_mono_w, metrics=m_mono_w
    ),
    c_matte_w.url: CachedAssetEntry(
      url=c_matte_w.url, status="ok", asset_hash=h_matte_w, metrics=m_matte_w
    ),
  }

  # 1. Mutually readable asset is used for BOTH themes identically.
  pair_same, synth_same = select_station_logo_pair(
    [c_both, c_mono_w, c_matte_w],
    assets,
    read_asset_bytes=lambda h: stored.get(h),
    store_asset_bytes=_store,
  )
  assert synth_same is False
  assert pair_same.dark_url == f"/logos/{h_both}.png"
  assert pair_same.light_url == f"/logos/{h_both}.png"

  # 2. Monochrome primary synthesizes opposite theme from same asset rather
  # than switching to an unrelated square matte image on light mode.
  pair_mono, synth_mono = select_station_logo_pair(
    [c_mono_w, c_matte_w],
    assets,
    read_asset_bytes=lambda h: stored.get(h),
    store_asset_bytes=_store,
  )
  assert synth_mono is True
  assert pair_mono.dark_url == f"/logos/{h_mono_w}.png"
  assert pair_mono.light_url != f"/logos/{h_matte_w}.png"
  assert pair_mono.light_url.startswith("/logos/")


@pytest.mark.asyncio
async def test_logo_cache_service_staged_fetching_and_generic_upstream_filter(
  tmp_path: Path,
) -> None:
  color_png = _make_png_bytes(
    (160, 80), bg=(0, 0, 0, 0), fg=(30, 140, 220, 255), margin=12
  )
  dark_matte_png = _make_png_bytes(
    (160, 80), bg=(15, 15, 15, 255), fg=(245, 245, 245, 255), margin=12
  )
  white_png = _make_png_bytes(
    (160, 80), bg=(0, 0, 0, 0), fg=(245, 245, 245, 255), margin=12
  )
  hits: dict[str, int] = {}

  async def _handler(request: web.Request) -> web.StreamResponse:
    p = request.path
    hits[p] = hits.get(p, 0) + 1
    if p == "/sd-missing.png":
      return web.Response(status=404)
    if p == "/sd-synth-dark.png":
      return web.Response(body=dark_matte_png, content_type="image/png")
    if p in {"/sd-bad-light.png", "/sd-white.png"}:
      return web.Response(body=white_png, content_type="image/png")
    return web.Response(body=color_png, content_type="image/png")

  async with MockHttpServer(_handler) as srv:
    svc = LogoCacheService(
      tmp_path / "staged_logos",
      session_factory=srv.session_factory,
    )
    allowed = {("127.0.0.1", srv.port)}
    generic_up = f"{srv.base_url}/upstream-generic.png"
    cands = {
      "S_SD": [
        LogoCandidate(
          url=f"{srv.base_url}/sd-dark.png", source="sd", sd_category="dark"
        ),
        LogoCandidate(
          url=f"{srv.base_url}/sd-light.png", source="sd", sd_category="light"
        ),
        LogoCandidate(
          url=f"{srv.base_url}/sd-white-unused.png",
          source="sd",
          sd_category="white",
        ),
        LogoCandidate(
          url=f"{srv.base_url}/iptv-unused-sd.png", source="iptv_org"
        ),
        LogoCandidate(
          url=f"{srv.base_url}/upstream-unused-sd.png", source="upstream"
        ),
      ],
      "S_SYNTH": [
        LogoCandidate(
          url=f"{srv.base_url}/sd-synth-dark.png",
          source="sd",
          sd_category="dark",
        ),
        LogoCandidate(
          url=f"{srv.base_url}/sd-bad-light.png",
          source="sd",
          sd_category="light",
        ),
        LogoCandidate(
          url=f"{srv.base_url}/sd-white.png", source="sd", sd_category="white"
        ),
        LogoCandidate(
          url=f"{srv.base_url}/iptv-unused-synth.png", source="iptv_org"
        ),
      ],
      "S_IPTV": [
        LogoCandidate(
          url=f"{srv.base_url}/sd-missing.png", source="sd", sd_category="dark"
        ),
        LogoCandidate(
          url=f"{srv.base_url}/iptv-fallback.png", source="iptv_org"
        ),
        LogoCandidate(
          url=f"{srv.base_url}/upstream-unused-iptv.png", source="upstream"
        ),
      ],
      "U_GEN_1": [LogoCandidate(url=generic_up, source="upstream")],
      "U_GEN_2": [LogoCandidate(url=generic_up, source="upstream")],
      "U_GEN_3": [LogoCandidate(url=generic_up, source="upstream")],
      "U_KEEP": [
        LogoCandidate(
          url=f"{srv.base_url}/upstream-unique.png", source="upstream"
        )
      ],
    }

    pairs, stats = await svc.sync_stations(cands, allow_private_origins=allowed)
    assert hits.get("/sd-dark.png") == 1
    assert hits.get("/sd-light.png") == 1
    assert hits.get("/sd-white-unused.png", 0) == 0
    assert hits.get("/iptv-unused-sd.png", 0) == 0
    assert hits.get("/upstream-unused-sd.png", 0) == 0

    assert hits.get("/sd-synth-dark.png") == 1
    assert hits.get("/sd-bad-light.png") == 1
    assert hits.get("/sd-white.png") == 1
    assert hits.get("/iptv-unused-synth.png", 0) == 0

    assert hits.get("/sd-missing.png") == 1
    assert hits.get("/iptv-fallback.png") == 1
    assert hits.get("/upstream-unused-iptv.png", 0) == 0

    assert hits.get("/upstream-generic.png", 0) == 0
    assert hits.get("/upstream-unique.png") == 1

    assert pairs["S_SD"].dark_url.startswith("/logos/")
    assert pairs["S_SYNTH"].light_url.startswith("/logos/")
    assert pairs["S_IPTV"].dark_url == pairs["S_IPTV"].light_url
    assert pairs["U_GEN_1"] == StationLogoPair(dark_url="", light_url="")
    assert pairs["U_KEEP"].dark_url.startswith("/logos/")
    assert stats.synthesized_variants == 1


def test_filter_iptv_org_logos_and_merge_candidates() -> None:
  assert filter_iptv_org_logos([], "East") == []
  l_none = _FakeIptvLogo(url="https://cdn.example/base.png", feed=None)
  l_east = _FakeIptvLogo(url="https://cdn.example/east.png", feed="East")
  l_west = _FakeIptvLogo(url="https://cdn.example/west.png", feed="West")

  assert filter_iptv_org_logos([l_none, l_east, l_west], None) == [l_none]
  assert filter_iptv_org_logos([l_east, l_west], None) == [l_east, l_west]
  assert filter_iptv_org_logos([l_none, l_east, l_west], "East") == [
    l_none,
    l_east,
  ]
  assert filter_iptv_org_logos([l_west], "East") == [l_west]

  merged = merge_logo_candidates(
    [
      LogoCandidate(
        url="https://shared.example/a.png", source="upstream", in_use=False
      ),
      LogoCandidate(url="ftp://skip.example/b.png", source="sd"),
    ],
    [
      LogoCandidate(
        url="https://shared.example/a.png",
        source="sd",
        sd_category="dark",
        in_use=True,
      ),
      LogoCandidate(
        url="https://iptv.example/big.png",
        source="iptv_org",
        width_hint=512,
        height_hint=512,
        feed_exact=True,
      ),
      LogoCandidate(
        url="https://up.example/only.png",
        source="upstream",
        width_hint=512,
        height_hint=512,
      ),
    ],
  )
  assert len(merged) == 3
  assert merged[0].source == "sd" and merged[0].sd_category == "dark"
  # Strict tier order puts `sd` ahead of larger `iptv_org` and `upstream`.
  assert pick_fallback_logo_url(merged) == "https://shared.example/a.png"
  assert pick_fallback_logo_url(merged[1:]) == "https://iptv.example/big.png"


def test_bright_yellow_chromatic_and_inspect_coverage_edges() -> None:
  # Pure bright yellow (#FFFF00, lum=0.928, sat=1.0) counts as chromatic.
  yellow_png = _make_png_bytes(
    (64, 64), bg=(0, 0, 0, 0), fg=(255, 255, 0, 255), margin=8
  )
  _yn, m_yellow = normalize_and_inspect_image(yellow_png)
  assert m_yellow.chromatic_ratio > 0.8
  assert m_yellow.is_monochrome is False

  # 1xN image & translucent-only foreground edge cases
  strip_raw = _make_png_bytes((12, 1), bg=(20, 20, 20, 255), margin=0)
  _sn, m_strip = normalize_and_inspect_image(strip_raw)
  assert m_strip.trim_width == 12 and m_strip.trim_height == 1

  semi_border = Image.new("RGBA", (16, 16), (0, 0, 0, 64))
  _bn, m_semi = normalize_and_inspect_image(
    _png_bytes(semi_border),
  )
  assert m_semi.bg_matte == "badge"

  faint_fg = Image.new("RGBA", (16, 16), (0, 0, 0, 32))
  with pytest.raises(LogoInspectError, match="no visible foreground pixels"):
    normalize_and_inspect_image(_png_bytes(faint_fg))

  # Score variations: tiny logo, svg, badge, mismatched matte, gray SD.
  badge_m = LogoMetrics(
    width=32,
    height=32,
    trim_width=32,
    trim_height=32,
    has_alpha=False,
    border_transparent_ratio=0.0,
    bg_matte="badge",
    mean_luminance=0.5,
    mean_saturation=0.2,
    dark_ink_ratio=0.1,
    light_ink_ratio=0.1,
    chromatic_ratio=0.2,
    is_monochrome=True,
    from_svg=True,
  )
  white_m = LogoMetrics(
    width=120,
    height=60,
    trim_width=120,
    trim_height=60,
    has_alpha=False,
    border_transparent_ratio=0.0,
    bg_matte="white",
    mean_luminance=0.9,
    mean_saturation=0.0,
    dark_ink_ratio=0.1,
    light_ink_ratio=0.9,
    chromatic_ratio=0.0,
    is_monochrome=True,
    from_svg=False,
  )
  assert score_logo_for_theme(
    LogoCandidate(
      url="https://sd.example/b.svg",
      source="sd",
      sd_category="dark",
      in_use=True,
    ),
    badge_m,
    "dark",
  ) > score_logo_for_theme(
    LogoCandidate(
      url="https://sd.example/g.png",
      source="sd",
      sd_category="gray",
      in_use=False,
    ),
    white_m,
    "dark",
  )

  # Default subprocess helper invocation failure surfaces LogoInspectError.
  with pytest.raises(LogoInspectError, match="execution failed"):
    rasterize_svg_bytes(
      b'<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16"/>',
      rasterizer=("rsvg-convert", "/nonexistent/bellhop-rsvg-bin"),
    )

  # Selection branches: cross-category SD, missing mono, aspect penalty.
  stored: dict[str, bytes] = {}

  def _store(data: bytes) -> str:
    h = hashlib.sha256(data).hexdigest()[:16]
    stored[h] = data
    return h

  h_wide_badge = _store(
    normalize_and_inspect_image(
      _make_png_bytes((320, 80), bg=(245, 245, 245, 255), fg=(15, 15, 15, 255))
    )[0]
  )
  m_wide_white = LogoMetrics(
    width=320,
    height=80,
    trim_width=320,
    trim_height=80,
    has_alpha=False,
    border_transparent_ratio=0.0,
    bg_matte="white",
    mean_luminance=0.9,
    mean_saturation=0.0,
    dark_ink_ratio=0.15,
    light_ink_ratio=0.85,
    chromatic_ratio=0.0,
    is_monochrome=False,
  )
  h_wide_dark = _store(
    normalize_and_inspect_image(
      _make_png_bytes((200, 50), bg=(15, 15, 15, 255), fg=(240, 240, 240, 255))
    )[0]
  )
  m_wide_dark = LogoMetrics(
    width=200,
    height=50,
    trim_width=200,
    trim_height=50,
    has_alpha=False,
    border_transparent_ratio=0.0,
    bg_matte="dark",
    mean_luminance=0.1,
    mean_saturation=0.0,
    dark_ink_ratio=0.85,
    light_ink_ratio=0.15,
    chromatic_ratio=0.0,
    is_monochrome=False,
  )
  h_sq_dark = _store(
    normalize_and_inspect_image(
      _make_png_bytes((140, 140), bg=(15, 15, 15, 255), fg=(240, 240, 240, 255))
    )[0]
  )
  m_sq_dark = LogoMetrics(
    width=140,
    height=140,
    trim_width=140,
    trim_height=140,
    has_alpha=False,
    border_transparent_ratio=0.0,
    bg_matte="dark",
    mean_luminance=0.1,
    mean_saturation=0.0,
    dark_ink_ratio=0.85,
    light_ink_ratio=0.15,
    chromatic_ratio=0.0,
    is_monochrome=False,
  )
  # 1) Aspect penalty picks matching wide dark logo over taller square logo.
  c_ww = LogoCandidate(url="https://iptv.example/ww.png", source="iptv_org")
  c_wd = LogoCandidate(url="https://iptv.example/wd.png", source="iptv_org")
  c_sd = LogoCandidate(url="https://iptv.example/sd.png", source="iptv_org")
  aspect_pair, aspect_synth = select_station_logo_pair(
    [c_ww, c_wd, c_sd],
    {
      c_ww.url: CachedAssetEntry(
        url=c_ww.url, status="ok", asset_hash=h_wide_badge, metrics=m_wide_white
      ),
      c_wd.url: CachedAssetEntry(
        url=c_wd.url, status="ok", asset_hash=h_wide_dark, metrics=m_wide_dark
      ),
      c_sd.url: CachedAssetEntry(
        url=c_sd.url, status="ok", asset_hash=h_sq_dark, metrics=m_sq_dark
      ),
    },
    read_asset_bytes=lambda h: stored.get(h),
    store_asset_bytes=_store,
  )
  assert aspect_synth is False
  assert aspect_pair.light_url == f"/logos/{h_wide_badge}.png"
  assert aspect_pair.dark_url == f"/logos/{h_wide_dark}.png"

  # 2) Non-monochrome primary without secondary readable synthesizes mono.
  mono_png = normalize_and_inspect_image(
    _make_png_bytes(
      (32, 32), bg=(0, 0, 0, 0), fg=(240, 240, 240, 255), margin=4
    )
  )[0]
  h_sep_mono = _store(mono_png)
  m_pastel_dark = LogoMetrics(
    width=200,
    height=50,
    trim_width=200,
    trim_height=50,
    has_alpha=True,
    border_transparent_ratio=1.0,
    bg_matte="none",
    mean_luminance=0.80,
    mean_saturation=0.30,
    dark_ink_ratio=0.0,
    light_ink_ratio=0.70,
    chromatic_ratio=0.20,
    is_monochrome=False,
  )
  c_matte_big = LogoCandidate(
    url="https://iptv.example/big_pastel.png", source="iptv_org"
  )
  c_mono_small = LogoCandidate(
    url="https://iptv.example/small_mono.png",
    source="iptv_org",
    in_use=False,
  )
  sep_assets = {
    c_matte_big.url: CachedAssetEntry(
      url=c_matte_big.url,
      status="ok",
      asset_hash=h_wide_dark,
      metrics=m_pastel_dark,
    ),
    c_mono_small.url: CachedAssetEntry(
      url=c_mono_small.url,
      status="ok",
      asset_hash=h_sep_mono,
      metrics=LogoMetrics(
        width=32,
        height=32,
        trim_width=32,
        trim_height=32,
        has_alpha=True,
        border_transparent_ratio=1.0,
        bg_matte="none",
        mean_luminance=0.95,
        mean_saturation=0.0,
        dark_ink_ratio=0.0,
        light_ink_ratio=1.0,
        chromatic_ratio=0.0,
        is_monochrome=True,
      ),
    ),
  }
  sep_pair, sep_synth = select_station_logo_pair(
    [c_matte_big, c_mono_small],
    sep_assets,
    read_asset_bytes=lambda h: stored.get(h),
    store_asset_bytes=_store,
  )
  assert sep_synth is True
  assert sep_pair.dark_url == f"/logos/{h_wide_dark}.png"
  assert sep_pair.light_url.startswith("/logos/")
  assert sep_pair.light_url != f"/logos/{h_sep_mono}.png"
  no_synth_pair, no_synth_flag = select_station_logo_pair(
    [c_matte_big, c_mono_small],
    sep_assets,
    read_asset_bytes=lambda h: stored.get(h),
    store_asset_bytes=_store,
    allow_synthesize=False,
  )
  assert no_synth_flag is False
  assert no_synth_pair.dark_url == f"/logos/{h_wide_dark}.png"

  # 3) Cross-category SD fallback and missing monochrome bytes fallback.
  c_sd_d = LogoCandidate(
    url="https://sd.example/d.png", source="sd", sd_category="dark"
  )
  c_sd_l = LogoCandidate(
    url="https://sd.example/l.png", source="sd", sd_category="light"
  )
  sd_cross_assets = {
    c_sd_d.url: CachedAssetEntry(
      url=c_sd_d.url, status="ok", asset_hash=h_wide_badge, metrics=m_wide_white
    ),
    c_sd_l.url: CachedAssetEntry(
      url=c_sd_l.url, status="ok", asset_hash=h_wide_dark, metrics=m_wide_dark
    ),
  }
  cross_pair, _ = select_station_logo_pair(
    [c_sd_d, c_sd_l],
    sd_cross_assets,
    read_asset_bytes=lambda h: stored.get(h),
    store_asset_bytes=_store,
  )
  assert cross_pair == StationLogoPair(
    dark_url=f"/logos/{h_wide_dark}.png", light_url=f"/logos/{h_wide_badge}.png"
  )
  # Only white-matte SD asset + missing mono bytes -> falls back without crash.
  sd_missing_pair, sd_missing_synth = select_station_logo_pair(
    [c_sd_l],
    {
      c_sd_l.url: CachedAssetEntry(
        url=c_sd_l.url,
        status="ok",
        asset_hash=h_wide_badge,
        metrics=m_wide_white,
      )
    },
    read_asset_bytes=lambda _h: None,
    store_asset_bytes=_store,
    allow_synthesize=True,
  )
  assert sd_missing_synth is False
  assert sd_missing_pair.dark_url == f"/logos/{h_wide_badge}.png"


def _png_bytes(img: Image.Image) -> bytes:
  buf = BytesIO()
  img.save(buf, format="PNG")
  return buf.getvalue()


@pytest.mark.asyncio
async def test_logo_cache_service_transient_errors_svg_and_corrupt_index(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  png_ok = _make_png_bytes(
    (100, 50), bg=(0, 0, 0, 0), fg=(30, 140, 220, 255), margin=8
  )
  svg_body = b'<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64"/>'
  monkeypatch.setattr(
    "bellhop.logos.inspect.rasterize_svg_bytes", lambda *_a, **_kw: png_ok
  )
  mode = {"transient": "ok", "permanent_404": False, "last_mod": False}
  progress_calls: list[tuple[int, int, str]] = []

  async def _handler(request: web.Request) -> web.StreamResponse:
    p = request.path
    if p == "/icon.svg":
      return web.Response(body=svg_body, content_type="image/svg+xml")
    if p == "/stream-empty-chunk.png":
      resp = web.StreamResponse(
        status=200, headers={"Content-Type": "image/png"}
      )
      await resp.prepare(request)
      await resp.write(png_ok[:20])
      await resp.write(b"")
      await resp.write(png_ok[20:])
      await resp.write_eof()
      return resp
    if p == "/lastmod.png":
      if mode["last_mod"] and "If-Modified-Since" in request.headers:
        return web.Response(status=304)
      return web.Response(
        body=png_ok,
        content_type="image/png",
        headers={"Last-Modified": "Wed, 01 Jan 2025 00:00:00 GMT"},
      )
    if p == "/flaky.png":
      st = mode["transient"]
      if st == "503":
        return web.Response(status=503)
      if st == "429":
        return web.Response(status=429, headers={"Retry-After": "0.05"})
      if st == "drop":
        assert request.transport is not None
        request.transport.close()
        return web.Response(status=200)
      if mode["permanent_404"]:
        return web.Response(status=404)
      return web.Response(body=png_ok, content_type="image/png")
    return web.Response(status=404)

  async with MockHttpServer(_handler) as srv:
    now_box = {"t": 1000.0}
    svc = LogoCacheService(
      tmp_path / "svc_resilience",
      config=LogoSyncConfig(refresh_days=5.0, retry_failed_hours=2.0),
      session_factory=srv.session_factory,
      clock=lambda: now_box["t"],
    )
    allowed = {("127.0.0.1", srv.port)}

    # Uninitialized cache edge checks
    assert svc._asset_exists("bad") is False
    assert svc._read_asset_bytes("bad") is None
    assert svc._read_asset_bytes("0" * 16) is None
    assert svc._prune_orphans({}, set(), set()) == 0

    # Corrupt / mismatched index payloads return {}
    svc.logos_dir.mkdir(parents=True, exist_ok=True)
    svc.index_path.write_text('{"schema_version": 99}', encoding="utf-8")
    assert svc._load_index() == {}
    svc.index_path.write_text(
      '{"schema_version": 1, "entries": "bad"}', encoding="utf-8"
    )
    assert svc._load_index() == {}
    svc.index_path.write_text(
      '{"schema_version": 1, "entries": {"k": {"url": ""}}}', encoding="utf-8"
    )
    assert svc._load_index() == {}

    cands = {
      "S_FLAKY": [LogoCandidate(url=f"{srv.base_url}/flaky.png", source="sd")],
      "S_SVG": [
        LogoCandidate(url=f"{srv.base_url}/icon.svg", source="iptv_org")
      ],
      "S_LM": [
        LogoCandidate(url=f"{srv.base_url}/lastmod.png", source="iptv_org")
      ],
      "S_CHUNK": [
        LogoCandidate(
          url=f"{srv.base_url}/stream-empty-chunk.png", source="iptv_org"
        )
      ],
    }
    p1, st1 = await svc.sync_stations(
      cands,
      allow_private_origins=allowed,
      on_progress=lambda d, tot, u: progress_calls.append((d, tot, u)),
    )
    assert st1.downloaded == 4
    assert st1.svg_rasterized == 1
    assert len(progress_calls) == 4
    cached_hash = p1["S_FLAKY"].dark_url[len("/logos/") : -4]
    cached_file = svc._asset_path(cached_hash)
    assert cached_file.is_file()

    # Last-Modified 304 check + transient refresh errors retain known-good PNG!
    mode["last_mod"] = True
    for err_kind in ("503", "429", "drop"):
      mode["transient"] = err_kind
      now_box["t"] += 100.0
      p_t, st_t = await svc.sync_stations(
        cands, force_refresh=True, allow_private_origins=allowed
      )
      assert st_t.failed == 1
      assert st_t.not_modified == 1  # S_LM returned 304 via Last-Modified
      assert p_t["S_FLAKY"].dark_url == p1["S_FLAKY"].dark_url
      assert cached_file.is_file()

    # Cooldown skips network while still serving cached PNG; later recovers!
    p_cd, st_cd = await svc.sync_stations(
      {"S_FLAKY": cands["S_FLAKY"]}, allow_private_origins=allowed
    )
    assert st_cd.failed == 1
    assert p_cd["S_FLAKY"].dark_url == p1["S_FLAKY"].dark_url

    now_box["t"] += 3 * 3600.0
    mode["transient"] = "ok"
    p_rec, st_rec = await svc.sync_stations(
      {"S_FLAKY": cands["S_FLAKY"]}, allow_private_origins=allowed
    )
    assert st_rec.downloaded == 1
    assert svc._load_index()[cands["S_FLAKY"][0].url].error == ""

    # Permanent 404 evicts the previously cached PNG on refresh.
    mode["permanent_404"] = True
    p_gone, st_gone = await svc.sync_stations(
      {"S_FLAKY": cands["S_FLAKY"]},
      force_refresh=True,
      allow_private_origins=allowed,
    )
    assert st_gone.failed == 1
    assert p_gone["S_FLAKY"].dark_url == cands["S_FLAKY"][0].url


@pytest.mark.asyncio
async def test_pipeline_sync_skips_unmatched_and_hides_generic_upstream(
  tmp_path: Path,
) -> None:
  from bellhop.config import load_config
  from bellhop.pipeline.iptv_org import IptvOrgStore
  from bellhop.pipeline.runner import PipelineRunner, PipelineRunOptions
  from tests.conftest import (
    TEST_PASSWORD_HASH,
    make_mini_iptv_org_dir,
    write_mock_sd_snapshot,
  )

  color_png = _make_png_bytes(
    (120, 60), bg=(0, 0, 0, 0), fg=(30, 140, 220, 255), margin=8
  )
  hits: dict[str, int] = {}

  async def _handler(request: web.Request) -> web.StreamResponse:
    p = request.path
    hits[p] = hits.get(p, 0) + 1
    return web.Response(body=color_png, content_type="image/png")

  async with MockHttpServer(_handler) as srv:
    base = srv.base_url
    state_dir = tmp_path / "state"
    generic_icon = f"{base}/generic_att.png"
    catalog_path = tmp_path / "catalog.json"
    catalog_path.write_text(
      json.dumps(
        [
          {
            "stream_id": 1001,
            "name": "US: Alpha Net",
            "category_id": "1",
            "stream_icon": generic_icon,
            "num": 1,
          },
          {
            "stream_id": 1002,
            "name": "US: Beta Net",
            "category_id": "1",
            "stream_icon": generic_icon,
            "num": 2,
          },
          {
            "stream_id": 1003,
            "name": "US: Gamma Net",
            "category_id": "1",
            "stream_icon": generic_icon,
            "num": 3,
          },
          {
            "stream_id": 1004,
            "name": "US: Delta Net",
            "category_id": "1",
            "stream_icon": f"{base}/unique_up.png",
            "num": 4,
          },
        ]
      ),
      encoding="utf-8",
    )
    # Multi-lineup SD snapshots: S101 has SD logo; S102/S103 have only generic
    # upstream icons; S999 is unmatched and has an SD logo that must not fetch.
    stations_l1 = [
      {
        "stationID": "10101",
        "name": "Alpha Net",
        "callsign": "ALPH",
        "broadcastLanguage": ["en"],
      },
      {
        "stationID": "10102",
        "name": "Beta Net",
        "callsign": "BETA",
        "broadcastLanguage": ["en"],
      },
      {
        "stationID": "10103",
        "name": "Gamma Net",
        "callsign": "GAMM",
        "broadcastLanguage": ["en"],
      },
      {
        "stationID": "99999",
        "name": "Unmatched QQQ",
        "callsign": "UQQQ",
        "broadcastLanguage": ["en"],
        "stationLogo": [
          {"URL": f"{base}/unmatched_sd.png", "category": "Dark"}
        ],
      },
    ]
    stations_l2 = [
      {
        "stationID": "10101",
        "name": "Alpha Net",
        "callsign": "ALPH",
        "broadcastLanguage": ["en"],
        "stationLogo": [
          {"URL": f"{base}/shared_sd_dark.png", "category": "Dark"}
        ],
      },
      {
        "stationID": "10104",
        "name": "Delta Net",
        "callsign": "DELT",
        "broadcastLanguage": ["fr"],
      },
    ]
    write_mock_sd_snapshot(
      state_dir,
      {
        "lineup": "CAN-LINEUP1-X",
        "metadata": {"lineup": "CAN-LINEUP1-X", "name": "L1"},
        "stations": stations_l1,
        "map": [
          {"stationID": "10101", "channel": "10"},
          {"stationID": "10102", "channel": "11"},
          {"stationID": "10103", "channel": "12"},
          {"stationID": "99999", "channel": "99"},
        ],
      },
    )
    write_mock_sd_snapshot(
      state_dir,
      {
        "lineup": "CAN-LINEUP2-X",
        "metadata": {"lineup": "CAN-LINEUP2-X", "name": "L2"},
        "stations": stations_l2,
        "map": [
          {"stationID": "10101", "channel": "20"},
          {"stationID": "10104", "channel": "24"},
        ],
      },
    )

    creds_path = tmp_path / "credentials.yaml"
    creds_path.write_text(
      f"""\
accounts:
  pipe:
    email: "pipe@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    upstream_username: "u"
    upstream_password: "pw"
    pipeline: true
""",
      encoding="utf-8",
    )
    iptv_store = IptvOrgStore(
      make_mini_iptv_org_dir(
        tmp_path / "iptv_org",
        extra_channels=[
          {
            "id": "AlphaNet.us",
            "name": "Alpha Net",
            "country": "US",
            "categories": ["general"],
          },
          {
            "id": "BetaNet.us",
            "name": "Beta Net",
            "country": "US",
            "categories": ["general"],
          },
          {
            "id": "GammaNet.us",
            "name": "Gamma Net",
            "country": "US",
            "categories": ["general"],
          },
          {
            "id": "DeltaNet.ca",
            "name": "Delta Net",
            "country": "CA",
            "categories": ["general"],
          },
        ],
        extra_feeds=[
          {
            "channel": "AlphaNet.us",
            "id": "Main",
            "name": "Main",
            "is_main": True,
            "broadcast_area": ["c/US"],
            "languages": ["eng"],
          },
          {
            "channel": "BetaNet.us",
            "id": "Main",
            "name": "Main",
            "is_main": True,
            "broadcast_area": ["c/US"],
            "languages": ["eng"],
          },
          {
            "channel": "GammaNet.us",
            "id": "Main",
            "name": "Main",
            "is_main": True,
            "broadcast_area": ["c/US"],
            "languages": ["eng"],
          },
          {
            "channel": "DeltaNet.ca",
            "id": "Main",
            "name": "Main",
            "is_main": True,
            "broadcast_area": ["c/CA"],
            "languages": ["fra", "eng"],
          },
        ],
      )
    )

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
      f"""\
credentials_file: "{creds_path}"
paths:
  state_dir: "{state_dir}"
  cache_dir: "{tmp_path / "cache"}"
  seed_json: "{catalog_path}"
  xtream_output_dir: "{tmp_path / "output" / "xtream"}"
upstream_xtream:
  server_url: "{base}"
pipeline:
  default_lineup: "l1"
  lineups:
    l1:
      lineup_id: "CAN-LINEUP1-X"
    l2:
      lineup_id: "CAN-LINEUP2-X"
  epg:
    verify: false
""",
      encoding="utf-8",
    )

    res = await PipelineRunner(
      load_config(cfg_path),
      iptv_org_store=iptv_store,
      logo_session_factory=srv.session_factory,
    ).run(PipelineRunOptions(skip_phases=["validate"]))
    assert res.logo_sync_stats is not None

    # Unmatched station logo & generic 3x upstream icon must NOT be fetched.
    assert hits.get("/unmatched_sd.png", 0) == 0
    assert hits.get("/generic_att.png", 0) == 0
    # Station 10101 merges SD logo from L2; SRC gets unique upstream icon.
    assert hits.get("/shared_sd_dark.png") == 1
    assert hits.get("/unique_up.png") == 1

    l1_streams = json.loads(
      (
        tmp_path / "output" / "xtream" / "l1" / "get_live_streams.json"
      ).read_text(encoding="utf-8")
    )
    by_num = {s["num"]: s for s in l1_streams}
    assert by_num[10]["stream_icon"].startswith("/logos/")
    # Generic upstream stations keep empty `stream_icon` (no raw URL leak!).
    assert by_num[11]["stream_icon"] == ""
    assert by_num[12]["stream_icon"] == ""
    assert by_num[11]["guide"]["official_logo_dark"] == ""
    assert by_num[11]["guide"]["official_logo_light"] == ""

    l2_streams = json.loads(
      (
        tmp_path / "output" / "xtream" / "l2" / "get_live_streams.json"
      ).read_text(encoding="utf-8")
    )
    by_num2 = {s["num"]: s for s in l2_streams}
    assert by_num2[20]["stream_icon"] == by_num[10]["stream_icon"]
    assert by_num2[24]["stream_icon"].startswith("/logos/")

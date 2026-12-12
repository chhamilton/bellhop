"""Pillow pixel inspection, SVG rasterization, and theme variant scoring."""

from __future__ import annotations

import colorsys
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from io import BytesIO
from pathlib import Path
from typing import cast

from PIL import Image, ImageOps, UnidentifiedImageError

from bellhop.logos.models import (
  ASSET_FILENAME_RE,
  LOGO_ROUTE_PREFIX,
  BgMatteKind,
  CachedAssetEntry,
  LogoCandidate,
  LogoMetrics,
  LogoSource,
  LogoTheme,
  StationLogoPair,
  pick_fallback_logo_url,
)

MAX_LOGO_BYTES = 5 * 1024 * 1024
MAX_SVG_BYTES = 1 * 1024 * 1024
MAX_DECODE_DIM = 8192

_FORMAT_RANK: dict[str, int] = {"PNG": 4, "WEBP": 3, "JPEG": 2, "JPG": 2}
_SOURCE_TIER_ORDER: tuple[LogoSource, ...] = ("sd", "iptv_org", "upstream")
_SYNTH_RGB: dict[LogoTheme, tuple[int, int, int]] = {
  "dark": (241, 245, 249),
  "light": (15, 23, 42),
}

RgbaPixel = tuple[int, int, int, int]
SubprocessRunner = Callable[
  [list[str], bytes, float], subprocess.CompletedProcess[bytes]
]
_ValidLogo = tuple[LogoCandidate, CachedAssetEntry, LogoMetrics]


class LogoInspectError(ValueError):
  """Raised when a logo payload is corrupt, unsafe, or unrenderable."""


def is_svg_payload(data: bytes, content_type: str = "", url: str = "") -> bool:
  """Return `True` when headers, extension, or leading bytes look like SVG."""
  ctype = content_type.split(";", 1)[0].strip().lower()
  if "svg" in ctype:
    return True
  path_low = url.split("?", 1)[0].lower()
  if path_low.endswith(".svg"):
    return True
  head = data[:512].lstrip().lower()
  return head.startswith(b"<svg") or (
    head.startswith(b"<?xml") and b"<svg" in head
  )


def validate_svg_payload(svg_bytes: bytes) -> None:
  """Verify SVG size and reject forbidden XXE/file entity patterns."""
  if not svg_bytes:
    raise LogoInspectError("Empty SVG logo payload.")
  if len(svg_bytes) > MAX_SVG_BYTES:
    raise LogoInspectError(
      f"SVG logo exceeds {MAX_SVG_BYTES} byte safety limit."
    )
  low = svg_bytes.lower()
  if b"<!entity" in low:
    raise LogoInspectError("SVG logo contains forbidden <!ENTITY declaration.")
  if b"file://" in low:
    raise LogoInspectError("SVG logo contains forbidden file:// reference.")
  if b"<svg" not in low:
    raise LogoInspectError("Payload lacks an <svg> root element.")


def find_svg_rasterizer() -> tuple[str, str] | None:
  """Locate an installed SVG-to-PNG CLI tool (`rsvg-convert` or `resvg`)."""
  for name in ("rsvg-convert", "resvg"):
    found = shutil.which(name)
    if found:
      return name, found
  return None


def _default_subprocess_run(
  cmd: list[str], stdin_bytes: bytes, timeout_sec: float
) -> subprocess.CompletedProcess[bytes]:
  return subprocess.run(
    cmd,
    input=stdin_bytes,
    capture_output=True,
    timeout=timeout_sec,
    check=False,
  )


def rasterize_svg_bytes(
  svg_bytes: bytes,
  *,
  max_dim: int = 512,
  timeout_sec: float = 10.0,
  rasterizer: tuple[str, str] | None = None,
  runner: SubprocessRunner | None = None,
) -> bytes:
  """Render validated `svg_bytes` to PNG via `rsvg-convert` or `resvg`."""
  validate_svg_payload(svg_bytes)
  resolved = rasterizer or find_svg_rasterizer()
  if resolved is None:
    raise LogoInspectError(
      "No SVG rasterizer (rsvg-convert or resvg) installed."
    )
  tool, binary = resolved
  run_fn = runner or _default_subprocess_run
  dim = max(16, max_dim)

  try:
    if tool == "rsvg-convert":
      proc = run_fn(
        [binary, "-w", str(dim), "--keep-aspect-ratio", "-f", "png"],
        svg_bytes,
        timeout_sec,
      )
      if proc.returncode != 0 or not proc.stdout:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        raise LogoInspectError(
          f"rsvg-convert failed (rc={proc.returncode}): {detail[:160]}"
        )
      return proc.stdout

    with tempfile.TemporaryDirectory(prefix="bellhop-svg-") as tmp_dir:
      in_path = Path(tmp_dir) / "logo.svg"
      out_path = Path(tmp_dir) / "logo.png"
      in_path.write_bytes(svg_bytes)
      proc = run_fn(
        [binary, "-w", str(dim), str(in_path), str(out_path)],
        b"",
        timeout_sec,
      )
      if proc.returncode != 0 or not out_path.is_file():
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        raise LogoInspectError(
          f"{tool} failed (rc={proc.returncode}): {detail[:160]}"
        )
      return out_path.read_bytes()
  except subprocess.TimeoutExpired as exc:
    raise LogoInspectError(f"{tool} timed out after {timeout_sec}s.") from exc
  except OSError as exc:
    raise LogoInspectError(f"{tool} execution failed: {exc}") from exc


def _rgb_lum_sat(r: int, g: int, b: int) -> tuple[float, float]:
  rf, gf, bf = r / 255.0, g / 255.0, b / 255.0
  lum = 0.2126 * rf + 0.7152 * gf + 0.0722 * bf
  # Treat tiny RGB spread near black/white (e.g. #0f1419) as neutral.
  if max(r, g, b) - min(r, g, b) <= 12:
    return lum, 0.0
  _h, sat, _v = colorsys.rgb_to_hsv(rf, gf, bf)
  return lum, sat


def _flat_rgba(img: Image.Image) -> Sequence[RgbaPixel]:
  getter = getattr(img, "get_flattened_data", None)
  data = getter() if callable(getter) else img.getdata()
  return cast(Sequence[RgbaPixel], data)


def _extract_border_pixels(img: Image.Image) -> list[RgbaPixel]:
  w, h = img.size
  strips = [img.crop((0, 0, w, 1))]
  if h > 1:
    strips.append(img.crop((0, h - 1, w, h)))
  if h > 2 and w > 1:
    strips.append(img.crop((0, 1, 1, h - 1)))
    strips.append(img.crop((w - 1, 1, w, h - 1)))
  pixels: list[RgbaPixel] = []
  for strip in strips:
    pixels.extend(_flat_rgba(strip))
  return pixels


def _classify_bg_matte(img: Image.Image) -> tuple[bool, float, BgMatteKind]:
  border = _extract_border_pixels(img)
  if not border:
    return False, 0.0, "badge"
  transparent = sum(1 for _r, _g, _b, a in border if a < 16)
  border_ratio = transparent / len(border)
  if border_ratio >= 0.15:
    return True, border_ratio, "none"

  opaque = [(r, g, b) for r, g, b, a in border if a >= 200]
  if not opaque:
    return False, border_ratio, "badge"
  white_hits = 0
  dark_hits = 0
  for r, g, b in opaque:
    lum, sat = _rgb_lum_sat(r, g, b)
    if sat < 0.12 and lum > 0.85:
      white_hits += 1
    elif sat < 0.12 and lum < 0.18:
      dark_hits += 1
  if white_hits / len(opaque) >= 0.75:
    return False, border_ratio, "white"
  if dark_hits / len(opaque) >= 0.75:
    return False, border_ratio, "dark"
  return False, border_ratio, "badge"


def normalize_and_inspect_image(
  raw_bytes: bytes,
  *,
  content_type: str = "",
  url: str = "",
  max_dim: int = 512,
  svg_rasterize: bool = True,
  svg_rasterizer: tuple[str, str] | None = None,
  svg_runner: SubprocessRunner | None = None,
) -> tuple[bytes, LogoMetrics]:
  """Decode, trim, scale, inspect pixels, and re-encode as normalized PNG."""
  if not raw_bytes:
    raise LogoInspectError("Empty logo payload.")
  if len(raw_bytes) > MAX_LOGO_BYTES:
    raise LogoInspectError(f"Logo payload exceeds {MAX_LOGO_BYTES} byte limit.")

  from_svg = False
  decode_bytes = raw_bytes
  if is_svg_payload(raw_bytes, content_type=content_type, url=url):
    if not svg_rasterize:
      raise LogoInspectError("SVG rasterization is disabled.")
    decode_bytes = rasterize_svg_bytes(
      raw_bytes,
      max_dim=max_dim,
      rasterizer=svg_rasterizer,
      runner=svg_runner,
    )
    from_svg = True

  try:
    with Image.open(BytesIO(decode_bytes)) as opened:
      orig_w, orig_h = opened.size
      if orig_w <= 0 or orig_h <= 0:
        raise LogoInspectError("Image has zero width or height.")
      if orig_w > MAX_DECODE_DIM or orig_h > MAX_DECODE_DIM:
        raise LogoInspectError(
          f"Image dimensions {orig_w}x{orig_h} exceed {MAX_DECODE_DIM}px cap."
        )
      opened.load()
      oriented = ImageOps.exif_transpose(opened)
      rgba = oriented.convert("RGBA")
  except (
    Image.DecompressionBombError,
    UnidentifiedImageError,
    OSError,
    SyntaxError,
    ValueError,
  ) as exc:
    if isinstance(exc, LogoInspectError):
      raise
    raise LogoInspectError(f"Unrecognized or corrupt image: {exc}") from exc

  orig_w, orig_h = rgba.size
  has_alpha, border_ratio, bg_matte = _classify_bg_matte(rgba)

  alpha_mask = rgba.getchannel("A").point(lambda a: 255 if a >= 8 else 0)
  bbox = alpha_mask.getbbox()
  if bbox is None:
    raise LogoInspectError("Logo image is completely transparent.")
  cropped = rgba.crop(bbox)

  bound = max(16, max_dim)
  cw, ch = cropped.size
  if max(cw, ch) > bound:
    scale = bound / float(max(cw, ch))
    nw = max(1, round(cw * scale))
    nh = max(1, round(ch * scale))
    cropped = cropped.resize((nw, nh), Image.Resampling.LANCZOS)
  trim_w, trim_h = cropped.size

  sample = cropped.copy()
  sample.thumbnail((128, 128), Image.Resampling.BILINEAR)
  fg_pixels = [px for px in _flat_rgba(sample) if px[3] >= 64]
  if not fg_pixels:
    raise LogoInspectError("Logo has no visible foreground pixels.")

  lum_sum = 0.0
  sat_sum = 0.0
  dark_cnt = 0
  light_cnt = 0
  chrom_cnt = 0
  for r, g, b, _a in fg_pixels:
    lum, sat = _rgb_lum_sat(r, g, b)
    lum_sum += lum
    sat_sum += sat
    if lum < 0.28 and sat < 0.35:
      dark_cnt += 1
    elif lum > 0.78 and sat < 0.35:
      light_cnt += 1
    if sat >= 0.35 and 0.15 <= lum <= (0.96 if sat >= 0.50 else 0.88):
      chrom_cnt += 1

  n = float(len(fg_pixels))
  mean_lum = lum_sum / n
  mean_sat = sat_sum / n
  dark_ratio = dark_cnt / n
  light_ratio = light_cnt / n
  chrom_ratio = chrom_cnt / n
  is_mono = chrom_ratio < 0.12 and mean_sat < 0.18

  out_buf = BytesIO()
  cropped.save(out_buf, format="PNG", optimize=True)
  metrics = LogoMetrics(
    width=orig_w,
    height=orig_h,
    trim_width=trim_w,
    trim_height=trim_h,
    has_alpha=has_alpha,
    border_transparent_ratio=round(border_ratio, 4),
    bg_matte=bg_matte,
    mean_luminance=round(mean_lum, 4),
    mean_saturation=round(mean_sat, 4),
    dark_ink_ratio=round(dark_ratio, 4),
    light_ink_ratio=round(light_ratio, 4),
    chromatic_ratio=round(chrom_ratio, 4),
    is_monochrome=is_mono,
    from_svg=from_svg,
  )
  return out_buf.getvalue(), metrics


def synthesize_monochrome_variant(
  png_bytes: bytes, *, target_theme: LogoTheme
) -> bytes:
  """Recolor a transparent monochrome PNG's RGB ink for `target_theme`."""
  with Image.open(BytesIO(png_bytes)) as opened:
    rgba = opened.convert("RGBA")
    sample = rgba.copy()
    sample.thumbnail((128, 128), Image.Resampling.BILINEAR)
    fg_lums = [
      _rgb_lum_sat(r, g, b)[0] for r, g, b, a in _flat_rgba(sample) if a >= 64
    ]
    if fg_lums and (max(fg_lums) - min(fg_lums)) > 0.25:
      # Multi-tone monochrome (e.g. black badge + white text): invert tone ramp.
      lut = [round(241 - (i / 255.0) * 226) for i in range(256)]
      r_ch, g_ch, b_ch, alpha = rgba.split()
      recolored = Image.merge(
        "RGBA",
        (r_ch.point(lut), g_ch.point(lut), b_ch.point(lut), alpha),
      )
    else:
      alpha = rgba.getchannel("A")
      recolored = Image.new("RGBA", rgba.size, (*_SYNTH_RGB[target_theme], 255))
      recolored.putalpha(alpha)
    buf = BytesIO()
    recolored.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def is_readable_on_theme(metrics: LogoMetrics, theme: LogoTheme) -> bool:
  """Return `True` when `metrics` should render legibly against `theme` bg."""
  if theme == "dark":
    if metrics.bg_matte == "white":
      return False
    return not (
      metrics.bg_matte == "none"
      and metrics.dark_ink_ratio > 0.50
      and metrics.chromatic_ratio < 0.25
      and metrics.light_ink_ratio < 0.15
    )
  if metrics.bg_matte == "dark":
    return False
  return not (
    metrics.bg_matte == "none"
    and metrics.light_ink_ratio > 0.50
    and metrics.chromatic_ratio < 0.25
    and metrics.dark_ink_ratio < 0.15
  )


def score_logo_for_theme(
  cand: LogoCandidate, metrics: LogoMetrics, theme: LogoTheme
) -> float:
  """Score one inspected cached asset for display on `theme` backgrounds."""
  score = 0.0
  readable = is_readable_on_theme(metrics, theme)
  score += 120.0 if readable else -120.0

  if metrics.bg_matte == "none":
    score += 40.0
  elif metrics.bg_matte == "badge":
    score += 18.0
  elif metrics.bg_matte == theme or (
    metrics.bg_matte == "white" and theme == "light"
  ):
    score += 6.0
  else:
    score -= 35.0

  if theme == "dark":
    if metrics.bg_matte == "none":
      score += 20.0 * metrics.light_ink_ratio
      score -= 45.0 * metrics.dark_ink_ratio
  else:
    if metrics.bg_matte == "none":
      score += 20.0 * metrics.dark_ink_ratio
      score -= 45.0 * metrics.light_ink_ratio

  if not metrics.is_monochrome and readable:
    score += 24.0 + 10.0 * metrics.chromatic_ratio

  bounded_area = min(metrics.trim_width, 512) * min(metrics.trim_height, 512)
  score += min(25.0, bounded_area / (512.0 * 512.0) * 25.0)
  if max(metrics.trim_width, metrics.trim_height) < 48:
    score -= 30.0

  if metrics.from_svg:
    score += 12.0
  else:
    score += _FORMAT_RANK.get(cand.fmt_hint, 2) * 1.5
  if cand.in_use:
    score += 6.0
  if cand.feed_exact:
    score += 4.0
  if cand.source == "sd":
    if cand.sd_category == theme:
      score += 25.0
    elif cand.sd_category in {"white", "gray"}:
      score -= 4.0
  return round(score, 4)


def _asset_url(entry: CachedAssetEntry) -> str:
  return f"{LOGO_ROUTE_PREFIX}{entry.asset_hash}.png"


def _aspect_penalty(m1: LogoMetrics, m2: LogoMetrics) -> float:
  ar1 = max(1, m1.trim_width) / max(1, m1.trim_height)
  ar2 = max(1, m2.trim_width) / max(1, m2.trim_height)
  ratio = max(ar1 / ar2, ar2 / ar1)
  return min(30.0, max(0.0, ratio - 1.15) * 20.0)


def _best_scored(
  items: Sequence[_ValidLogo],
  theme: LogoTheme,
  *,
  aspect_ref: LogoMetrics | None = None,
) -> _ValidLogo:
  return max(
    items,
    key=lambda item: (
      score_logo_for_theme(item[0], item[2], theme)
      - (
        _aspect_penalty(item[2], aspect_ref) if aspect_ref is not None else 0.0
      )
    ),
  )


def _pick_best_mono_for_synthesis(
  items: Sequence[_ValidLogo],
) -> _ValidLogo | None:
  mono_cands = [
    item
    for item in items
    if item[2].bg_matte == "none" and item[2].is_monochrome
  ]
  if not mono_cands:
    return None
  return max(
    mono_cands,
    key=lambda item: (
      1 if (item[0].source == "sd" and item[0].sd_category == "white") else 0,
      min(item[2].trim_width, 512) * min(item[2].trim_height, 512),
      1 if item[0].in_use else 0,
      1 if item[0].feed_exact else 0,
    ),
  )


def _synthesize_from_entry(
  entry: CachedAssetEntry,
  theme: LogoTheme,
  *,
  read_asset_bytes: Callable[[str], bytes | None],
  store_asset_bytes: Callable[[bytes], str],
) -> str:
  raw_png = read_asset_bytes(entry.asset_hash)
  if raw_png is None:
    return ""
  synth_png = synthesize_monochrome_variant(raw_png, target_theme=theme)
  synth_hash = store_asset_bytes(synth_png)
  return f"{LOGO_ROUTE_PREFIX}{synth_hash}.png"


def _try_synthesize_best(
  items: Sequence[_ValidLogo],
  theme: LogoTheme,
  *,
  allow_synthesize: bool,
  read_asset_bytes: Callable[[str], bytes | None],
  store_asset_bytes: Callable[[bytes], str],
) -> str:
  if not allow_synthesize:
    return ""
  mono = _pick_best_mono_for_synthesis(items)
  if mono is None:
    return ""
  return _synthesize_from_entry(
    mono[1],
    theme,
    read_asset_bytes=read_asset_bytes,
    store_asset_bytes=store_asset_bytes,
  )


def _select_sd_pair(
  tier_valid: Sequence[_ValidLogo],
  *,
  read_asset_bytes: Callable[[str], bytes | None],
  store_asset_bytes: Callable[[bytes], str],
  allow_synthesize: bool,
) -> tuple[StationLogoPair, bool]:
  synthesized = False
  chosen: dict[LogoTheme, str] = {}
  for theme in cast(tuple[LogoTheme, ...], ("dark", "light")):
    readable_same_cat = [
      item
      for item in tier_valid
      if item[0].sd_category == theme and is_readable_on_theme(item[2], theme)
    ]
    pool = readable_same_cat or [
      item for item in tier_valid if is_readable_on_theme(item[2], theme)
    ]
    if pool:
      chosen[theme] = _asset_url(_best_scored(pool, theme)[1])
      continue

    synth_url = _try_synthesize_best(
      tier_valid,
      theme,
      allow_synthesize=allow_synthesize,
      read_asset_bytes=read_asset_bytes,
      store_asset_bytes=store_asset_bytes,
    )
    if synth_url:
      synthesized = True
      chosen[theme] = synth_url
      continue

    chosen[theme] = _asset_url(_best_scored(tier_valid, theme)[1])

  return (
    StationLogoPair(dark_url=chosen["dark"], light_url=chosen["light"]),
    synthesized,
  )


def _select_paired_fallback_tier(
  tier_valid: Sequence[_ValidLogo],
  *,
  read_asset_bytes: Callable[[str], bytes | None],
  store_asset_bytes: Callable[[bytes], str],
  allow_synthesize: bool,
) -> tuple[StationLogoPair, bool]:
  both_readable = [
    item
    for item in tier_valid
    if is_readable_on_theme(item[2], "dark")
    and is_readable_on_theme(item[2], "light")
  ]
  if both_readable:
    sized = [
      item
      for item in both_readable
      if max(item[2].trim_width, item[2].trim_height) >= 48
    ] or both_readable
    winner = max(
      sized,
      key=lambda item: (
        score_logo_for_theme(item[0], item[2], "dark")
        + score_logo_for_theme(item[0], item[2], "light")
      ),
    )
    url = _asset_url(winner[1])
    return StationLogoPair(dark_url=url, light_url=url), False

  primary_theme, primary_item = max(
    (
      (t, item)
      for t in cast(tuple[LogoTheme, ...], ("dark", "light"))
      for item in tier_valid
    ),
    key=lambda pair: (
      1 if is_readable_on_theme(pair[1][2], pair[0]) else 0,
      score_logo_for_theme(pair[1][0], pair[1][2], pair[0]),
    ),
  )
  other_theme: LogoTheme = "light" if primary_theme == "dark" else "dark"
  primary_url = _asset_url(primary_item[1])
  other_url = ""
  synthesized = False

  if (
    allow_synthesize
    and primary_item[2].bg_matte == "none"
    and primary_item[2].is_monochrome
  ):
    other_url = _synthesize_from_entry(
      primary_item[1],
      other_theme,
      read_asset_bytes=read_asset_bytes,
      store_asset_bytes=store_asset_bytes,
    )
    synthesized = bool(other_url)

  if not other_url:
    other_readable = [
      item for item in tier_valid if is_readable_on_theme(item[2], other_theme)
    ]
    if other_readable:
      other_url = _asset_url(
        _best_scored(other_readable, other_theme, aspect_ref=primary_item[2])[1]
      )

  if not other_url:
    other_url = _try_synthesize_best(
      tier_valid,
      other_theme,
      allow_synthesize=allow_synthesize,
      read_asset_bytes=read_asset_bytes,
      store_asset_bytes=store_asset_bytes,
    )
    synthesized = bool(other_url)

  if not other_url:
    other_url = _asset_url(_best_scored(tier_valid, other_theme)[1])

  chosen: dict[LogoTheme, str] = {
    primary_theme: primary_url,
    other_theme: other_url,
  }
  return (
    StationLogoPair(dark_url=chosen["dark"], light_url=chosen["light"]),
    synthesized,
  )


def select_station_logo_pair(
  candidates: Sequence[LogoCandidate],
  assets_by_url: Mapping[str, CachedAssetEntry],
  *,
  read_asset_bytes: Callable[[str], bytes | None],
  store_asset_bytes: Callable[[bytes], str],
  allow_synthesize: bool = True,
) -> tuple[StationLogoPair, bool]:
  """Select best `(dark_url, light_url)` pair from highest available tier."""
  valid: list[_ValidLogo] = []
  for cand in candidates:
    entry = assets_by_url.get(cand.url)
    if (
      entry is not None
      and entry.status == "ok"
      and entry.metrics is not None
      and ASSET_FILENAME_RE.fullmatch(f"{entry.asset_hash}.png")
    ):
      valid.append((cand, entry, entry.metrics))

  if not valid:
    fb = pick_fallback_logo_url(candidates) or ""
    return StationLogoPair(dark_url=fb, light_url=fb), False

  tier_valid: list[_ValidLogo] = []
  chosen_tier: LogoSource = "sd"
  for tier in _SOURCE_TIER_ORDER:
    items = [item for item in valid if item[0].source == tier]
    if items:
      tier_valid = items
      chosen_tier = tier
      break

  if chosen_tier == "sd" and any(
    item[0].sd_category in {"dark", "light"} for item in tier_valid
  ):
    return _select_sd_pair(
      tier_valid,
      read_asset_bytes=read_asset_bytes,
      store_asset_bytes=store_asset_bytes,
      allow_synthesize=allow_synthesize,
    )
  return _select_paired_fallback_tier(
    tier_valid,
    read_asset_bytes=read_asset_bytes,
    store_asset_bytes=store_asset_bytes,
    allow_synthesize=allow_synthesize,
  )

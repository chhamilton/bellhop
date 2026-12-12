"""Unauthenticated immutable HTTP serving route for cached station logos."""

from __future__ import annotations

import asyncio
from http import HTTPStatus
from pathlib import Path

from aiohttp import web

from bellhop.common.http_utils import bytes_response
from bellhop.logos.models import ASSET_FILENAME_RE, LOGO_ROUTE_PREFIX

_LOGO_ROUTES_REGISTERED_KEY = web.AppKey("logo_routes_registered", bool)


def _etag_matches(header_value: str, expected_etag: str) -> bool:
  raw = header_value.strip()
  if not raw:
    return False
  if raw == "*":
    return True
  expected_inner = expected_etag.strip('"')
  for part in raw.split(","):
    tok = part.strip()
    if tok.startswith("W/"):
      tok = tok[2:].strip()
    if tok.strip('"') == expected_inner:
      return True
  return False


def add_logo_routes(app: web.Application, logos_dir: Path) -> None:
  """Register public immutable `GET /logos/{asset}` route on `app`."""
  if app.get(_LOGO_ROUTES_REGISTERED_KEY):
    return
  app[_LOGO_ROUTES_REGISTERED_KEY] = True
  assets_root = (logos_dir / "assets").resolve()

  async def _handle_logo(request: web.Request) -> web.StreamResponse:
    asset = request.match_info.get("asset", "")
    if not ASSET_FILENAME_RE.fullmatch(asset):
      return bytes_response(
        b"Not found", "text/plain", status=HTTPStatus.NOT_FOUND
      )
    target = (assets_root / asset).resolve()
    if not target.is_relative_to(assets_root) or not target.is_file():
      return bytes_response(
        b"Not found", "text/plain", status=HTTPStatus.NOT_FOUND
      )

    asset_hash = asset[:-4]
    etag = f'"{asset_hash}"'
    cache_hdr = "public, max-age=31536000, immutable"
    inm = request.headers.get("If-None-Match", "")
    if inm and _etag_matches(inm, etag):
      return web.Response(
        status=HTTPStatus.NOT_MODIFIED,
        headers={"ETag": etag, "Cache-Control": cache_hdr},
      )
    data = await asyncio.to_thread(target.read_bytes)
    return bytes_response(
      data,
      "image/png",
      cache_control=cache_hdr,
      headers={"ETag": etag},
    )

  app.router.add_get(f"{LOGO_ROUTE_PREFIX}{{asset}}", _handle_logo)

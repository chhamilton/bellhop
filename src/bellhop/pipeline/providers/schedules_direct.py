"""Schedules Direct SD-JSON (`20141201`) raw lineup provider via TMS."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiohttp

from bellhop.epg.sd_client import (
  DEFAULT_SD_BASE_URL,
  SD_USER_AGENT,
  SchedulesDirectApiError,
  SchedulesDirectSession,
  clean_sd_lineup_id,
)
from bellhop.pipeline.lineup_loader import RawSdLineup
from bellhop.pipeline.providers.base import (
  LineupBackendError,
  LineupProvider,
)

if TYPE_CHECKING:
  from bellhop.pipeline.models import PipelineProgressCallback


class SchedulesDirectLineupProvider(LineupProvider):
  """Official Schedules Direct SD-JSON API lineup backend.

  Queries Gracenote TMS headends via `json.schedulesdirect.org/20141201` and
  returns the verbatim `metadata`, `stations[]`, and `map[]` payload.
  """

  backend_name = "schedules_direct"

  def __init__(
    self,
    *,
    username: str = "",
    password: str = "",
    base_url: str = DEFAULT_SD_BASE_URL,
    token_cache_path: Path | None = None,
    auto_add_lineup: bool = False,
    timeout_sec: float = 25.0,
    client: aiohttp.ClientSession | None = None,
  ) -> None:
    self.username = username.strip()
    self.password = password.strip()
    self.base_url = base_url.rstrip("/")
    self.token_cache_path = token_cache_path
    self.auto_add_lineup = auto_add_lineup
    self.timeout_sec = timeout_sec
    self._external_client = client
    self._acct_lineups_cache: list[Mapping[str, Any]] | None = None
    self._sd = SchedulesDirectSession(
      username=self.username,
      password=self.password,
      base_url=self.base_url,
      token_cache_path=self.token_cache_path,
    )

  @property
  def has_credentials(self) -> bool:
    return self._sd.has_credentials

  async def _request(
    self,
    method: str,
    path: str,
    *,
    params: dict[str, str] | None = None,
  ) -> Any:
    owns = self._external_client is None
    client = self._external_client or aiohttp.ClientSession(
      headers={"User-Agent": SD_USER_AGENT, "Accept": "application/json"},
      timeout=aiohttp.ClientTimeout(total=self.timeout_sec),
    )
    try:
      return await self._sd.request_json(client, method, path, params=params)
    except SchedulesDirectApiError as exc:
      raise LineupBackendError(str(exc)) from exc
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
      raise LineupBackendError(
        f"Schedules Direct HTTP error ({path}): {exc}"
      ) from exc
    finally:
      if owns:
        await client.close()

  async def fetch_raw_lineup(
    self,
    lineup_id: str,
    *,
    postal_code: str = "",
    on_progress: PipelineProgressCallback | None = None,
  ) -> RawSdLineup:
    """Fetch raw SD `stations[]`, `map[]`, and `metadata` for `lineup_id`."""
    _ = on_progress
    canonical_id = clean_sd_lineup_id(lineup_id)
    if not canonical_id:
      raise LineupBackendError(
        f"Invalid Schedules Direct Gracenote lineup ID {lineup_id!r} "
        "(expected e.g. 'CAN-0000001-X' or 'USA-NY10001-X')."
      )

    try:
      payload = await self._request("GET", f"lineups/{canonical_id}")
    except LineupBackendError as exc:
      if self.auto_add_lineup and (
        "2100" in str(exc) or "not in" in str(exc).lower()
      ):
        await self._request("PUT", f"lineups/{canonical_id}")
        payload = await self._request("GET", f"lineups/{canonical_id}")
      else:
        raise

    if not isinstance(payload, dict):
      raise LineupBackendError(
        f"Unexpected Schedules Direct payload for {canonical_id}"
      )

    meta_raw = payload.get("metadata")
    meta: Mapping[str, Any] = meta_raw if isinstance(meta_raw, Mapping) else {}
    raw_stations = payload.get("stations") or []
    raw_map = payload.get("map") or []
    country_prefix = canonical_id.split("-", 1)[0].upper()

    provider_label = str(meta.get("lineup") or canonical_id).strip()
    transport = str(meta.get("transport") or "Cable").strip()
    sd_location = str(meta.get("location") or "").strip()
    if provider_label.upper() == canonical_id or not sd_location:
      try:
        if self._acct_lineups_cache is None:
          acct_lus = await self._request("GET", "lineups")
          if isinstance(acct_lus, Mapping):
            self._acct_lineups_cache = [
              item
              for item in (acct_lus.get("lineups") or [])
              if isinstance(item, Mapping)
            ]
        for item in self._acct_lineups_cache or ():
          if str(item.get("lineup") or "").strip().upper() == canonical_id:
            if provider_label.upper() == canonical_id and item.get("name"):
              provider_label = str(item["name"]).strip()
            if not sd_location and item.get("location"):
              sd_location = str(item["location"]).strip()
            break
      except LineupBackendError:
        pass

    postal_prefix = (
      postal_code.strip()[:3].upper() if postal_code.strip() else ""
    )
    market_label = (
      f"{sd_location} ({transport})"
      if sd_location
      else f"{country_prefix} ({transport})"
    )

    station_count = len(
      [
        st
        for st in raw_stations
        if isinstance(st, Mapping) and st.get("stationID")
      ]
    )
    meta_dict: dict[str, Any] = {
      "backend": self.backend_name,
      "transport": transport,
      "modified": meta.get("modified", ""),
      "raw_station_count": station_count,
    }
    raw_payload: dict[str, Any] = {
      "metadata": dict(meta),
      "stations": [dict(st) for st in raw_stations if isinstance(st, Mapping)],
      "map": [dict(m) for m in raw_map if isinstance(m, Mapping)],
    }

    return RawSdLineup(
      lineup_id=canonical_id,
      provider=provider_label,
      market=market_label,
      postal_prefix=postal_prefix,
      retrieved_at=datetime.now(timezone.utc).isoformat(),
      raw_payload=raw_payload,
      metadata=meta_dict,
    )

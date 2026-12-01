"""Schedules Direct SD-JSON (`20141201`) lineup provider via TMS."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiohttp

from bellhop.common.dial import (
  SUBCHANNEL_MINOR_STRIDE,
  DialNumber,
  encode_subchannel_chno,
  parse_sd_map_channel,
)
from bellhop.common.text_utils import compact_alnum
from bellhop.epg.sd_client import (
  DEFAULT_SD_BASE_URL,
  SD_USER_AGENT,
  SchedulesDirectApiError,
  SchedulesDirectSession,
  clean_sd_lineup_id,
)
from bellhop.pipeline.lineup_loader import CableLineup

if TYPE_CHECKING:
  from bellhop.pipeline.iptv_org import IptvOrgIndex
  from bellhop.pipeline.models import PipelineProgressCallback
from bellhop.pipeline.providers.base import (
  LineupBackendError,
  LineupProvider,
)
from bellhop.pipeline.providers.normalizer import (
  RawProviderSlot,
  normalize_provider_slots,
)


@dataclass(slots=True)
class SdStationInfo:
  """Normalized station metadata parsed from an SD-JSON `stations[]` entry."""

  station_id: str
  name: str
  callsign: str | None = None
  affiliate: str | None = None
  primary_language: str | None = None
  logo_url: str | None = None
  is_hd_hint: bool | None = None

  @classmethod
  def from_raw(
    cls, raw: Mapping[str, Any], *, fallback_id: str = ""
  ) -> SdStationInfo:
    sid = str(raw.get("stationID") or fallback_id).strip()
    name = str(
      raw.get("name") or raw.get("callsign") or f"Station {sid}"
    ).strip()
    callsign = str(raw.get("callsign") or "").strip() or None
    affiliate = str(raw.get("affiliate") or "").strip() or None
    langs = raw.get("broadcastLanguage")
    primary_lang = str(langs[0]) if isinstance(langs, list) and langs else None

    logo_url: str | None = None
    station_logos = raw.get("stationLogo")
    if isinstance(station_logos, list) and station_logos:
      first_logo = station_logos[0]
      if isinstance(first_logo, Mapping) and first_logo.get("URL"):
        logo_url = str(first_logo["URL"])
    raw_logo = raw.get("logo")
    if not logo_url and isinstance(raw_logo, Mapping) and raw_logo.get("URL"):
      logo_url = str(raw_logo["URL"])

    is_hd_hint = bool(raw["isHD"]) if "isHD" in raw else None
    return cls(
      station_id=sid,
      name=name,
      callsign=callsign,
      affiliate=affiliate,
      primary_language=primary_lang,
      logo_url=logo_url,
      is_hd_hint=is_hd_hint,
    )


_HD_TITLE_TOKEN_RE = re.compile(
  r"\b(?:HD|FHD|4K|UHD|DT|SD|Channel|Network|Television|TV|Feed|Satellite)\b",
  re.IGNORECASE,
)
_CALLSIGN_SIMULCAST_SUFFIX_RE = re.compile(
  r"(?:FHD|UHD|-HD|-DT|-SD|HDA|HD|DT|SD|NF)(?=[PW]?$)", re.IGNORECASE
)
_HD_MARK_RE = re.compile(r"\b(?:HD|FHD|4K|UHD)\b", re.IGNORECASE)
_HD_CALLSIGN_RE = re.compile(r"(?:HD|HDA|HDP|HDW|FHD|-HD|-DT)$", re.IGNORECASE)


def _sd_clean_simulcast_title(name: str) -> str:
  cleaned = re.sub(r"\((?:SD|HD|FHD|4K|UHD|DT)\)", "", name, flags=re.I)
  stripped = _HD_TITLE_TOKEN_RE.sub("", cleaned)
  toks = re.findall(r"[a-z0-9]+", stripped.lower())
  if not toks:
    toks = re.findall(r"[a-z0-9]+", cleaned.lower())
  return " ".join(toks)


def _sd_callsign_stem(callsign: str | None) -> str:
  if not callsign:
    return ""
  stem = _CALLSIGN_SIMULCAST_SUFFIX_RE.sub("", callsign.strip())
  stem = _CALLSIGN_SIMULCAST_SUFFIX_RE.sub("", stem)
  stem_alnum = compact_alnum(stem)
  return stem_alnum if len(stem_alnum) >= 2 else ""


def _is_sd_station_hd(st: SdStationInfo) -> bool:
  return bool(
    st.is_hd_hint is True
    or _HD_MARK_RE.search(st.name)
    or (st.callsign and _HD_CALLSIGN_RE.search(st.callsign))
  )


def _stations_same_simulcast(a: SdStationInfo, b: SdStationInfo) -> bool:
  ta = _sd_clean_simulcast_title(a.name)
  tb = _sd_clean_simulcast_title(b.name)
  if ta and tb and len(ta) >= 3 and ta == tb:
    return True
  ca = _sd_callsign_stem(a.callsign)
  cb = _sd_callsign_stem(b.callsign)
  return bool(ca and cb and ca == cb)


def _station_hd_rank(st: SdStationInfo) -> tuple[int, int, int]:
  sid_num = int(st.station_id) if st.station_id.isdigit() else 0
  return (
    1 if _is_sd_station_hd(st) else 0,
    1 if st.logo_url else 0,
    sid_num,
  )


class SchedulesDirectLineupProvider(LineupProvider):
  """Official Schedules Direct SD-JSON API lineup backend.

  Queries Gracenote TMS headends via `json.schedulesdirect.org/20141201`.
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

  def supports(self, lineup_id: str, *, backend_hint: str = "auto") -> bool:
    hint = backend_hint.strip().lower().replace("-", "_")
    if hint in {"schedules_direct", "sd"}:
      return clean_sd_lineup_id(lineup_id) is not None
    if hint != "auto":
      return False

    upper = lineup_id.strip().upper()
    if upper.startswith("SD:"):
      return True
    if not self.has_credentials:
      return False
    return clean_sd_lineup_id(lineup_id) is not None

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

  async def retrieve_lineup(
    self,
    lineup_id: str,
    *,
    postal_code: str = "",
    excluded_channels: set[int] | None = None,
    iptv_org_index: IptvOrgIndex | None = None,
    on_progress: PipelineProgressCallback | None = None,
  ) -> CableLineup:
    canonical_id = clean_sd_lineup_id(lineup_id)
    if not canonical_id:
      raise LineupBackendError(
        f"Invalid Schedules Direct Gracenote lineup ID {lineup_id!r} "
        f"(expected e.g. 'CAN-0000001-X' or 'USA-NY10001-X')."
      )

    try:
      payload = await self._request("GET", f"lineups/{canonical_id}")
    except LineupBackendError as exc:
      # Code 2100 / not in account lineups: optionally subscribe via PUT
      # /lineups/{id}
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

    stations_by_id: dict[str, SdStationInfo] = {}
    for st_raw in payload.get("stations") or []:
      if isinstance(st_raw, dict) and st_raw.get("stationID"):
        parsed_st = SdStationInfo.from_raw(st_raw)
        stations_by_id[parsed_st.station_id] = parsed_st

    channel_map = payload.get("map") or []
    meta_raw = payload.get("metadata")
    meta: Mapping[str, Any] = meta_raw if isinstance(meta_raw, Mapping) else {}
    country_prefix = canonical_id.split("-", 1)[0].upper()

    dial_buckets: dict[
      tuple[int, int], list[tuple[DialNumber, str, SdStationInfo]]
    ] = {}
    seen_dial_station: set[tuple[int, int, str]] = set()
    for idx, entry in enumerate(channel_map, start=1):
      if not isinstance(entry, dict):
        continue
      sid = str(entry.get("stationID") or "").strip()
      st = stations_by_id.get(sid) or SdStationInfo(
        station_id=sid,
        name=f"Station {sid}",
      )

      dial = parse_sd_map_channel(entry, fallback_seq=idx)
      dial_station_key = (dial.major, dial.minor, sid)
      if dial_station_key in seen_dial_station:
        continue
      seen_dial_station.add(dial_station_key)
      dial_buckets.setdefault((dial.major, dial.minor), []).append(
        (dial, sid, st)
      )

    # Collapse same-dial SD/HD simulcasts (e.g. DirecTV listing both SD and HD
    # on "206") to the HD station before bumping distinct networks to minors.
    deduped_entries: list[tuple[DialNumber, str, SdStationInfo]] = []
    for _pair, group_entries in dial_buckets.items():
      clusters: list[tuple[DialNumber, str, SdStationInfo]] = []
      for dial, sid, st in group_entries:
        matched_idx: int | None = None
        for c_idx, (_c_dial, _c_sid, c_st) in enumerate(clusters):
          if _stations_same_simulcast(st, c_st):
            matched_idx = c_idx
            break
        if matched_idx is None:
          clusters.append((dial, sid, st))
        else:
          prev_dial, _prev_sid, prev_st = clusters[matched_idx]
          if _station_hd_rank(st) > _station_hd_rank(prev_st):
            clusters[matched_idx] = (prev_dial, sid, st)
      deduped_entries.extend(clusters)

    raw_slots: list[RawProviderSlot] = []
    claimed_pairs: set[tuple[int, int]] = set()
    for dial, sid, st in deduped_entries:
      maj = dial.major
      minor = dial.minor
      chno = dial.chno
      display_num = dial.display
      if (maj, minor) in claimed_pairs:
        sep = "-" if "-" in display_num else "."
        next_minor = max(1, minor + 1)
        while (
          next_minor < SUBCHANNEL_MINOR_STRIDE
          and (maj, next_minor) in claimed_pairs
        ):
          next_minor += 1
        if next_minor >= SUBCHANNEL_MINOR_STRIDE:
          continue
        minor = next_minor
        chno = encode_subchannel_chno(maj, minor)
        display_num = f"{maj}{sep}{minor}"
      claimed_pairs.add((maj, minor))

      raw_slots.append(
        RawProviderSlot(
          chno=chno,
          channel_number=display_num,
          raw_name=st.name,
          callsign=st.callsign,
          network_name=st.affiliate,
          station_id=sid or None,
          logo_url=st.logo_url,
          language=st.primary_language,
          country=country_prefix,
          is_hd_hint=st.is_hd_hint,
        )
      )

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

    channels = normalize_provider_slots(
      raw_slots,
      postal_code=postal_code,
      market=sd_location,
      provider_name=provider_label,
      lineup_id=canonical_id,
      excluded_channels=excluded_channels,
      pair_sd_hd=True,
      iptv_org_index=iptv_org_index,
      on_progress=on_progress,
    )

    postal_prefix = (
      postal_code.strip()[:3].upper() if postal_code.strip() else ""
    )
    market_label = (
      f"{sd_location} ({transport})"
      if sd_location
      else f"{country_prefix} ({transport})"
    )

    meta_dict: dict[str, Any] = {
      "backend": self.backend_name,
      "transport": transport,
      "modified": meta.get("modified", ""),
      "raw_station_count": len(stations_by_id),
    }
    if iptv_org_index is not None and not iptv_org_index.is_empty:
      meta_dict["iptv_org_enriched"] = True
      meta_dict["iptv_org_station_count"] = iptv_org_index.station_count

    return CableLineup(
      lineup_id=canonical_id,
      provider=provider_label,
      market=market_label,
      postal_prefix=postal_prefix,
      retrieved_at=datetime.now(timezone.utc).isoformat(),
      metadata=meta_dict,
      channels=channels,
    )

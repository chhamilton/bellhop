"""Schedules Direct SD-JSON (`20141201`) EPG client backed by relational SQLite.

Implements multi-day schedule & program retrieval from Schedules Direct:
1. Delegates `/token` SHA-1 authentication, `0o600` token persistence, and
   `4001/4003/4004/4007/4009` retry transport to `SchedulesDirectSession`.
2. Resolves channel slots to Gracenote `stationID`s via native IDs or the
   account's subscribed Schedules Direct lineups (`GET /status`, `GET
   /lineups/{id}`,
   and optional `GET /headends` + `PUT /lineups/{id}` auto-subscription) cached
   in `sd_lineups`, `sd_stations`, and `sd_channel_map`.
3. Checks `POST /schedules/md5` against `sd_schedule_days` and fetches
   `POST /schedules` + `POST /programs` only for changed `(stationID, date)`
   schedules and unseen/updated `programID`s in `sd_programs`.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiohttp

from bellhop.common.dial import parse_sd_map_channel
from bellhop.common.http_utils import (
  ClientSessionFactory,
  default_session_factory,
)
from bellhop.common.text_utils import callsign_stem, compact_alnum
from bellhop.epg.constants import (
  EPG_STALE_ENTRY_GRACE_SEC,
  SD_LINEUP_MAP_TTL_SEC,
)
from bellhop.epg.db import (
  DEFAULT_EPG_DB_FILE,
  EpgDatabase,
  SdLineupRecord,
  SdStationRow,
)
from bellhop.epg.models import (
  GuideChannelProto,
  GuideSnapshotProto,
  ProgramItem,
  channel_storage_id,
  reconcile_non_overlapping_schedule,
)
from bellhop.epg.sd_client import (
  DEFAULT_SD_BASE_URL,
  SD_USER_AGENT,
  SchedulesDirectApiError,
  SchedulesDirectSession,
  clean_sd_lineup_id,
  hash_sd_password,
  normalize_sd_postal,
)

__all__ = [
  "DEFAULT_SD_BASE_URL",
  "SchedulesDirectEpgClient",
  "SchedulesDirectEpgConfig",
  "SchedulesDirectEpgError",
  "SdMultiFetchSummary",
  "clean_sd_lineup_id",
  "hash_sd_password",
]

logger = logging.getLogger("bellhop.epg.sd")

LINEUP_MAP_TTL_SEC = SD_LINEUP_MAP_TTL_SEC
MAX_SCHEDULE_BATCH = 500
MAX_PROGRAM_BATCH = 500

_SKIP_STATION_CODES = frozenset({7010, 7020, 7030, 7100, 2201})

SchedulesDirectEpgError = SchedulesDirectApiError


def _norm_key(text: str) -> str:
  return compact_alnum(text)


def _callsign_stem(callsign: str) -> str:
  return callsign_stem(callsign, strip_country_and_digits=True)


def _parse_air_ts(raw_iso: str) -> int:
  cleaned = raw_iso.strip()
  if not cleaned:
    return 0
  if cleaned.endswith("Z"):
    cleaned = f"{cleaned[:-1]}+00:00"
  try:
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
      dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())
  except ValueError:
    return 0


def _tokens(text: str) -> set[str]:
  stop = {"tv", "hd", "sd", "channel", "network", "the", "la", "le", "de"}
  return {
    tok
    for tok in re.findall(r"[a-z0-9]+", text.lower())
    if len(tok) >= 2 and tok not in stop
  }


def _is_gracenote_station_id(raw: str) -> bool:
  cleaned = raw.strip()
  return cleaned.isdigit() and 4 <= len(cleaned) <= 8


@dataclass(slots=True)
class SchedulesDirectEpgConfig:
  """Settings for Schedules Direct SD-JSON EPG augmentation."""

  username: str = ""
  password: str = ""
  base_url: str = DEFAULT_SD_BASE_URL
  auto_add_lineup: bool = True
  preferred_lineup_id: str = ""
  preferred_lineup_ids: tuple[str, ...] = ()
  postal_code: str = ""
  postal_codes: tuple[str, ...] = ()
  days: int = 3
  timeout_sec: float = 45.0
  token_cache_file: Path = Path("cache/sd_token.json")

  @property
  def enabled(self) -> bool:
    """Return `True` when Schedules Direct credentials are configured."""
    return bool(self.username.strip() and self.password.strip())


@dataclass(slots=True)
class SdMultiFetchSummary:
  """Deduplicated multi-lineup Schedules Direct EPG refresh summary."""

  programs_by_channel_id: dict[str, list[ProgramItem]]
  matched_channels: int = 0
  fetched_schedule_days: int = 0
  fetched_programs: int = 0


class SchedulesDirectEpgClient:
  """SQLite-backed SD-JSON (`20141201`) EPG fetcher with MD5 sync."""

  def __init__(
    self,
    config: SchedulesDirectEpgConfig,
    *,
    db: EpgDatabase | None = None,
    session_factory: ClientSessionFactory | None = None,
    clock: Any = time.time,
  ) -> None:
    self.config = config
    self.db = db if db is not None else EpgDatabase(DEFAULT_EPG_DB_FILE)
    self._session_factory: ClientSessionFactory = (
      session_factory or default_session_factory
    )
    self._clock = clock
    self._sd = SchedulesDirectSession(
      username=config.username,
      password=config.password,
      base_url=config.base_url,
      token_cache_path=config.token_cache_file,
      clock=clock,
    )

  @property
  def enabled(self) -> bool:
    """Return `True` when Schedules Direct credentials are configured."""
    return self.config.enabled

  async def _request_json(
    self,
    session: aiohttp.ClientSession,
    method: str,
    path: str,
    *,
    params: dict[str, str] | None = None,
    json_body: Any = None,
  ) -> Any:
    return await self._sd.request_json(
      session, method, path, params=params, json_body=json_body
    )

  # ---------------------------------------------------------------------------
  # Lineup & Station Mapping (SQLite-backed)
  # ---------------------------------------------------------------------------
  def _wanted_sd_lineup_ids(
    self, snaps: Sequence[GuideSnapshotProto]
  ) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    candidates = [
      *self.config.preferred_lineup_ids,
      self.config.preferred_lineup_id,
      *(snap.lineup_id for snap in snaps),
    ]
    for raw in candidates:
      cleaned = clean_sd_lineup_id(raw)
      if (
        cleaned
        and not cleaned.endswith("BELLFIBE-MTL-X")
        and cleaned not in seen
      ):
        seen.add(cleaned)
        ordered.append(cleaned)
    return ordered

  async def _discover_and_add_lineup(
    self,
    session: aiohttp.ClientSession,
    snaps: Sequence[GuideSnapshotProto],
  ) -> list[dict[str, str]]:
    added: list[dict[str, str]] = []
    for preferred in self._wanted_sd_lineup_ids(snaps):
      try:
        await self._request_json(session, "PUT", f"lineups/{preferred}")
        added.append({"lineup": preferred, "modified": ""})
      except SchedulesDirectEpgError as exc:
        logger.warning("Could not auto-add SD lineup %s: %s", preferred, exc)
    if added:
      return added

    first_snap = snaps[0] if snaps else None
    raw_postal = (
      (self.config.postal_codes[0] if self.config.postal_codes else "")
      or self.config.postal_code
      or (first_snap.postal_prefix if first_snap is not None else "")
    )
    postal, country = normalize_sd_postal(raw_postal)
    if not postal or first_snap is None:
      return []

    headends = await self._request_json(
      session,
      "GET",
      "headends",
      params={"country": country, "postalcode": postal},
    )
    if not isinstance(headends, list):
      return []

    prov_tokens = _tokens(first_snap.provider)
    best_lid = ""
    best_score = -1
    best_name = ""
    best_loc = ""
    for he in headends:
      if not isinstance(he, dict):
        continue
      loc = str(he.get("location") or "")
      for lu in he.get("lineups") or []:
        if not isinstance(lu, dict) or not lu.get("lineup"):
          continue
        lid = str(lu["lineup"]).strip()
        lname = str(lu.get("name") or "")
        cand_tokens = _tokens(f"{lname} {loc}")
        score = len(prov_tokens & cand_tokens) * 10
        if "fibe" in lname.lower() and "fibe" in first_snap.provider.lower():
          score += 25
        if score > best_score:
          best_score = score
          best_lid = lid
          best_name = lname
          best_loc = loc

    if not best_lid:
      return []

    logger.info(
      "Auto-subscribing Schedules Direct account to lineup %s for %s",
      best_lid,
      first_snap.provider,
    )
    await self._request_json(session, "PUT", f"lineups/{best_lid}")
    return [
      {
        "lineup": best_lid,
        "name": best_name,
        "location": best_loc,
        "modified": "",
      }
    ]

  async def _refresh_lineup_maps(
    self,
    session: aiohttp.ClientSession,
    snaps: Sequence[GuideSnapshotProto],
  ) -> list[SdLineupRecord]:
    now = float(self._clock())
    cached_map = await asyncio.to_thread(self.db.load_sd_lineups)
    wanted_ids = self._wanted_sd_lineup_ids(snaps)
    cached_upper = {k.upper() for k in cached_map}
    if (
      cached_map
      and all(
        (now - lu.fetched_at) < LINEUP_MAP_TTL_SEC for lu in cached_map.values()
      )
      and all(wid in cached_upper for wid in wanted_ids)
    ):
      return list(cached_map.values())

    status_data = await self._request_json(session, "GET", "status")
    acct_lineups: list[dict[str, str]] = []
    if isinstance(status_data, dict):
      for item in status_data.get("lineups") or []:
        if isinstance(item, dict) and item.get("lineup"):
          acct_lineups.append(
            {
              "lineup": str(item["lineup"]).strip(),
              "name": str(item.get("name") or "").strip(),
              "location": str(item.get("location") or "").strip(),
              "modified": str(item.get("modified") or ""),
            }
          )

    if not acct_lineups and self.config.auto_add_lineup:
      acct_lineups = await self._discover_and_add_lineup(session, snaps)

    if self.config.auto_add_lineup:
      subscribed = {x["lineup"].upper() for x in acct_lineups}
      for explicit_sd in wanted_ids:
        if explicit_sd in subscribed:
          continue
        try:
          await self._request_json(session, "PUT", f"lineups/{explicit_sd}")
          acct_lineups.insert(0, {"lineup": explicit_sd, "modified": ""})
          subscribed.add(explicit_sd)
        except SchedulesDirectEpgError as exc:
          logger.warning(
            "Could not auto-add SD lineup %s: %s", explicit_sd, exc
          )

    entries: list[SdLineupRecord] = []
    for lu_meta in acct_lineups:
      lid = lu_meta["lineup"]
      remote_mod = lu_meta["modified"]
      cached = cached_map.get(lid)
      if (
        cached is not None
        and cached.stations
        and remote_mod
        and cached.modified == remote_mod
      ):
        cached.fetched_at = now
        await asyncio.to_thread(self.db.touch_sd_lineup_fetched_at, lid, now)
        entries.append(cached)
        continue

      payload = await self._request_json(session, "GET", f"lineups/{lid}")
      if not isinstance(payload, dict):
        continue
      stations: dict[str, SdStationRow] = {}
      for st_raw in payload.get("stations") or []:
        if not isinstance(st_raw, dict) or not st_raw.get("stationID"):
          continue
        sid = str(st_raw["stationID"]).strip()
        langs = st_raw.get("broadcastLanguage")
        lang = (
          str(langs[0]).lower()[:2] if isinstance(langs, list) and langs else ""
        )
        stations[sid] = SdStationRow(
          station_id=sid,
          name=str(st_raw.get("name") or st_raw.get("callsign") or sid).strip(),
          callsign=str(st_raw.get("callsign") or "").strip(),
          language=lang,
        )

      chno_map: dict[int, str] = {}
      for m_raw in payload.get("map") or []:
        if not isinstance(m_raw, dict):
          continue
        sid = str(m_raw.get("stationID") or "").strip()
        if not sid:
          continue
        dial = parse_sd_map_channel(m_raw, fallback_seq=0)
        if dial.chno > 0:
          chno_map.setdefault(dial.chno, sid)

      meta_info = payload.get("metadata")
      meta_dict = meta_info if isinstance(meta_info, Mapping) else {}
      raw_meta_name = str(meta_dict.get("lineup") or "").strip()
      resolved_name = (
        lu_meta.get("name")
        if (not raw_meta_name or raw_meta_name.upper() == lid.upper())
        and lu_meta.get("name")
        else (raw_meta_name or lid)
      )
      entry = SdLineupRecord(
        lineup_id=lid,
        name=str(resolved_name or lid),
        location=str(
          meta_dict.get("location") or lu_meta.get("location") or ""
        ),
        modified=str(meta_dict.get("modified") or remote_mod),
        fetched_at=now,
        stations=stations,
        chno_to_station=chno_map,
      )
      await asyncio.to_thread(self.db.save_sd_lineup, entry)
      entries.append(entry)

    return entries

  @staticmethod
  def _match_channels_to_stations(
    snap: GuideSnapshotProto,
    lineups: Sequence[SdLineupRecord],
  ) -> dict[int, str]:
    """Map `snap.channels` (`chno`) -> Gracenote `stationID`."""
    all_stations: dict[str, SdStationRow] = {}
    chno_to_sid: dict[int, str] = {}
    by_callsign: dict[str, list[SdStationRow]] = {}
    by_stem: dict[str, list[SdStationRow]] = {}
    by_name: dict[str, list[SdStationRow]] = {}

    prov_tokens = _tokens(snap.provider)
    ordered_lus = sorted(
      lineups,
      key=lambda lu: (
        1 if lu.lineup_id.upper() == snap.lineup_id.upper() else 0,
        len(prov_tokens & _tokens(f"{lu.name} {lu.location}")),
        len(lu.stations),
      ),
      reverse=True,
    )
    exact_lus = [
      lu
      for lu in ordered_lus
      if snap.lineup_id and lu.lineup_id.upper() == snap.lineup_id.upper()
    ]
    dial_lus = exact_lus if exact_lus else ordered_lus
    same_provider_headend = bool(
      ordered_lus
      and (
        ordered_lus[0].lineup_id.upper() == snap.lineup_id.upper()
        or bool(prov_tokens & _tokens(ordered_lus[0].name))
      )
    )

    for lu in dial_lus:
      for ch_num, sid in lu.chno_to_station.items():
        chno_to_sid.setdefault(ch_num, sid)

    for lu in ordered_lus:
      for sid, st in lu.stations.items():
        if sid in all_stations:
          continue
        all_stations[sid] = st
        if st.callsign:
          cs_up = st.callsign.upper()
          by_callsign.setdefault(cs_up, []).append(st)
          by_stem.setdefault(_callsign_stem(cs_up), []).append(st)
        nk = _norm_key(st.name)
        if nk:
          by_name.setdefault(nk, []).append(st)

    def _compatible(ch: GuideChannelProto, st: SdStationRow) -> bool:
      if (
        ch.callsign
        and st.callsign
        and _callsign_stem(ch.callsign) == _callsign_stem(st.callsign)
      ):
        return True
      ch_toks = _tokens(f"{ch.name} {ch.callsign or ''}")
      st_toks = _tokens(f"{st.name} {st.callsign}")
      if ch_toks & st_toks:
        return True
      ch_nk = _norm_key(ch.name)
      st_nk = _norm_key(st.name)
      return bool(ch_nk and st_nk and (ch_nk in st_nk or st_nk in ch_nk))

    resolved: dict[int, str] = {}
    for ch in snap.channels:
      gid = ch.gracenote_station_id.strip()
      if gid and (
        gid in all_stations
        or (not all_stations and _is_gracenote_station_id(gid))
      ):
        resolved[ch.chno] = gid
        continue

      dial_sid = chno_to_sid.get(ch.chno) or (
        chno_to_sid.get(ch.sd_chno) if ch.sd_chno else None
      )
      if (
        dial_sid
        and dial_sid in all_stations
        and _compatible(ch, all_stations[dial_sid])
      ):
        resolved[ch.chno] = dial_sid
        continue

      if ch.callsign:
        cs_up = ch.callsign.strip().upper()
        exact_cs = by_callsign.get(cs_up)
        if exact_cs:
          resolved[ch.chno] = exact_cs[0].station_id
          continue
        stem_cs = by_stem.get(_callsign_stem(cs_up))
        if stem_cs and len(stem_cs) == 1:
          resolved[ch.chno] = stem_cs[0].station_id
          continue

      name_hits = by_name.get(_norm_key(ch.name))
      if name_hits:
        lang_low = ch.language.lower()[:2]
        lang_matched = [
          st for st in name_hits if st.language and st.language == lang_low
        ]
        chosen_st = lang_matched[0] if lang_matched else name_hits[0]
        resolved[ch.chno] = chosen_st.station_id
        continue

      if same_provider_headend and dial_sid and dial_sid in all_stations:
        resolved[ch.chno] = dial_sid
      elif _is_gracenote_station_id(gid):
        resolved[ch.chno] = gid

    return resolved

  # ---------------------------------------------------------------------------
  # Program Metadata Formatting
  # ---------------------------------------------------------------------------
  @staticmethod
  def _extract_program_fields(raw_prog: Mapping[str, Any]) -> dict[str, str]:
    title = ""
    titles = raw_prog.get("titles")
    if isinstance(titles, list):
      for t_obj in titles:
        if isinstance(t_obj, Mapping) and t_obj.get("title120"):
          title = str(t_obj["title120"]).strip()
          break

    ep_title = str(raw_prog.get("episodeTitle150") or "").strip()
    season_ep = ""
    meta_list = raw_prog.get("metadata")
    if isinstance(meta_list, list):
      for m_entry in meta_list:
        if not isinstance(m_entry, Mapping):
          continue
        gn = m_entry.get("Gracenote")
        if isinstance(gn, Mapping):
          s_num = gn.get("season")
          e_num = gn.get("episode")
          if (
            isinstance(s_num, int)
            and isinstance(e_num, int)
            and s_num > 0
            and e_num > 0
          ):
            season_ep = f"S{s_num:02d}E{e_num:02d}"
            break

    if not ep_title:
      ev = raw_prog.get("eventDetails")
      if isinstance(ev, Mapping):
        teams = ev.get("teams")
        if isinstance(teams, list) and len(teams) >= 2:
          names = [
            str(t.get("name") or "").strip()
            for t in teams
            if isinstance(t, Mapping) and t.get("name")
          ]
          if len(names) >= 2:
            ep_title = f"{names[0]} vs. {names[1]}"
        if not ep_title and ev.get("subType"):
          ep_title = str(ev["subType"]).strip()

    if not ep_title:
      mv = raw_prog.get("movie")
      if isinstance(mv, Mapping) and mv.get("year"):
        ep_title = str(mv["year"]).strip()

    sub_title = (
      f"{season_ep} · {ep_title}"
      if (season_ep and ep_title)
      else (season_ep or ep_title)
    )

    desc = ""
    descs = raw_prog.get("descriptions")
    if isinstance(descs, Mapping):
      for bucket_key in ("description1000", "description100"):
        arr = descs.get(bucket_key)
        if isinstance(arr, list):
          for d_obj in arr:
            if isinstance(d_obj, Mapping) and d_obj.get("description"):
              desc = str(d_obj["description"]).strip()
              break
        if desc:
          break

    category = ""
    genres = raw_prog.get("genres")
    if isinstance(genres, list) and genres:
      cleaned_genres = [str(g).strip() for g in genres if str(g).strip()]
      if cleaned_genres:
        category = ", ".join(cleaned_genres[:3])
    if not category and raw_prog.get("entityType"):
      category = str(raw_prog["entityType"]).strip()

    air_date = str(raw_prog.get("originalAirDate") or "").strip()[:10]
    if not air_date:
      mv_meta = raw_prog.get("movie")
      if isinstance(mv_meta, Mapping) and mv_meta.get("year"):
        air_date = str(mv_meta["year"]).strip()[:10]

    rating = ""
    raw_ratings = raw_prog.get("contentRating")
    if isinstance(raw_ratings, list):
      fallback_rating = ""
      for r_entry in raw_ratings:
        if not isinstance(r_entry, Mapping):
          continue
        code_val = str(r_entry.get("code") or "").strip()[:24]
        if not code_val:
          continue
        country = str(r_entry.get("country") or "").strip().upper()
        if country in {"CAN", "USA", ""}:
          rating = code_val
          break
        if not fallback_rating:
          fallback_rating = code_val
      if not rating:
        rating = fallback_rating

    return {
      "md5": str(raw_prog.get("md5") or raw_prog.get("hash") or ""),
      "title": title,
      "sub_title": sub_title,
      "description": desc,
      "category": category,
      "episode_num": season_ep,
      "air_date": air_date,
      "rating": rating,
    }

  async def _find_stale_schedule_requests(
    self,
    session: aiohttp.ClientSession,
    unique_sids: Sequence[str],
    dates: Sequence[str],
    cached_sched_md5s: Mapping[tuple[str, str], str],
  ) -> list[dict[str, Any]]:
    stale_requests: list[dict[str, Any]] = []
    for start_idx in range(0, len(unique_sids), MAX_SCHEDULE_BATCH):
      batch_sids = unique_sids[start_idx : start_idx + MAX_SCHEDULE_BATCH]
      md5_req = [{"stationID": sid, "date": list(dates)} for sid in batch_sids]
      md5_resp = await self._request_json(
        session, "POST", "schedules/md5", json_body=md5_req
      )
      md5_map = md5_resp if isinstance(md5_resp, Mapping) else {}
      for sid in batch_sids:
        remote_dates = md5_map.get(sid)
        remote_by_dt = remote_dates if isinstance(remote_dates, Mapping) else {}
        if int(remote_by_dt.get("code", 0) or 0) != 0:
          continue
        needed_dts: list[str] = []
        for dt_str in dates:
          r_info = remote_by_dt.get(dt_str)
          if isinstance(r_info, Mapping):
            r_code = int(r_info.get("code", 0) or 0)
            if r_code in _SKIP_STATION_CODES:
              continue
            r_md5 = str(r_info.get("md5") or r_info.get("hash") or "")
            if r_md5 and cached_sched_md5s.get((sid, dt_str)) == r_md5:
              continue
          needed_dts.append(dt_str)
        if needed_dts:
          stale_requests.append({"stationID": sid, "date": needed_dts})
    return stale_requests

  async def _fetch_and_store_schedule_days(
    self,
    session: aiohttp.ClientSession,
    stale_requests: Sequence[dict[str, Any]],
    *,
    min_keep_date: str,
  ) -> int:
    fetched_sched_days = 0
    new_sched_rows: list[tuple[str, str, str, list[dict[str, Any]]]] = []
    for start_idx in range(0, len(stale_requests), MAX_SCHEDULE_BATCH):
      sched_batch = list(
        stale_requests[start_idx : start_idx + MAX_SCHEDULE_BATCH]
      )
      sched_resp = await self._request_json(
        session, "POST", "schedules", json_body=sched_batch
      )
      if not isinstance(sched_resp, list):
        continue
      for item in sched_resp:
        if not isinstance(item, Mapping):
          continue
        if int(item.get("code", 0) or 0) != 0:
          continue
        sid = str(item.get("stationID") or "").strip()
        meta = item.get("metadata")
        meta_map = meta if isinstance(meta, Mapping) else {}
        start_dt = str(meta_map.get("startDate") or "").strip()
        s_md5 = str(meta_map.get("md5") or meta_map.get("hash") or "")
        raw_progs = item.get("programs")
        if not sid or not start_dt or not isinstance(raw_progs, list):
          continue
        compact_airings: list[dict[str, Any]] = []
        for air in raw_progs:
          if not isinstance(air, Mapping):
            continue
          pid = str(air.get("programID") or "").strip()
          air_ts = _parse_air_ts(str(air.get("airDateTime") or ""))
          dur = int(air.get("duration") or 0)
          if not pid or air_ts <= 0 or dur <= 0:
            continue
          compact_airings.append(
            {
              "pid": pid,
              "md5": str(air.get("md5") or air.get("hash") or ""),
              "start": air_ts,
              "dur": dur,
              "live": str(air.get("liveTapeDelay") or "").lower() == "live",
              "new": bool(air.get("new")),
            }
          )
        new_sched_rows.append((sid, start_dt, s_md5, compact_airings))
        fetched_sched_days += 1

    await asyncio.to_thread(
      self.db.upsert_sd_schedule_days,
      new_sched_rows,
      min_keep_date=min_keep_date,
    )
    return fetched_sched_days

  async def _sync_missing_programs(
    self,
    session: aiohttp.ClientSession,
    missing_pids: Sequence[str],
  ) -> int:
    fetched_progs = 0
    for start_idx in range(0, len(missing_pids), MAX_PROGRAM_BATCH):
      pid_batch = list(missing_pids[start_idx : start_idx + MAX_PROGRAM_BATCH])
      prog_resp = await self._request_json(
        session, "POST", "programs", json_body=pid_batch
      )
      if not isinstance(prog_resp, list):
        continue
      batch_extracted: dict[str, dict[str, str]] = {}
      for raw_p in prog_resp:
        if not isinstance(raw_p, Mapping):
          continue
        if int(raw_p.get("code", 0) or 0) != 0:
          continue
        pid = str(raw_p.get("programID") or "").strip()
        if not pid:
          continue
        extracted = self._extract_program_fields(raw_p)
        if extracted["title"]:
          batch_extracted[pid] = extracted
          fetched_progs += 1
      if batch_extracted:
        await asyncio.to_thread(
          self.db.upsert_sd_programs,
          batch_extracted,
          updated_at=float(self._clock()),
        )
    return fetched_progs

  @staticmethod
  def _assemble_station_programs(
    unique_sids: Sequence[str],
    airings_by_sid: Mapping[str, Sequence[Mapping[str, Any]]],
    active_prog_meta: Mapping[str, Mapping[str, str]],
    *,
    recent_cutoff: int,
    max_per_channel: int,
  ) -> dict[str, list[ProgramItem]]:
    station_programs: dict[str, list[ProgramItem]] = {}
    seq = 0
    for sid in unique_sids:
      raw_items: list[ProgramItem] = []
      for air in airings_by_sid.get(sid, ()):
        start_ts = int(air.get("start") or 0)
        stop_ts = start_ts + int(air.get("dur") or 0)
        if stop_ts < recent_cutoff:
          continue
        pid = str(air.get("pid") or "")
        p_meta = active_prog_meta.get(pid)
        if not p_meta or not p_meta.get("title"):
          continue
        seq += 1
        title = str(p_meta["title"])
        if air.get("live") and "live" not in title.lower():
          title = f"Live: {title}"
        raw_items.append(
          ProgramItem(
            id=f"sd-{seq}",
            channel_id=sid,
            title=title,
            sub_title=str(p_meta.get("sub_title") or ""),
            description=str(p_meta.get("description") or ""),
            category=str(p_meta.get("category") or ""),
            start_timestamp=start_ts,
            stop_timestamp=stop_ts,
            episode_num=str(p_meta.get("episode_num") or ""),
            air_date=str(p_meta.get("air_date") or ""),
            rating=str(p_meta.get("rating") or ""),
            is_new=bool(air.get("new")),
            is_live_airing=bool(air.get("live")),
          )
        )
      reconciled = reconcile_non_overlapping_schedule(raw_items)
      if reconciled:
        station_programs[sid] = reconciled[:max_per_channel]
    return station_programs

  async def fetch_for_snapshots(
    self,
    snapshots: Mapping[str, GuideSnapshotProto],
    *,
    now_ts: int | None = None,
    max_per_channel: int = 120,
  ) -> SdMultiFetchSummary:
    """Fetch deduplicated SD listings across one or more lineup snapshots."""
    non_empty = {k: s for k, s in snapshots.items() if s.channels}
    if not self.enabled or not non_empty:
      return SdMultiFetchSummary(programs_by_channel_id={})

    await asyncio.to_thread(self.db.ensure_initialized)
    ref_now = int(self._clock()) if now_ts is None else now_ts
    recent_cutoff = ref_now - EPG_STALE_ENTRY_GRACE_SEC
    base_date = datetime.fromtimestamp(recent_cutoff, tz=timezone.utc).date()
    num_days = max(1, min(14, self.config.days))
    dates = [
      (base_date + timedelta(days=offset)).strftime("%Y-%m-%d")
      for offset in range(num_days)
    ]

    session = self._session_factory(
      timeout=aiohttp.ClientTimeout(
        total=max(25.0, self.config.timeout_sec),
        connect=15.0,
      ),
      headers={
        "User-Agent": SD_USER_AGENT,
        "Accept": "application/json",
        "Accept-Encoding": "deflate, gzip",
      },
    )
    try:
      all_have_numeric_gid = all(
        _is_gracenote_station_id(ch.gracenote_station_id)
        for lsnap in non_empty.values()
        for ch in lsnap.channels
      )
      lineups = (
        []
        if all_have_numeric_gid
        else await self._refresh_lineup_maps(session, list(non_empty.values()))
      )
      matches_by_lkey: dict[str, dict[int, str]] = {
        lkey: self._match_channels_to_stations(lsnap, lineups)
        for lkey, lsnap in non_empty.items()
      }
      unique_sids = sorted(
        {
          sid
          for mapping in matches_by_lkey.values()
          for sid in mapping.values()
        }
      )
      if not unique_sids:
        return SdMultiFetchSummary(programs_by_channel_id={})

      cached_sched_md5s = await asyncio.to_thread(
        self.db.get_sd_schedule_md5s, unique_sids, dates
      )
      stale_requests = await self._find_stale_schedule_requests(
        session, unique_sids, dates, cached_sched_md5s
      )
      min_keep = (base_date - timedelta(days=1)).strftime("%Y-%m-%d")
      fetched_sched_days = await self._fetch_and_store_schedule_days(
        session, stale_requests, min_keep_date=min_keep
      )

      airings_by_sid = await asyncio.to_thread(
        self.db.load_sd_airings, unique_sids, dates
      )
      wanted_pids: dict[str, str] = {}
      for sid in unique_sids:
        for air in airings_by_sid.get(sid, ()):
          stop_ts = int(air.get("start") or 0) + int(air.get("dur") or 0)
          if stop_ts >= recent_cutoff:
            pid = str(air.get("pid") or "")
            if pid:
              wanted_pids[pid] = str(air.get("md5") or "")

      cached_prog_md5s = await asyncio.to_thread(
        self.db.get_sd_program_md5s, list(wanted_pids)
      )
      missing_pids = [
        pid
        for pid, p_md5 in wanted_pids.items()
        if pid not in cached_prog_md5s
        or (p_md5 and cached_prog_md5s[pid] != p_md5)
      ]
      fetched_progs = await self._sync_missing_programs(session, missing_pids)

      await asyncio.to_thread(
        self.db.touch_and_prune_sd_programs,
        list(wanted_pids),
        now_ts=float(ref_now),
      )
      active_prog_meta = await asyncio.to_thread(
        self.db.load_sd_programs, list(wanted_pids)
      )
      station_programs = await asyncio.to_thread(
        self._assemble_station_programs,
        unique_sids,
        airings_by_sid,
        active_prog_meta,
        recent_cutoff=recent_cutoff,
        max_per_channel=max_per_channel,
      )

      by_cid: dict[str, list[ProgramItem]] = {}
      total_slots = 0
      resolved_slots = 0
      matched_total = 0

      for lkey, lsnap in non_empty.items():
        chno_to_sid = matches_by_lkey[lkey]
        matched_total += len(chno_to_sid)
        total_slots += len(lsnap.channels)
        for ch in lsnap.channels:
          matched_sid = chno_to_sid.get(ch.chno)
          if not matched_sid or matched_sid not in station_programs:
            continue
          resolved_slots += 1
          cid = channel_storage_id(ch)
          if cid not in by_cid:
            epg_id = ch.epg_channel_id or f"sd.{matched_sid}"
            by_cid[cid] = [
              ProgramItem(
                id=p.id,
                channel_id=epg_id,
                title=p.title,
                sub_title=p.sub_title,
                description=p.description,
                category=p.category,
                start_timestamp=p.start_timestamp,
                stop_timestamp=p.stop_timestamp,
                episode_num=p.episode_num,
                air_date=p.air_date,
                rating=p.rating,
                is_new=p.is_new,
                is_live_airing=p.is_live_airing,
              )
              for p in station_programs[matched_sid]
            ]

      logger.info(
        "Schedules Direct EPG resolved %d/%d slots (%d stations, %d schedule-days fetched, %d programs fetched)",
        resolved_slots,
        total_slots,
        len(station_programs),
        fetched_sched_days,
        fetched_progs,
      )
      return SdMultiFetchSummary(
        programs_by_channel_id=by_cid,
        matched_channels=matched_total,
        fetched_schedule_days=fetched_sched_days,
        fetched_programs=fetched_progs,
      )
    except (
      aiohttp.ClientError,
      asyncio.TimeoutError,
      OSError,
      ValueError,
    ) as exc:
      raise SchedulesDirectEpgError(
        f"Schedules Direct HTTP error: {exc}"
      ) from exc
    finally:
      await session.close()

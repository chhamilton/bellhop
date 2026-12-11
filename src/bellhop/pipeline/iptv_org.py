"""Static pinned `iptv-org` channel and feed metadata loader and index.

Loads locally built `<dataset>.json.gz` (or `.json`) resources from Bellhop's
pinned `iptv-org/database` dataset (`third_party/iptv_org/`), resolves
`closed` / `replaced_by` station transitions, and indexes categories,
ISO-639-3 languages, XMLTV IDs, and alternate names for Phase (1)
normalization and dial grouping.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from bellhop.common.text_utils import (
  compact_alnum,
  strip_accents,
)
from bellhop.pipeline.matcher_vocab import LETTER_DIGIT_RE

COUNTRY_ISO2_MAP: dict[str, str] = {
  "CAN": "CA",
  "CA": "CA",
  "USA": "US",
  "US": "US",
  "GBR": "GB",
  "UK": "GB",
  "GB": "GB",
  "FRA": "FR",
  "FR": "FR",
}

NEIGHBOR_BROADCAST_COUNTRIES: dict[str, tuple[str, ...]] = {
  "CA": ("CA", "US", "FR", "GB"),
  "US": ("US", "CA", "MX", "GB"),
}

COUNTRY_FALLBACK_ISO3_LANG: dict[str, str] = {
  "US": "eng",
  "GB": "eng",
  "AU": "eng",
  "NZ": "eng",
  "IE": "eng",
  "FR": "fra",
  "IT": "ita",
  "ES": "spa",
  "MX": "spa",
  "AR": "spa",
  "CO": "spa",
  "DE": "deu",
  "AT": "deu",
  "PT": "por",
  "BR": "por",
  "GR": "ell",
  "RU": "rus",
  "UA": "ukr",
  "PL": "pol",
  "RO": "ron",
  "TR": "tur",
  "JP": "jpn",
  "KR": "kor",
  "CN": "zho",
  "TW": "zho",
  "HK": "yue",
  "IN": "hin",
  "PK": "urd",
  "PH": "tgl",
  "VN": "vie",
}

PAREN_STRIP_RE = re.compile(r"\([^()]*\)")

US_NETWORK_CANONICAL_IDS: dict[str, str] = {
  "ABC": "ABC.us",
  "CBS": "CBS.us",
  "NBC": "NBC.us",
  "FOX": "Fox.us",
  "PBS": "PBS.us",
  "CW": "TheCW.us",
  "THECW": "TheCW.us",
  "MYNET": "MNT.us",
  "MYNETWORK": "MNT.us",
  "MYNETWORKTV": "MNT.us",
}

_PRIMARY_US_NETWORK_IDS: frozenset[str] = frozenset(
  v.lower() for v in US_NETWORK_CANONICAL_IDS.values()
)

LOCODE_CITY_MAP: dict[str, str] = {
  "ct/CAMTR": "Montreal",
  "ct/CATOR": "Toronto",
  "ct/CAVAN": "Vancouver",
  "ct/CAOTT": "Ottawa",
  "ct/CACAL": "Calgary",
  "ct/CAEDM": "Edmonton",
  "ct/CAWNP": "Winnipeg",
  "ct/CAHAL": "Halifax",
  "ct/CAMNT": "Moncton",
  "ct/CAREG": "Regina",
  "ct/CASAK": "Saskatoon",
  "ct/CASJF": "St. John's",
  "ct/CAQUE": "Quebec City",
  "ct/CAGAT": "Gatineau",
  "ct/CASBR": "Sherbrooke",
  "ct/CASAG": "Saguenay",
  "ct/CARIM": "Rimouski",
  "ct/CATRR": "Trois-Rivieres",
  "ct/CAKIN": "Kingston",
  "ct/CAPBH": "Peterborough",
  "ct/CASUD": "Sudbury",
  "ct/CATHU": "Thunder Bay",
  "ct/CAKWL": "Kelowna",
  "ct/CAFRE": "Fredericton",
  "ct/CACHA": "Charlottetown",
  "ct/CAWND": "Windsor",
  "ct/CALOD": "London",
  "ct/CAKTC": "Kitchener",
  "ct/CASJB": "Saint John",
  "ct/USBTV": "Burlington",
  "ct/USPLB": "Plattsburgh",
  "ct/USNYC": "New York",
  "ct/USLAX": "Los Angeles",
  "ct/USCHI": "Chicago",
  "ct/USSEA": "Seattle",
  "ct/USDET": "Detroit",
  "ct/USBOS": "Boston",
}

LANG_ISO3_QUALIFIER_TOKENS: dict[str, frozenset[str]] = {
  "fra": frozenset({"francais", "french", "fr", "franco"}),
  "eng": frozenset({"english", "anglais", "en"}),
  "spa": frozenset({"espanol", "spanish", "es"}),
  "ita": frozenset({"italiano", "italian"}),
  "ara": frozenset({"arabic", "arabe"}),
  "por": frozenset({"portugues", "portuguese"}),
  "deu": frozenset({"deutsch", "german"}),
  "zho": frozenset({"chinese", "mandarin"}),
  "yue": frozenset({"cantonese", "chinese"}),
}

COUNTRY_QUALIFIER_TOKENS: dict[str, frozenset[str]] = {
  "CA": frozenset({"canada", "canadian", "ca"}),
  "US": frozenset({"usa", "us", "american"}),
  "GB": frozenset({"uk", "british"}),
  "FR": frozenset({"france"}),
}

GENERIC_BROADCAST_TOKENS = frozenset(
  [
    "channel",
    "network",
    "television",
    "tv",
    "chaine",
    "tele",
    "hd",
    "east",
    "west",
    "pacific",
    "atlantic",
  ]
)

IPTV_ORG_SPINOFF_TOKENS = frozenset(
  [
    "plus",
    "extra",
    "xtra",
    "info",
    "news",
    "nouvelles",
    "sports",
    "sport",
    "kids",
    "jr",
    "junior",
    "xd",
    "wild",
    "scifi",
    "sci",
    "fi",
    "movies",
    "cinema",
    "action",
    "comedy",
    "drama",
    "life",
    "hits",
    "premiere",
    "russian",
    "arabic",
    "spanish",
    "espanol",
    "french",
    "francais",
    "english",
    "german",
    "italian",
    "portuguese",
    "korean",
    "japanese",
    "chinese",
    "hindi",
    "punjabi",
    "urdu",
    "turkish",
    "ukrainian",
  ]
)

ALL_LANG_QUALIFIER_TOKENS: frozenset[str] = frozenset().union(
  *LANG_ISO3_QUALIFIER_TOKENS.values()
)
ALL_META_QUALIFIER_TOKENS: frozenset[str] = (
  GENERIC_BROADCAST_TOKENS
  | ALL_LANG_QUALIFIER_TOKENS
  | frozenset().union(*COUNTRY_QUALIFIER_TOKENS.values())
)


class IptvOrgError(RuntimeError):
  """Raised when fetching or parsing `iptv-org` metadata fails."""


def tokenize_station_name(text: str) -> tuple[str, ...]:
  """Tokenize `text` into accent-folded lowercase words and numbers."""
  folded = strip_accents(text).lower()
  folded = folded.replace("&", " and ").replace("+", " plus ")
  out: list[str] = []
  for tok in re.findall(r"[a-z0-9]+", folded):
    m = LETTER_DIGIT_RE.match(tok)
    if m:
      out.append(m.group(1))
      out.append(m.group(2))
    else:
      out.append(tok)
  return tuple(out)


def normalize_country_iso2(country: str) -> str:
  """Normalize 2- or 3-letter country code to ISO-3166 alpha-2."""
  up = country.strip().upper()
  if up in COUNTRY_ISO2_MAP:
    return COUNTRY_ISO2_MAP[up]
  return up[:2] if len(up) >= 2 else "US"


@dataclass(frozen=True, slots=True)
class IptvOrgChannelInfo:
  """Active broadcast/cable station metadata resolved from `iptv-org`."""

  channel_id: str
  name: str
  country: str
  alt_names: tuple[str, ...] = ()
  categories: tuple[str, ...] = ()
  languages: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class IptvOrgMatch:
  """Result of matching a provider lineup slot against `IptvOrgIndex`."""

  channel: IptvOrgChannelInfo
  was_replaced: bool = False
  similarity: float = 1.0


@dataclass(frozen=True, slots=True)
class _IndexedForm:
  compact: str
  tokens: tuple[str, ...]
  stem_compact: str
  stem_tokens: tuple[str, ...]


def _stem_tokens(
  tokens: tuple[str, ...], drop_tokens: frozenset[str]
) -> tuple[str, ...]:
  stemmed = tuple(t for t in tokens if t not in drop_tokens)
  return stemmed or tokens


class IptvOrgIndex:
  """In-memory exact & stem lookup index built from `iptv-org`."""

  def __init__(self) -> None:
    self._by_id: dict[str, tuple[IptvOrgChannelInfo, bool]] = {}
    self._entries: list[
      tuple[
        IptvOrgChannelInfo,
        bool,
        frozenset[str],
        tuple[_IndexedForm, ...],
      ]
    ] = []
    self._by_exact: dict[str, list[int]] = defaultdict(list)
    self._by_stem: dict[str, list[int]] = defaultdict(list)
    self._active_country_keys: set[tuple[str, str]] = set()
    self._closed_unreplaced_country_keys: set[tuple[str, str]] = set()
    self._closed_unreplaced_ids: set[str] = set()
    self._feed_city_by_callsign: dict[str, str] = {}
    self._station_count = 0

  def feed_city_for_callsign(self, callsign: str | None) -> str | None:
    """Return broadcast city from `feeds.json` UN/LOCODE for an OTA callsign."""
    if not callsign:
      return None
    up = callsign.strip().upper()
    stem = re.sub(r"(?:-?(?:DT|TV|HD))+$", "", up)
    return self._feed_city_by_callsign.get(
      up
    ) or self._feed_city_by_callsign.get(stem)

  @property
  def is_empty(self) -> bool:
    """Return True when the index holds zero stations."""
    return self._station_count == 0

  @property
  def station_count(self) -> int:
    """Return the number of active stations indexed."""
    return self._station_count

  @classmethod
  def from_json_payloads(
    cls,
    channels_raw: Sequence[Any],
    feeds_raw: Sequence[Any] = (),
  ) -> IptvOrgIndex:
    """Construct `IptvOrgIndex` resolving `replaced_by` and closed stations."""
    idx = cls()

    raw_by_id: dict[str, Mapping[str, Any]] = {}
    for entry in channels_raw:
      if not isinstance(entry, Mapping):
        continue
      cid = str(entry.get("id") or "").strip()
      if cid:
        raw_by_id[cid] = entry

    ota_feed_re = re.compile(r"^([CWK][A-Z]{2,4})(?:-?(?:DT|TV|HD))?(?:-?1)?$")
    langs_by_id: dict[str, list[str]] = defaultdict(list)
    seen_main_lang_ids: set[str] = set()
    raw_feed_callsigns: list[tuple[str, str]] = []
    cids_by_callsign: dict[str, set[str]] = defaultdict(set)

    for feed in feeds_raw:
      if not isinstance(feed, Mapping):
        continue
      cid = str(feed.get("channel") or "").strip()
      if not cid:
        continue
      raw_ch = raw_by_id.get(cid)
      if raw_ch is not None and bool(raw_ch.get("is_nsfw")):
        continue
      is_live_channel = raw_ch is None or not raw_ch.get("closed")
      feed_city = ""
      raw_areas = feed.get("broadcast_area")
      if isinstance(raw_areas, list):
        for area in raw_areas:
          mapped_city = LOCODE_CITY_MAP.get(str(area).strip())
          if mapped_city:
            feed_city = mapped_city
            break
      for raw_fc in (feed.get("id"), feed.get("name")):
        fc = str(raw_fc or "").strip().upper()
        m_ota = ota_feed_re.match(fc)
        if m_ota:
          for cand_cs in (fc, m_ota.group(1)):
            if feed_city:
              idx._feed_city_by_callsign.setdefault(cand_cs, feed_city)
            if is_live_channel:
              raw_feed_callsigns.append((cid, cand_cs))
              cids_by_callsign[cand_cs].add(cid)

      raw_langs = feed.get("languages")
      if not isinstance(raw_langs, list):
        continue
      clean_langs = [str(lg).strip().lower() for lg in raw_langs if lg]
      if (
        bool(feed.get("is_main"))
        and cid not in seen_main_lang_ids
        and clean_langs
      ):
        seen_main_lang_ids.add(cid)
        langs_by_id[cid] = list(
          dict.fromkeys([*clean_langs, *langs_by_id[cid]])
        )
      elif clean_langs:
        langs_by_id[cid] = list(
          dict.fromkeys([*langs_by_id[cid], *clean_langs])
        )

    # Disambiguate shared ATSC multiplex callsigns (e.g. `WPTZ`, `WCAX`,
    # `WVNY`): bind a shared callsign only when unique or targeting the primary
    # US broadcast network (`NBC.us`, `CBS.us`, `ABC.us`, `Fox.us`, `MNT.us`).
    feed_callsigns_by_id: dict[str, list[str]] = defaultdict(list)
    for cid, cand_cs in raw_feed_callsigns:
      owners = cids_by_callsign[cand_cs]
      if len(owners) > 1 and cid.lower() not in _PRIMARY_US_NETWORK_IDS:
        continue
      if cand_cs not in feed_callsigns_by_id[cid]:
        feed_callsigns_by_id[cid].append(cand_cs)

    def _build_active_info(raw_ch: Mapping[str, Any]) -> IptvOrgChannelInfo:
      cid = str(raw_ch["id"]).strip()
      country = str(raw_ch.get("country") or "").strip().upper()
      raw_alts = raw_ch.get("alt_names")
      alts = (
        tuple(str(a).strip() for a in raw_alts if str(a).strip())
        if isinstance(raw_alts, list)
        else ()
      )
      raw_cats = raw_ch.get("categories")
      cats = (
        tuple(str(c).strip().lower() for c in raw_cats if str(c).strip())
        if isinstance(raw_cats, list)
        else ()
      )
      flangs = tuple(langs_by_id.get(cid, ()))
      if not flangs and country in COUNTRY_FALLBACK_ISO3_LANG:
        flangs = (COUNTRY_FALLBACK_ISO3_LANG[country],)
      return IptvOrgChannelInfo(
        channel_id=cid,
        name=str(raw_ch.get("name") or cid).strip(),
        country=country,
        alt_names=alts,
        categories=cats,
        languages=flangs,
      )

    active_info_by_id: dict[str, IptvOrgChannelInfo] = {}
    for cid, entry in raw_by_id.items():
      if bool(entry.get("is_nsfw")) or entry.get("closed"):
        continue
      active_info_by_id[cid] = _build_active_info(entry)

    idx._station_count = len(active_info_by_id)

    def _entry_meta_quals(info: IptvOrgChannelInfo) -> frozenset[str]:
      quals: set[str] = set(
        COUNTRY_QUALIFIER_TOKENS.get(info.country, frozenset())
      )
      if info.languages:
        quals.update(
          LANG_ISO3_QUALIFIER_TOKENS.get(info.languages[0], frozenset())
        )
      return frozenset(quals)

    def _extract_forms(
      raw_ch: Mapping[str, Any], cid: str, meta_quals: frozenset[str]
    ) -> list[_IndexedForm]:
      labels: list[str] = [str(raw_ch.get("name") or "")]
      raw_alts = raw_ch.get("alt_names")
      if isinstance(raw_alts, list):
        labels.extend(str(alt) for alt in raw_alts)
      labels.extend(feed_callsigns_by_id.get(cid, ()))
      labels.append(cid.split(".", 1)[0])

      drop_tokens = GENERIC_BROADCAST_TOKENS | meta_quals
      seen_compact: set[str] = set()
      forms: list[_IndexedForm] = []
      for label in labels:
        compact = compact_alnum(label)
        toks = tokenize_station_name(label)
        if compact and toks and compact not in seen_compact:
          seen_compact.add(compact)
          stoks = _stem_tokens(toks, drop_tokens)
          forms.append(
            _IndexedForm(
              compact=compact,
              tokens=toks,
              stem_compact="".join(stoks),
              stem_tokens=stoks,
            )
          )
      return forms

    def _register_entry(
      info: IptvOrgChannelInfo,
      was_replaced: bool,
      forms: list[_IndexedForm],
      index_country: str,
      meta_quals: frozenset[str],
    ) -> None:
      entry_idx = len(idx._entries)
      idx._entries.append((info, was_replaced, meta_quals, tuple(forms)))
      exact_keys: set[str] = set()
      stem_keys: set[str] = set()
      for form in forms:
        if not was_replaced:
          idx._active_country_keys.add((index_country, form.compact))
        exact_keys.add(form.compact)
        if len(form.stem_compact) >= 3:
          stem_keys.add(form.stem_compact)
      for ek in exact_keys:
        idx._by_exact[ek].append(entry_idx)
      for sk in stem_keys:
        idx._by_stem[sk].append(entry_idx)

    # 1. Index all active channels first so active records rank ahead of
    #    redirects
    for cid, info in active_info_by_id.items():
      raw_ch = raw_by_id[cid]
      idx._by_id[cid.lower()] = (info, False)
      mquals = _entry_meta_quals(info)
      forms = _extract_forms(raw_ch, cid, mquals)
      _register_entry(info, False, forms, info.country, mquals)

    # 2. Process `closed` channels: follow `replaced_by` chains or mark
    #    permanently defunct
    for cid, raw_ch in raw_by_id.items():
      if bool(raw_ch.get("is_nsfw")) or not raw_ch.get("closed"):
        continue

      cur: Mapping[str, Any] | None = raw_ch
      seen: set[str] = {cid}
      resolved_target: IptvOrgChannelInfo | None = None
      for _ in range(5):
        if cur is None:
          break
        rep_raw = str(cur.get("replaced_by") or "").strip()
        if not rep_raw:
          break
        rep_id = rep_raw.split("@", 1)[0].strip()
        if not rep_id or rep_id in seen:
          break
        seen.add(rep_id)
        if rep_id in active_info_by_id:
          resolved_target = active_info_by_id[rep_id]
          break
        cur = raw_by_id.get(rep_id)

      country = str(raw_ch.get("country") or "").strip().upper()

      if resolved_target is not None:
        mquals = _entry_meta_quals(resolved_target)
        closed_forms = _extract_forms(raw_ch, cid, mquals)
        idx._by_id.setdefault(cid.lower(), (resolved_target, True))
        _register_entry(resolved_target, True, closed_forms, country, mquals)
      else:
        closed_forms = _extract_forms(raw_ch, cid, frozenset())
        idx._closed_unreplaced_ids.add(cid.lower())
        for form in closed_forms:
          idx._closed_unreplaced_country_keys.add((country, form.compact))

    return idx

  def is_permanently_closed_alias(
    self, alias: str, *, country: str = "CA"
  ) -> bool:
    """Return True if `alias` names only a shut-down unreplaced channel."""
    k = compact_alnum(alias)
    if not k:
      return False
    iso2 = normalize_country_iso2(country)
    probe_countries = NEIGHBOR_BROADCAST_COUNTRIES.get(iso2, (iso2,))
    if any((c, k) in self._active_country_keys for c in probe_countries):
      return False
    return any(
      (c, k) in self._closed_unreplaced_country_keys for c in probe_countries
    )

  def has_id(self, tvg_id: str | None) -> bool:
    """Return True if `tvg_id` maps to an active or replaced station."""
    if not tvg_id:
      return False
    return tvg_id.strip().lower() in self._by_id

  def is_permanently_closed_id(self, tvg_id: str | None) -> bool:
    """Return True if `tvg_id` is permanently closed with no replacement."""
    if not tvg_id:
      return False
    low = tvg_id.strip().lower()
    return low in self._closed_unreplaced_ids and low not in self._by_id

  def filter_active_aliases(
    self,
    aliases: Sequence[str],
    *,
    primary_name: str,
    country: str = "CA",
  ) -> list[str]:
    """Drop closed defunct station aliases while keeping `primary_name`."""
    if self.is_empty:
      return list(aliases)
    primary_norm = compact_alnum(primary_name)
    filtered: list[str] = []
    for alias in aliases:
      if compact_alnum(alias) == primary_norm:
        filtered.append(alias)
        continue
      if self.is_permanently_closed_alias(alias, country=country):
        continue
      filtered.append(alias)
    return filtered or [primary_name]

  @staticmethod
  def _match_form_similarity(
    q_comp: str,
    q_toks: tuple[str, ...],
    form: _IndexedForm,
    *,
    meta_qualifiers: frozenset[str],
  ) -> float:
    if q_comp == form.compact:
      return 1.0
    q_nums = {t for t in q_toks if t.isdigit()}
    c_nums = {t for t in form.tokens if t.isdigit()}
    if q_nums != c_nums:
      return 0.0

    q_set_raw = set(q_toks)
    c_set = set(form.tokens)
    explicit_lang_toks = q_set_raw & ALL_LANG_QUALIFIER_TOKENS
    if explicit_lang_toks and not (
      explicit_lang_toks & (c_set | meta_qualifiers)
    ):
      return 0.0

    q_stem = _stem_tokens(q_toks, GENERIC_BROADCAST_TOKENS | meta_qualifiers)
    q_stem_comp = "".join(q_stem)
    if q_stem_comp != form.stem_compact or len(form.stem_compact) < 3:
      return 0.0

    q_stem_set = set(q_stem)
    c_stem_set = set(form.stem_tokens)
    if (q_stem_set ^ c_stem_set) & IPTV_ORG_SPINOFF_TOKENS:
      return 0.0
    return 0.96

  def lookup(
    self,
    name: str,
    *,
    tvg_id: str | None = None,
    callsign: str | None = None,
    aliases: Sequence[str] = (),
    country: str = "CA",
  ) -> IptvOrgMatch | None:
    """Match a lineup slot via O(1) exact and symmetric-stem `iptv-org` keys."""
    if self.is_empty:
      return None

    if tvg_id:
      low_id = tvg_id.strip().lower()
      if low_id in self._by_id:
        hit = self._by_id[low_id]
        return IptvOrgMatch(
          channel=hit[0],
          was_replaced=hit[1],
          similarity=1.0,
        )

    no_paren = PAREN_STRIP_RE.sub("", name).strip()
    no_paren_comp = compact_alnum(no_paren)
    brand_upper = no_paren_comp.upper()
    if brand_upper in US_NETWORK_CANONICAL_IDS:
      canon_id = US_NETWORK_CANONICAL_IDS[brand_upper].lower()
      if canon_id in self._by_id:
        hit = self._by_id[canon_id]
        return IptvOrgMatch(
          channel=hit[0],
          was_replaced=hit[1],
          similarity=1.0,
        )

    no_paren_brand_toks = (
      set(tokenize_station_name(no_paren)) - GENERIC_BROADCAST_TOKENS
    )
    cs_clean = callsign.strip() if callsign and callsign.strip() else ""
    cs_comp = compact_alnum(cs_clean)
    has_distinct_brand_title = bool(
      no_paren_comp
      and cs_comp
      and no_paren_comp != cs_comp
      and not cs_comp.startswith(no_paren_comp)
    )

    probe_strings: list[tuple[str, bool]] = [
      (name, False),
      (no_paren, False),
      *((a, False) for a in aliases),
    ]
    if cs_clean:
      probe_strings.append((cs_clean, has_distinct_brand_title))

    parsed_probes: list[tuple[str, tuple[str, ...], bool]] = []
    seen_probes: set[str] = set()
    for raw_probe, is_cs_only in probe_strings:
      comp = compact_alnum(raw_probe)
      toks = tokenize_station_name(raw_probe)
      if len(comp) >= 3 and toks and comp not in seen_probes:
        seen_probes.add(comp)
        parsed_probes.append((comp, toks, is_cs_only))

    if not parsed_probes:
      return None

    iso2 = normalize_country_iso2(country)
    pref_countries = NEIGHBOR_BROADCAST_COUNTRIES.get(iso2, (iso2, "US", "GB"))
    country_bonus_map: dict[str, float] = {
      ctry: (0.14 if rank == 0 else 0.08 if rank == 1 else 0.0)
      for rank, ctry in enumerate(pref_countries)
    }

    cand_entry_indices: set[int] = set()
    for comp, toks, _is_cs_only in parsed_probes:
      if comp in self._by_exact:
        cand_entry_indices.update(self._by_exact[comp])
      if comp in self._by_stem:
        cand_entry_indices.update(self._by_stem[comp])
      gen_stem = "".join(_stem_tokens(toks, GENERIC_BROADCAST_TOKENS))
      meta_stem = "".join(_stem_tokens(toks, ALL_META_QUALIFIER_TOKENS))
      for key in (gen_stem, meta_stem):
        if len(key) >= 3:
          if key in self._by_exact:
            cand_entry_indices.update(self._by_exact[key])
          if key in self._by_stem:
            cand_entry_indices.update(self._by_stem[key])

    best_score = -1.0
    best_sim = 0.0
    best_entry: tuple[IptvOrgChannelInfo, bool] | None = None

    for e_idx in cand_entry_indices:
      info, was_replaced, meta_quals, forms = self._entries[e_idx]
      max_sim = 0.0
      max_sim_q_len = 0
      max_sim_q_comp = ""
      max_sim_exact_toks = False
      for q_comp, q_toks, is_cs_only in parsed_probes:
        if is_cs_only and no_paren_brand_toks:
          info_toks = set(
            tokenize_station_name(f"{info.name} {' '.join(info.alt_names)}")
          )
          if not (no_paren_brand_toks & info_toks):
            continue
        for form in forms:
          sim = self._match_form_similarity(
            q_comp, q_toks, form, meta_qualifiers=meta_quals
          )
          if sim > max_sim or (sim == max_sim and len(q_comp) > max_sim_q_len):
            max_sim = sim
            max_sim_q_len = len(q_comp)
            max_sim_q_comp = q_comp
            max_sim_exact_toks = q_toks == form.tokens
            if max_sim >= 1.0 and max_sim_q_len >= 8:
              break
        if max_sim >= 1.0 and max_sim_q_len >= 8:
          break

      if max_sim < 0.78:
        continue
      # Foreign non-neighbor stations require near-exact match (>= 7 chars, or
      # exact token boundaries when 7 chars) so short acronyms never collide.
      if info.country not in country_bonus_map and (
        max_sim < 0.96
        or max_sim_q_len < 7
        or (max_sim_q_len == 7 and not max_sim_exact_toks)
      ):
        continue
      # Protect short channels with distinct callsigns (`Star`/`STARBL`) from
      # closed rebrands or secondary `alt_names` (`Star!.ca`/`E!.ca`).
      if (
        max_sim_q_len <= 4
        and cs_comp
        and (was_replaced or compact_alnum(info.name) != max_sim_q_comp)
        and len(cs_comp) >= 5
        and cs_comp not in {form.compact for form in forms}
      ):
        continue

      c_bonus = country_bonus_map.get(info.country, -0.05)
      cat_bonus = 0.02 if info.categories else 0.0
      rep_adj = -0.01 if was_replaced else 0.0
      composite = max_sim + c_bonus + cat_bonus + rep_adj
      if composite > best_score:
        best_score = composite
        best_sim = max_sim
        best_entry = (info, was_replaced)

    if best_entry is None:
      return None

    return IptvOrgMatch(
      channel=best_entry[0],
      was_replaced=best_entry[1],
      similarity=round(best_sim, 4),
    )


IPTV_ORG_DATASETS: tuple[str, ...] = (
  "blocklist",
  "categories",
  "channels",
  "cities",
  "countries",
  "feeds",
  "languages",
  "logos",
  "regions",
  "subdivisions",
  "timezones",
)


def default_iptv_org_data_dir() -> Path:
  """Return the packaged static `iptv-org` data directory."""
  return Path(__file__).resolve().parents[1] / "data" / "iptv_org"


@dataclass(frozen=True, slots=True)
class IptvOrgManifest:
  """Provenance and SHA-256 manifest for a built static `iptv-org` bundle."""

  upstream_repository: str
  upstream_commit: str
  license: str
  patch_sha256: str
  content_digest: str
  datasets: tuple[str, ...] = ()
  counts: dict[str, int] = field(default_factory=dict)
  files: dict[str, str] = field(default_factory=dict)

  @property
  def revision_tag(self) -> str:
    """Return short deterministic revision tag for snapshot invalidation."""
    return f"{self.upstream_commit[:12]}:{self.content_digest[:12]}"

  @classmethod
  def from_dict(cls, raw: Mapping[str, Any]) -> IptvOrgManifest:
    """Parse and validate `manifest.json` mapping."""
    upstream_repo = str(raw.get("upstream_repository") or "").strip()
    upstream_commit = str(raw.get("upstream_commit") or "").strip()
    content_digest = str(raw.get("content_digest") or "").strip()
    if not upstream_commit or not content_digest:
      raise IptvOrgError(
        "Malformed iptv-org manifest.json: missing upstream_commit or "
        "content_digest"
      )
    raw_datasets = raw.get("datasets")
    datasets = (
      tuple(str(item) for item in raw_datasets)
      if isinstance(raw_datasets, list)
      else ()
    )
    raw_counts = raw.get("counts")
    counts = (
      {str(k): int(v) for k, v in raw_counts.items()}
      if isinstance(raw_counts, Mapping)
      else {}
    )
    raw_files = raw.get("files")
    files = (
      {str(k): str(v) for k, v in raw_files.items()}
      if isinstance(raw_files, Mapping)
      else {}
    )
    return cls(
      upstream_repository=upstream_repo,
      upstream_commit=upstream_commit,
      license=str(raw.get("license") or "Unlicense"),
      patch_sha256=str(raw.get("patch_sha256") or ""),
      content_digest=content_digest,
      datasets=datasets,
      counts=counts,
      files=files,
    )


@dataclass(slots=True)
class IptvOrgLoadResult:
  """Result of loading Bellhop's static pinned `iptv-org` channel index."""

  index: IptvOrgIndex
  manifest: IptvOrgManifest | None
  revision: str


_INDEX_CACHE: dict[tuple[Path, str, int, int, int, int], IptvOrgLoadResult] = {}


def clear_iptv_org_cache() -> None:
  """Clear in-memory cached `IptvOrgIndex` instances (used by tests)."""
  _INDEX_CACHE.clear()


class IptvOrgStore:
  """Static pinned `iptv-org` dataset reader with in-process index cache."""

  def __init__(self, data_dir: Path | None = None) -> None:
    self._data_dir = (
      data_dir if data_dir is not None else default_iptv_org_data_dir()
    )

  @property
  def data_dir(self) -> Path:
    """Directory holding `<dataset>.json.gz` (or `.json`) & `manifest.json`."""
    return self._data_dir

  def is_available(self) -> bool:
    """Return True if both `channels` and `feeds` datasets exist on disk."""
    for name in ("channels", "feeds"):
      if not (
        (self._data_dir / f"{name}.json.gz").is_file()
        or (self._data_dir / f"{name}.json").is_file()
      ):
        return False
    return True

  def _resolve_dataset_path(self, name: str) -> Path:
    gz_path = self._data_dir / f"{name}.json.gz"
    if gz_path.is_file():
      return gz_path
    plain_path = self._data_dir / f"{name}.json"
    if plain_path.is_file():
      return plain_path
    raise IptvOrgError(
      f"Pinned iptv-org dataset {name!r} not found under {self._data_dir}; "
      "run `python3 third_party/iptv_org/build.py` to build static data."
    )

  def load_manifest(self) -> IptvOrgManifest:
    """Load and parse `manifest.json` from `self.data_dir`."""
    manifest_path = self._data_dir / "manifest.json"
    if not manifest_path.is_file():
      raise IptvOrgError(
        f"Pinned iptv-org manifest.json not found at {manifest_path}; "
        "run `python3 third_party/iptv_org/build.py` to build static data."
      )
    try:
      raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
      raise IptvOrgError(
        f"Failed reading iptv-org manifest {manifest_path}: {exc}"
      ) from exc
    if not isinstance(raw, Mapping):
      raise IptvOrgError(
        f"Malformed iptv-org manifest {manifest_path}: expected JSON object"
      )
    return IptvOrgManifest.from_dict(raw)

  def load_dataset(
    self,
    name: str,
    *,
    verify_sha256: str | None = None,
  ) -> list[dict[str, Any]]:
    """Load one `.json.gz` or `.json` dataset list from `self.data_dir`."""
    path = self._resolve_dataset_path(name)
    try:
      raw_bytes = path.read_bytes()
    except OSError as exc:
      raise IptvOrgError(f"Failed reading {path}: {exc}") from exc

    if verify_sha256 is not None:
      actual_hash = hashlib.sha256(raw_bytes).hexdigest()
      if actual_hash != verify_sha256:
        raise IptvOrgError(
          f"SHA-256 mismatch for {path}: "
          f"expected {verify_sha256}, got {actual_hash}"
        )

    try:
      text = (
        gzip.decompress(raw_bytes).decode("utf-8")
        if path.suffix == ".gz"
        else raw_bytes.decode("utf-8")
      )
      parsed = json.loads(text)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
      raise IptvOrgError(f"Failed decoding {path}: {exc}") from exc

    if not isinstance(parsed, list):
      raise IptvOrgError(f"Expected JSON array in {path}")
    return parsed

  def _expected_hash_for(
    self, manifest: IptvOrgManifest, path: Path, name: str
  ) -> str:
    expected = manifest.files.get(path.name) or manifest.files.get(name)
    if not expected:
      raise IptvOrgError(
        f"Manifest missing SHA-256 entry for {path.name} in {self._data_dir}"
      )
    return expected

  def _cache_revision_key(
    self, *, verify_manifest: bool
  ) -> tuple[IptvOrgManifest | None, str, tuple[Path, str, int, int, int, int]]:
    ch_path = self._resolve_dataset_path("channels")
    fd_path = self._resolve_dataset_path("feeds")
    ch_st = ch_path.stat()
    fd_st = fd_path.stat()
    manifest_path = self._data_dir / "manifest.json"
    if manifest_path.is_file():
      manifest = self.load_manifest()
      rev = manifest.revision_tag
    elif verify_manifest:
      # Trigger standard missing-manifest error cleanly.
      manifest = self.load_manifest()
      rev = manifest.revision_tag
    else:
      manifest = None
      ch_hash = hashlib.sha256(ch_path.read_bytes()).hexdigest()
      fd_hash = hashlib.sha256(fd_path.read_bytes()).hexdigest()
      rev = hashlib.sha256(f"{ch_hash}:{fd_hash}".encode()).hexdigest()[:24]

    cache_key = (
      self._data_dir.resolve(),
      rev,
      ch_st.st_mtime_ns,
      ch_st.st_size,
      fd_st.st_mtime_ns,
      fd_st.st_size,
    )
    return manifest, rev, cache_key

  def load_index(self, *, verify_manifest: bool = False) -> IptvOrgLoadResult:
    """Load and cache `IptvOrgIndex` from `self.data_dir`."""
    manifest, rev, cache_key = self._cache_revision_key(
      verify_manifest=verify_manifest
    )
    ch_verify: str | None = None
    fd_verify: str | None = None
    if verify_manifest:
      assert manifest is not None
      ch_path = self._resolve_dataset_path("channels")
      fd_path = self._resolve_dataset_path("feeds")
      ch_verify = self._expected_hash_for(manifest, ch_path, "channels")
      fd_verify = self._expected_hash_for(manifest, fd_path, "feeds")
      # Verify file digests even if `_INDEX_CACHE` already holds this revision.
      for p, exp in ((ch_path, ch_verify), (fd_path, fd_verify)):
        act = hashlib.sha256(p.read_bytes()).hexdigest()
        if act != exp:
          raise IptvOrgError(
            f"SHA-256 mismatch for {p}: expected {exp}, got {act}"
          )

    cached = _INDEX_CACHE.get(cache_key)
    if cached is not None:
      return cached

    channels_data = self.load_dataset("channels", verify_sha256=ch_verify)
    feeds_data = self.load_dataset("feeds", verify_sha256=fd_verify)
    index = IptvOrgIndex.from_json_payloads(channels_data, feeds_data)
    res = IptvOrgLoadResult(index=index, manifest=manifest, revision=rev)
    _INDEX_CACHE[cache_key] = res
    return res

"""Schedules Direct raw station importer and heuristic query builder."""

from __future__ import annotations

import collections
import re
from collections.abc import Mapping, Sequence
from typing import Any

from bellhop.pipeline.matching.models import (
  ALNUM_STRIP_RE,
  NON_CALLSIGN_WORDS,
  BindingHint,
  MatchQuery,
  clean_empty_brackets,
  folded_norm,
)
from bellhop.pipeline.matching.taxonomy import IptvOrgTaxonomy

_LANG_SPLIT_RE = re.compile(r"[-_]")

ISO3_TO_IPTV_COUNTRY: dict[str, str] = {
  "ARE": "AE",
  "ARG": "AR",
  "AUS": "AU",
  "AUT": "AT",
  "BEL": "BE",
  "BGD": "BD",
  "BRA": "BR",
  "BRB": "BB",
  "CAN": "CA",
  "CHE": "CH",
  "CHL": "CL",
  "CHN": "CN",
  "COL": "CO",
  "CUB": "CU",
  "DEU": "DE",
  "DOM": "DO",
  "ECU": "EC",
  "EGY": "EG",
  "ESP": "ES",
  "FRA": "FR",
  "GBR": "UK",
  "GRC": "GR",
  "HKG": "HK",
  "HRV": "HR",
  "IND": "IN",
  "IRL": "IE",
  "ISR": "IL",
  "ITA": "IT",
  "JPN": "JP",
  "KOR": "KR",
  "LBN": "LB",
  "MEX": "MX",
  "NLD": "NL",
  "NZL": "NZ",
  "PAK": "PK",
  "PER": "PE",
  "PHL": "PH",
  "POL": "PL",
  "PRI": "PR",
  "PRT": "PT",
  "QAT": "QA",
  "ROU": "RO",
  "RUS": "RU",
  "SAU": "SA",
  "SRB": "RS",
  "TUR": "TR",
  "TWN": "TW",
  "UKR": "UA",
  "USA": "US",
  "VEN": "VE",
  "VNM": "VN",
}

BCP47_TO_ISO639_3: dict[str, str] = {
  "ar": "ara",
  "bn": "ben",
  "cmn": "cmn",
  "de": "deu",
  "el": "ell",
  "en": "eng",
  "es": "spa",
  "fil": "fil",
  "fr": "fra",
  "he": "heb",
  "hi": "hin",
  "hr": "hrv",
  "it": "ita",
  "iu": "iku",
  "ja": "jpn",
  "ko": "kor",
  "ml": "mal",
  "mr": "mar",
  "nl": "nld",
  "pa": "pan",
  "pl": "pol",
  "pt": "por",
  "ro": "ron",
  "ru": "rus",
  "sr": "srp",
  "ta": "tam",
  "te": "tel",
  "tl": "tgl",
  "tr": "tur",
  "uk": "ukr",
  "ur": "urd",
  "vi": "vie",
  "yue": "yue",
  "zh": "zho",
}

LANG_FEED_EXPANSIONS: dict[str, tuple[str, ...]] = {
  "cmn": ("cmn", "zho"),
  "fil": ("fil", "tgl"),
  "tgl": ("tgl", "fil"),
  "yue": ("yue", "zho"),
}

LANG_DIASPORA_COUNTRIES: dict[str, tuple[str, ...]] = {
  "ara": ("SA", "QA", "AE", "LB", "EG", "UK"),
  "ben": ("IN", "CA", "UK"),
  "cmn": ("CN", "HK", "TW", "CA", "US"),
  "deu": ("DE", "AT", "CH"),
  "ell": ("GR", "CA", "US"),
  "fil": ("PH", "US", "CA"),
  "fra": ("CA", "FR", "BE", "CH"),
  "heb": ("IL", "US"),
  "hin": ("IN", "CA", "UK"),
  "hrv": ("HR",),
  "ita": ("IT", "CA", "US"),
  "jpn": ("JP", "US"),
  "kor": ("KR", "US"),
  "mal": ("IN", "CA", "UK"),
  "mar": ("IN", "CA", "UK"),
  "pan": ("IN", "CA", "UK"),
  "por": ("PT", "BR", "CA", "US"),
  "rus": ("RU", "US", "CA"),
  "spa": ("US", "MX", "ES", "CO", "AR", "PE", "CL", "EC", "VE", "DO"),
  "srp": ("RS",),
  "tam": ("IN", "CA", "UK"),
  "tel": ("IN", "CA", "UK"),
  "tgl": ("PH", "US", "CA"),
  "ukr": ("UA", "CA"),
  "urd": ("PK", "IN", "CA", "UK"),
  "vie": ("VN", "US"),
  "yue": ("CN", "HK", "TW", "CA", "US"),
  "zho": ("CN", "HK", "TW", "CA", "US"),
}

LANG_DIASPORA_REGIONS: dict[str, tuple[str, ...]] = {
  "ara": ("MENA",),
  "spa": ("LATAM",),
}

SD_AFFILIATE_TO_CHANNEL_ID: dict[str, str] = {
  "American Broadcasting Company": "ABC.us",
  "CBS Television Network": "CBS.us",
  "CW Plus": "TheCWPlus.us",
  "Canadian Broadcasting Corporation": "CBCTelevision.ca",
  "Citytv": "Citytv.ca",
  "Fox Entertainment": "Fox.us",
  "GLOBAL": "GlobalTelevisionNetwork.ca",
  "MyNetworkTV": "MNT.us",
  "National Broadcasting Company": "NBC.us",
  "Noovo": "Noovo.ca",
  "Public Broadcasting Service": "PBS.us",
  "Société Radio-Canada": "IciRadioCanadaTele.ca",
  "TVA": "TVA.ca",
  "Telemundo": "Telemundo.us",
  "The CW Television Network": "TheCW.us",
  "UniMas": "UniMas.us",
  "Univision": "Univision.us",
  "CTV": "CTV.ca",
  "CTV2": "CTV2.ca",
}

_EAST_STATES: frozenset[str] = frozenset(
  {
    "CT",
    "DC",
    "DE",
    "FL",
    "GA",
    "IN",
    "KY",
    "MA",
    "MD",
    "ME",
    "MI",
    "NB",
    "NC",
    "NH",
    "NJ",
    "NL",
    "NS",
    "NY",
    "OH",
    "ON",
    "PA",
    "PE",
    "QC",
    "RI",
    "SC",
    "VA",
    "VT",
    "WV",
  }
)
_PACIFIC_STATES: frozenset[str] = frozenset(
  {"BC", "CA", "NV", "OR", "WA", "YT"}
)
_CENTRAL_STATES: frozenset[str] = frozenset(
  {
    "AL",
    "AR",
    "IA",
    "IL",
    "KS",
    "LA",
    "MB",
    "MN",
    "MO",
    "MS",
    "ND",
    "NE",
    "OK",
    "SD",
    "SK",
    "TN",
    "TX",
    "WI",
  }
)
_MOUNTAIN_STATES: frozenset[str] = frozenset(
  {"AB", "AZ", "CO", "ID", "MT", "NM", "NT", "UT", "WY"}
)
_STATE_DIRS: tuple[tuple[frozenset[str], str], ...] = (
  (_EAST_STATES, "East"),
  (_PACIFIC_STATES, "West"),
  (_CENTRAL_STATES, "Central"),
  (_MOUNTAIN_STATES, "Mountain"),
)

_NON_LINEAR_NAME_RE = re.compile(
  r"(?i)^music\s+choice:|^(?:direct\s*tv|directv)\s*(?:dt)?\d{2,4}$"
  r"|^bell\s+fbt[lv]\d+$|^(?:epg\s+)?local\s+origination$"
  r"|^time\s+shifting\s+information\b|\b(?:on\s+demand|sur\s+demande)\b"
  r"|\(alternate\)\s*$"
)

_OTA_CALLSIGN_RE = re.compile(
  r"^([KW][A-Z]{2,3}|C[BFHIJKTV][A-Z]{2,3})"
  r"(?:(DT\d*|TV|HD|SD|CD|LP|LD|CAB))?$"
)
_TECH_NAME_RE = re.compile(r"(?i)\b(4K|UHD|FHD|HDTV|HD|SD)\b")
_GLUED_RES_NUM_RE = re.compile(r"(?i)\b(HD|SD)(\d+)\b")
_DIR_NAME_RE = re.compile(
  r"(?i)\b(East|West|Pacific|Atlantic|Mountain|Central|National)\b"
)
_TZ_ABBREV_TO_DIRECTION: dict[str, str] = {
  "ET": "East",
  "EST": "East",
  "EDT": "East",
  "PT": "Pacific",
  "PST": "Pacific",
  "PDT": "Pacific",
  "MT": "Mountain",
  "MST": "Mountain",
  "MDT": "Mountain",
  "CT": "Central",
  "CST": "Central",
  "CDT": "Central",
  "AT": "Atlantic",
  "AST": "Atlantic",
  "ADT": "Atlantic",
}
_TZ_ABBREV_RE = re.compile(
  r"\b(EST|EDT|CST|CDT|MST|MDT|PST|PDT|AST|ADT|ET|CT|MT|PT)\b(?!\s*&)"
)
_UHD_TOKEN_RE = re.compile(r"(?i)\b(?:4K|UHD)\b")
_BOILERPLATE_RE = re.compile(
  r"(?i)(?:\s*-\s*out\s+of\s+market.*$|\s+blackout\b.*$"
  r"|\bout\s+of\s+market(?:\s+feed)?\b|\bouter\s+market(?:\s+feed)?\b"
  r"|\bblackout\b|\bb/o\b|\(non-[a-z]+\s+feed\)|\[charter\]"
  r"|\((?:hd|sd)\s+feed\)|\bsatellite\s+feed\b"
  r"|\b(?:hd|sd|us|canadian)\s+feed\b|\(pacific\s+[a-z]\s+feed\)"
  r"|\binc\.?\b|\b(?:FHD|HDTV|HD|SD)\b)"
)
_TRAIL_FALLBACK_SUFFIX_RE = re.compile(
  r"(?i)(?:\s+(?:Canada|Canadian|USA|U\.S\.|US|North\s+America|"
  r"East|West|Pacific|Atlantic|Mountain|Central|National|Alt|Stream|Feed|"
  r"Delayed|"
  r"(?-i:EST|EDT|CST|CDT|MST|MDT|PST|PDT|AST|ADT|ET|CT|MT|PT)))+\s*$"
)
_STANDALONE_LANG_MOD_RE = re.compile(
  r"(?i)\s+(?:English|French|Fran[cç]ais|Spanish|Espa[nñ]ol)(?=\s*\()"
)
_PAREN_NOISE_RE = re.compile(
  r"(?i)^(?:east|west|pacific|atlantic|mountain|central|national|"
  r"est|edt|cst|cdt|mst|mdt|pst|pdt|ast|adt|et|ct|mt|pt|delayed|"
  r"us|usa|ca|canada|uk|fr|en|french|english|spanish|north\s+america|"
  r"hd|sd|feed|hd\s+feed|sd\s+feed|us\s+feed|canadian\s+feed|"
  r"pacific\s+[a-z]\s+feed|alternate)$"
)
_PAREN_RE = re.compile(r"\(([^()]+)\)")
_PAREN_LEAD_WS_RE = re.compile(r"\(\s+")
_PAREN_TRAIL_WS_RE = re.compile(r"\s+\)")


def _clean_spaces(text: str) -> str:
  tight = _PAREN_TRAIL_WS_RE.sub(")", _PAREN_LEAD_WS_RE.sub("(", text))
  return clean_empty_brackets(tight).strip(" -:./")


def parse_sd_bcp47_tag(raw_tag: object) -> tuple[str | None, str | None]:
  """Extract `(iso639_3, country_iso2)` from one SD BCP-47 language tag."""
  tag = str(raw_tag or "").strip()
  if not tag:
    return (None, None)
  parts = _LANG_SPLIT_RE.split(tag)
  lang = BCP47_TO_ISO639_3.get(parts[0].lower())
  cc: str | None = None
  if len(parts) >= 2:
    reg = parts[1].upper()
    if len(reg) == 2 and reg.isalpha():
      cc = "UK" if reg == "GB" else reg
  return (lang, cc)


def resolve_sd_primary_language(
  station: Mapping[str, Any],
  *,
  valid_langs: Mapping[str, Any] | None = None,
) -> tuple[str, tuple[str, ...], str | None, tuple[str, ...]]:
  """Resolve primary ISO-639-3 language, expanded feeds, and country subtags."""
  raw_langs = list(station.get("broadcastLanguage") or ())
  raw_desc_langs = list(station.get("descriptionLanguage") or ())
  expanded: list[str] = []
  primary_lang = ""
  primary_cc: str | None = None
  secondary_ccs: list[str] = []

  def _is_valid(lg: str) -> bool:
    return valid_langs is None or lg in valid_langs

  for idx, raw in enumerate(raw_langs):
    iso_prim, cand_cc = parse_sd_bcp47_tag(raw)
    if iso_prim:
      if not primary_lang:
        primary_lang = iso_prim
      for exp in LANG_FEED_EXPANSIONS.get(iso_prim, (iso_prim,)):
        if _is_valid(exp) and exp not in expanded:
          expanded.append(exp)
    if cand_cc is not None:
      if idx == 0 and primary_cc is None:
        primary_cc = cand_cc
      elif cand_cc != primary_cc and cand_cc not in secondary_ccs:
        secondary_ccs.append(cand_cc)

  if not primary_lang:
    primary_lang = "eng"
  if not expanded:
    expanded = [primary_lang]

  if primary_lang == "eng" and raw_desc_langs:
    dl_iso, dcc = parse_sd_bcp47_tag(raw_desc_langs[0])
    if dl_iso and dl_iso != "eng" and _is_valid(dl_iso):
      primary_lang = dl_iso
      prepended = [
        exp
        for exp in LANG_FEED_EXPANSIONS.get(dl_iso, (dl_iso,))
        if _is_valid(exp)
      ]
      expanded = prepended + [lg for lg in expanded if lg not in prepended]
      if dcc is not None and primary_cc is None:
        primary_cc = dcc
        if dcc in secondary_ccs:
          secondary_ccs.remove(dcc)

  return (primary_lang, tuple(expanded), primary_cc, tuple(secondary_ccs))


def infer_direction_from_stations(
  stations: Sequence[Mapping[str, Any]],
) -> str | None:
  """Infer dominant timezone feed ('East'/'West') from broadcaster states."""
  counts: collections.Counter[str] = collections.Counter()
  for st in stations:
    bc = st.get("broadcaster")
    if not isinstance(bc, Mapping):
      continue
    state = str(bc.get("state") or "").strip().upper()
    for state_set, label in _STATE_DIRS:
      if state in state_set:
        counts[label] += 1
        break
  if not counts:
    return None
  top_dir, top_cnt = counts.most_common(1)[0]
  return top_dir if top_cnt > 0 else None


class SdLineupImporter:
  """Translates raw Schedules Direct station dicts into `MatchQuery` records."""

  def __init__(
    self,
    lineup_id: str,
    tax: IptvOrgTaxonomy,
    *,
    default_direction: str | None = None,
  ) -> None:
    self.lineup_id = lineup_id
    self._tax = tax
    self.home_country = "CA" if lineup_id.upper().startswith("CAN-") else "US"
    self.default_direction = default_direction

  def _parse_languages(
    self,
    station: Mapping[str, Any],
  ) -> tuple[str, tuple[str, ...], str | None, tuple[str, ...]]:
    prim, expanded, prim_cc, sec_ccs = resolve_sd_primary_language(
      station, valid_langs=self._tax.language_names
    )
    valid_ccs = self._tax.country_names
    return (
      prim,
      expanded,
      prim_cc if prim_cc in valid_ccs else None,
      tuple(cc for cc in sec_ccs if cc in valid_ccs),
    )

  def _build_preferences(
    self,
    explicit_country: str | None,
    bc_country: str | None,
    primary_subtag_country: str | None,
    secondary_subtag_countries: tuple[str, ...],
    primary_lang: str,
    expanded_langs: tuple[str, ...],
  ) -> tuple[BindingHint, ...]:
    prefs: list[BindingHint] = []
    seen: set[BindingHint] = set()
    allow_untyped_lang = primary_lang != "fra"

    def add_hint(
      *,
      country: str | None = None,
      region: str | None = None,
      lang: str | None = None,
      fast: bool | None = False,
    ) -> None:
      hint = BindingHint(
        country=country,
        region=region,
        subdivision=None,
        lang=lang,
        fast=fast,
      )
      if hint not in seen:
        seen.add(hint)
        prefs.append(hint)

    def add_country_block(cc: str) -> None:
      for lg in expanded_langs:
        add_hint(country=cc, lang=lg, fast=False)
      for lg in expanded_langs:
        add_hint(country=cc, lang=lg, fast=None)
      if allow_untyped_lang:
        add_hint(country=cc, lang=None, fast=False)
        add_hint(country=cc, lang=None, fast=None)

    if explicit_country:
      add_country_block(explicit_country)
    if bc_country:
      add_country_block(bc_country)
    if primary_subtag_country and primary_subtag_country != bc_country:
      add_country_block(primary_subtag_country)

    add_country_block(self.home_country)

    for sec_cc in secondary_subtag_countries:
      add_country_block(sec_cc)

    if primary_lang != "eng":
      for lg_d in expanded_langs:
        if lg_d == "eng":
          continue
        for cc in LANG_DIASPORA_COUNTRIES.get(lg_d, ()):
          add_country_block(cc)
        for reg in LANG_DIASPORA_REGIONS.get(lg_d, ()):
          for lg in expanded_langs:
            add_hint(region=reg, lang=lg, fast=False)

    neighbors = ("US",) if self.home_country == "CA" else ("CA",)
    for ncc in neighbors:
      add_country_block(ncc)
    for lg in expanded_langs:
      add_hint(region="NORAM", lang=lg, fast=False)
    if allow_untyped_lang:
      add_hint(region="NORAM", lang=None, fast=False)

    if not allow_untyped_lang:
      add_hint(country=self.home_country, lang=None, fast=False)
      add_hint(country=self.home_country, lang=None, fast=None)

    return tuple(prefs)

  def _extract_tech_and_direction(
    self,
    name: str,
    cs_alnum: str,
  ) -> tuple[tuple[str, ...], tuple[str, ...]]:
    tech: list[str] = []
    for tok in _TECH_NAME_RE.findall(name):
      norm = "HD" if tok.upper() == "HDTV" else tok.upper()
      if norm not in tech:
        tech.append(norm)
    for tok, _num in _GLUED_RES_NUM_RE.findall(name):
      norm = tok.upper()
      if norm not in tech:
        tech.append(norm)
    if not tech and cs_alnum:
      if cs_alnum.endswith(("HDTV", "HD")):
        tech.append("HD")
      elif cs_alnum.endswith("SD"):
        tech.append("SD")

    directions: list[str] = []
    for tok in _DIR_NAME_RE.findall(name):
      norm = tok.capitalize()
      if norm not in directions:
        directions.append(norm)
    for tok in _TZ_ABBREV_RE.findall(name):
      tz_dir = _TZ_ABBREV_TO_DIRECTION.get(tok.upper())
      if tz_dir and tz_dir not in directions:
        directions.append(tz_dir)
    return tuple(tech), tuple(directions)

  def _build_titles(
    self,
    name: str,
    callsign: str,
    cs_alnum: str,
    *,
    include_callsign_fallback: bool,
  ) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    work = _BOILERPLATE_RE.sub(" ", name)
    work = _GLUED_RES_NUM_RE.sub(r"\2", work)
    work = re.sub(r"(?i)\bctv\s+two\b", "CTV 2", work)
    if re.match(r"(?i)^directv\s+\S+", work):
      cand = re.sub(r"(?i)^directv\s+", "", work).strip()
      if len(ALNUM_STRIP_RE.sub("", cand.upper())) >= 3:
        work = cand
    raw_title = _clean_spaces(work)

    fallbacks: list[str] = []
    seen_fb: set[str] = {folded_norm(raw_title)}

    def add_fb(val: str, *, min_folded: int = 3) -> None:
      cleaned = _clean_spaces(val)
      fl = folded_norm(cleaned)
      if not cleaned or fl in seen_fb:
        return
      if len(fl) < min_folded and cleaned.upper() != "E":
        return
      seen_fb.add(fl)
      fallbacks.append(cleaned)

    outside_parens = _clean_spaces(_PAREN_RE.sub(" ", raw_title))
    if _UHD_TOKEN_RE.search(raw_title):
      add_fb(_UHD_TOKEN_RE.sub(" ", raw_title))
      add_fb(_UHD_TOKEN_RE.sub(" ", outside_parens))
    add_fb(outside_parens)

    for inner in _PAREN_RE.findall(raw_title):
      inner_c = _clean_spaces(inner)
      if len(
        ALNUM_STRIP_RE.sub("", inner_c.upper())
      ) >= 2 and not _PAREN_NOISE_RE.match(inner_c):
        add_fb(inner_c, min_folded=2)

    for base in (raw_title, outside_parens):
      if not base:
        continue
      for sep in ("/", " - "):
        if sep in base:
          for part in base.split(sep):
            add_fb(part)
      if ": " in base:
        add_fb(base.split(": ", 1)[0])
      add_fb(re.sub(r"(?i)\binternational\b", "Internacional", base))
      add_fb(re.sub(r"(?i)\bfran[cç]ais\b", "French", base))
      add_fb(
        re.sub(
          r"(?i)\s+(?:channel|network|tv|television)\s+"
          r"(?=(?:en\s+)?espa[nñ]ol\b|french\b|fran[cç]ais\b|spanish\b)",
          " ",
          base,
        )
      )
      add_fb(_TRAIL_FALLBACK_SUFFIX_RE.sub("", base))
      add_fb(_STANDALONE_LANG_MOD_RE.sub("", base))

    callsign_fallbacks: list[str] = []
    seen_cs: set[str] = set(seen_fb)
    if include_callsign_fallback and cs_alnum:
      raw_words = folded_norm(raw_title).split()
      raw_word_set = set(raw_words)

      def _add_cs_cand(cand: str, min_fl: int) -> None:
        cleaned = _clean_spaces(cand)
        fl = folded_norm(cleaned)
        if not cleaned or fl in seen_cs:
          return
        if len(fl) < min_fl and cleaned.upper() != "E":
          return
        if len(raw_words) >= 2 and len(fl) >= 4 and fl in raw_word_set:
          return
        seen_cs.add(fl)
        callsign_fallbacks.append(cleaned)

      _add_cs_cand(callsign, 1 if callsign.upper() == "E" else 2)
      stem = re.sub(r"(?:HD|SD|DT|D|C|CA|US)$", "", cs_alnum)
      if len(stem) >= 3 or (cs_alnum in {"EHD", "ESD"} and stem == "E"):
        _add_cs_cand(stem, 1 if stem == "E" else 3)

    return raw_title, tuple(fallbacks), tuple(callsign_fallbacks)

  def parse(self, station: Mapping[str, Any]) -> MatchQuery:
    """Convert one raw SD `station` dict into a `MatchQuery`."""
    sid = str(station["stationID"])
    name = str(station.get("name") or "").strip()
    callsign = str(station.get("callsign") or "").strip()
    cs_alnum = ALNUM_STRIP_RE.sub("", callsign.upper())
    aff_raw = station.get("affiliate")
    affiliate = str(aff_raw).strip() if aff_raw else ""

    if bool(station.get("isRadioStation")) or _NON_LINEAR_NAME_RE.search(name):
      return MatchQuery(
        category_name=self.lineup_id,
        stream_name=name or callsign,
        dropped=True,
        ota_affiliates=False,
        source_id=sid,
      )

    bc = station.get("broadcaster")
    bc_dict = bc if isinstance(bc, Mapping) else {}
    bc_raw_cc = str(bc_dict.get("country") or "").strip().upper()
    bc_country = ISO3_TO_IPTV_COUNTRY.get(bc_raw_cc)

    (
      primary_lang,
      expanded_langs,
      primary_subtag_country,
      secondary_subtag_countries,
    ) = self._parse_languages(station)
    if (
      re.search(r"(?i)\b(?:en\s+)?espa[nñ]ol\b", name)
      and expanded_langs[0] != "spa"
    ):
      expanded_langs = (
        "spa",
        *(lg for lg in expanded_langs if lg != "spa"),
      )
      if primary_lang == "eng":
        primary_lang = "spa"

    explicit_country = (
      "CA"
      if bc_country == "US"
      and re.search(r"(?i)\b(?:canada|canadian\s+feed)\b", name)
      else None
    )
    prefs = self._build_preferences(
      explicit_country,
      bc_country,
      primary_subtag_country,
      secondary_subtag_countries,
      primary_lang,
      expanded_langs,
    )

    tech_tags, direction_tags = self._extract_tech_and_direction(name, cs_alnum)
    affiliate_cid = SD_AFFILIATE_TO_CHANNEL_ID.get(affiliate)
    m_ota = _OTA_CALLSIGN_RE.match(cs_alnum)
    callsign_hints: tuple[str, ...] = ()
    if m_ota:
      stem, suf = m_ota.group(1), m_ota.group(2)
      has_bc_city = bool(str(bc_dict.get("city") or "").strip())
      is_3letter_us = len(stem) == 3 and stem[0] in ("K", "W")
      if (
        suf
        or affiliate_cid is not None
        or has_bc_city
        or (not is_3letter_us and stem not in NON_CALLSIGN_WORDS)
      ):
        callsign_hints = (cs_alnum, stem) if cs_alnum != stem else (cs_alnum,)

    if (
      affiliate_cid is not None
      and not callsign_hints
      and (direction_tags or not re.match(r"^[CKWX]", cs_alnum))
    ):
      affiliate_cid = None
    is_ota = bool(affiliate_cid or callsign_hints)

    city_raw = str(bc_dict.get("city") or "").strip() if is_ota else ""
    location_hints = (city_raw,) if city_raw else ()
    state_raw = str(bc_dict.get("state") or "").strip() if is_ota else ""
    subdiv_hint: str | None = None
    if state_raw and bc_country:
      try:
        subdiv_hint = self._tax.resolve_subdivision(
          state_raw, country=bc_country
        )
      except ValueError:
        subdiv_hint = None

    raw_title, fallback_titles, callsign_fallbacks = self._build_titles(
      name,
      callsign,
      cs_alnum,
      include_callsign_fallback=(not is_ota),
    )

    p0 = prefs[0] if prefs else BindingHint()
    return MatchQuery(
      category_name=self.lineup_id,
      stream_name=name or callsign,
      raw_title=raw_title,
      fallback_titles=fallback_titles,
      preferences=prefs,
      primary_country=p0.country,
      primary_region=p0.region,
      primary_has_lang=(p0.lang is not None),
      ota_affiliates=is_ota,
      location_hints=location_hints,
      subdivision_hint=subdiv_hint,
      direction_tags=direction_tags,
      tech_tags=tech_tags,
      source_id=sid,
      affiliate_channel_id=affiliate_cid,
      callsign_hints=callsign_hints,
      default_direction=self.default_direction,
      callsign_fallbacks=callsign_fallbacks,
      allow_global_unambiguous=True,
    )

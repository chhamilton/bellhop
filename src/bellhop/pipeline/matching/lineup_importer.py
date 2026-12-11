"""Schedules Direct lineup importer and deterministic logo ranking."""

from __future__ import annotations

import collections
import re
from collections.abc import Mapping, Sequence
from typing import Any

from bellhop.pipeline.matching.models import (
  NON_CALLSIGN_WORDS,
  BindingHint,
  LogoInfo,
  MatchQuery,
  folded_norm,
)
from bellhop.pipeline.matching.taxonomy import IptvOrgTaxonomy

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

_NON_LINEAR_NAME_RES: tuple[re.Pattern[str], ...] = (
  re.compile(r"(?i)^music\s+choice:"),
  re.compile(r"(?i)^(?:direct\s*tv|directv)\s*(?:dt)?\d{2,4}$"),
  re.compile(r"(?i)^bell\s+fbt[lv]\d+$"),
  re.compile(r"(?i)^(?:epg\s+)?local\s+origination$"),
  re.compile(r"(?i)^time\s+shifting\s+information\b"),
  re.compile(r"(?i)\b(?:on\s+demand|sur\s+demande)\b"),
  re.compile(r"(?i)\(alternate\)\s*$"),
)

_OTA_CALLSIGN_RE = re.compile(
  r"^([KW][A-Z]{3}|C[BFHIJKTV][A-Z]{2,3})(?:(DT\d*|TV|HD|SD|CD|LP|LD))?$"
)
_TECH_NAME_RE = re.compile(r"(?i)\b(4K|UHD|FHD|HDTV|HD|SD)\b")
_DIR_NAME_RE = re.compile(
  r"(?i)\b(East|West|Pacific|Atlantic|Mountain|Central|National)\b"
)
_BOILERPLATE_RES: tuple[tuple[re.Pattern[str], str], ...] = (
  (re.compile(r"(?i)\s*-\s*out\s+of\s+market.*$"), " "),
  (re.compile(r"(?i)\bout\s+of\s+market(?:\s+feed)?\b"), " "),
  (re.compile(r"(?i)\bouter\s+market(?:\s+feed)?\b"), " "),
  (re.compile(r"(?i)\s+blackout\b.*$"), " "),
  (re.compile(r"(?i)\bblackout\b"), " "),
  (re.compile(r"(?i)\bb/o\b"), " "),
  (re.compile(r"(?i)\(non-[a-z]+\s+feed\)"), " "),
  (re.compile(r"(?i)\[charter\]"), " "),
  (re.compile(r"(?i)\((?:hd|sd)\s+feed\)"), " "),
  (re.compile(r"(?i)\bsatellite\s+feed\b"), " "),
  (re.compile(r"(?i)\b(?:hd|sd|us|canadian)\s+feed\b"), " "),
  (re.compile(r"(?i)\(pacific\s+[a-z]\s+feed\)"), " "),
  (re.compile(r"(?i)\binc\.?\b"), " "),
  (re.compile(r"(?i)\b(?:4K|UHD|FHD|HDTV|HD|SD)\b"), " "),
)
_TRAIL_FALLBACK_SUFFIX_RE = re.compile(
  r"(?i)(?:\s+(?:Canada|Canadian|USA|U\.S\.|US|North\s+America|"
  r"East|West|Pacific|Atlantic|Mountain|Central|National|Alt|Stream|Feed))+\s*$"
)
_PAREN_NOISE_RE = re.compile(
  r"(?i)^(?:east|west|pacific|atlantic|mountain|central|national|"
  r"us|usa|ca|canada|uk|fr|en|french|english|spanish|north\s+america|"
  r"hd|sd|feed|hd\s+feed|sd\s+feed|us\s+feed|canadian\s+feed|"
  r"pacific\s+[a-z]\s+feed|alternate)$"
)
_PAREN_RE = re.compile(r"\(([^()]+)\)")
_NON_ALPHA_RE = re.compile(r"[^A-Za-z0-9]+")


def _clean_spaces(text: str) -> str:
  text = re.sub(r"\(\s*\)|\[\s*\]", " ", text)
  return " ".join(text.split()).strip(" -:./")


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
    if state in _EAST_STATES:
      counts["East"] += 1
    elif state in _PACIFIC_STATES:
      counts["West"] += 1
    elif state in _CENTRAL_STATES:
      counts["Central"] += 1
    elif state in _MOUNTAIN_STATES:
      counts["Mountain"] += 1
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
    raw_langs: list[Any],
    raw_desc_langs: list[Any] | None = None,
  ) -> tuple[str, tuple[str, ...], str | None, tuple[str, ...]]:
    expanded: list[str] = []
    primary_lang = ""
    primary_subtag_country: str | None = None
    secondary_subtag_countries: list[str] = []

    for idx, raw in enumerate(raw_langs):
      tag = str(raw or "").strip()
      if not tag:
        continue
      parts = re.split(r"[-_]", tag)
      iso_prim = BCP47_TO_ISO639_3.get(parts[0].lower())
      if iso_prim and not primary_lang:
        primary_lang = iso_prim
      if iso_prim:
        for exp in LANG_FEED_EXPANSIONS.get(iso_prim, (iso_prim,)):
          if exp in self._tax.language_names and exp not in expanded:
            expanded.append(exp)
      if len(parts) >= 2:
        reg = parts[1].upper()
        if len(reg) == 2 and reg.isalpha():
          cand_cc = "UK" if reg == "GB" else reg
          if cand_cc in self._tax.country_names:
            if idx == 0 and primary_subtag_country is None:
              primary_subtag_country = cand_cc
            elif (
              cand_cc != primary_subtag_country
              and cand_cc not in secondary_subtag_countries
            ):
              secondary_subtag_countries.append(cand_cc)

    if not primary_lang:
      primary_lang = "eng"
    if not expanded:
      expanded = [primary_lang]

    if primary_lang == "eng" and raw_desc_langs:
      dtag = str(raw_desc_langs[0] or "").strip()
      if dtag:
        dparts = re.split(r"[-_]", dtag)
        dl_iso = BCP47_TO_ISO639_3.get(dparts[0].lower())
        if dl_iso and dl_iso != "eng" and dl_iso in self._tax.language_names:
          primary_lang = dl_iso
          prepended = [
            exp
            for exp in LANG_FEED_EXPANSIONS.get(dl_iso, (dl_iso,))
            if exp in self._tax.language_names
          ]
          expanded = prepended + [lg for lg in expanded if lg not in prepended]
          if len(dparts) >= 2 and primary_subtag_country is None:
            dreg = dparts[1].upper()
            if len(dreg) == 2 and dreg.isalpha():
              dcc = "UK" if dreg == "GB" else dreg
              if dcc in self._tax.country_names:
                primary_subtag_country = dcc
                if dcc in secondary_subtag_countries:
                  secondary_subtag_countries.remove(dcc)

    return (
      primary_lang,
      tuple(expanded),
      primary_subtag_country,
      tuple(secondary_subtag_countries),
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
    return tuple(tech), tuple(directions)

  def _build_titles(
    self,
    name: str,
    callsign: str,
    cs_alnum: str,
    *,
    include_callsign_fallback: bool,
  ) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    work = name
    for pat, repl in _BOILERPLATE_RES:
      work = pat.sub(repl, work)
    work = re.sub(r"(?i)\bctv\s+two\b", "CTV 2", work)
    if re.match(r"(?i)^directv\s+\S+", work):
      cand = re.sub(r"(?i)^directv\s+", "", work).strip()
      if len(_NON_ALPHA_RE.sub("", cand)) >= 3:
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
    add_fb(outside_parens)

    for inner in _PAREN_RE.findall(raw_title):
      inner_c = _clean_spaces(inner)
      if len(_NON_ALPHA_RE.sub("", inner_c)) >= 2 and not _PAREN_NOISE_RE.match(
        inner_c
      ):
        add_fb(inner_c, min_folded=2)

    for base in (raw_title, outside_parens):
      if "/" in base:
        for part in base.split("/"):
          add_fb(part)
      if " - " in base:
        for part in base.split(" - "):
          add_fb(part)
      if ": " in base:
        add_fb(base.split(": ", 1)[0])

    for base in (raw_title, outside_parens):
      if not base:
        continue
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

    for base in (raw_title, outside_parens):
      if not base:
        continue
      add_fb(_TRAIL_FALLBACK_SUFFIX_RE.sub("", base))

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
    cs_alnum = _NON_ALPHA_RE.sub("", callsign.upper())
    aff_raw = station.get("affiliate")
    affiliate = str(aff_raw).strip() if aff_raw else ""

    if bool(station.get("isRadioStation")) or any(
      pat.search(name) for pat in _NON_LINEAR_NAME_RES
    ):
      return MatchQuery(
        category_name=self.lineup_id,
        stream_name=name or callsign,
        is_separator=False,
        dropped=True,
        rule_id="sd_non_linear_drop",
        matched_rules=("sd_non_linear_drop",),
        raw_title="",
        fallback_titles=(),
        preferences=(),
        primary_country=None,
        primary_region=None,
        primary_has_lang=False,
        ota_affiliates=False,
        location_hints=(),
        subdivision_hint=None,
        timeshift=None,
        direction_tags=(),
        tech_tags=(),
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
    ) = self._parse_languages(
      list(station.get("broadcastLanguage") or ()),
      list(station.get("descriptionLanguage") or ()),
    )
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
      if (
        suf
        or affiliate_cid is not None
        or has_bc_city
        or stem not in NON_CALLSIGN_WORDS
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
      is_separator=False,
      dropped=False,
      rule_id="sd_station",
      matched_rules=("sd_station",),
      raw_title=raw_title,
      fallback_titles=fallback_titles,
      preferences=prefs,
      primary_country=p0.country,
      primary_region=p0.region,
      primary_has_lang=(p0.lang is not None),
      ota_affiliates=is_ota,
      location_hints=location_hints,
      subdivision_hint=subdiv_hint,
      timeshift=None,
      direction_tags=direction_tags,
      tech_tags=tech_tags,
      source_id=sid,
      affiliate_channel_id=affiliate_cid,
      callsign_hints=callsign_hints,
      default_direction=self.default_direction,
      callsign_fallbacks=callsign_fallbacks,
    )


_FORMAT_RANK: dict[str, int] = {
  "PNG": 4,
  "WEBP": 3,
  "JPEG": 2,
  "JPG": 2,
  "SVG": 1,
}
_MONOCHROME_TAGS: frozenset[str] = frozenset({"white", "black", "dark", "gray"})
_SD_CAT_ORDER: dict[str, int] = {
  "dark": 3,
  "light": 2,
  "gray": 1,
  "white": 0,
}


def select_station_logo(
  raw_station: Mapping[str, Any] | None,
  iptv_org_logos: Sequence[LogoInfo],
  matched_feed_id: str | None,
) -> str | None:
  """Select highest-quality logo URL from SD `stationLogo[]` and `iptv-org`.

  Prefers universal transparent raster formats (`PNG` > `WebP` > `JPEG` > `SVG`
  fallback), full-color assets over monochrome variants, higher bounded
  pixel area (`min(w, 512) * min(h, 512)`), exact feed matches, and
  Gracenote CDN reliability on ties.
  """
  # Sort key: (in_use, fmt, not_mono, area, feed_exact, sd_tie, cat_rank)
  candidates: list[tuple[tuple[int, int, int, int, int, int, int], str]] = []

  for lg in iptv_org_logos:
    url = lg.url.strip()
    if not url.startswith(("http://", "https://")):
      continue
    fmt = lg.fmt.upper()
    if not fmt:
      low_path = url.split("?", 1)[0].lower()
      if low_path.endswith(".png"):
        fmt = "PNG"
      elif low_path.endswith(".webp"):
        fmt = "WEBP"
      elif low_path.endswith((".jpg", ".jpeg")):
        fmt = "JPEG"
      elif low_path.endswith(".svg"):
        fmt = "SVG"
    fmt_rank = _FORMAT_RANK.get(fmt, 0)
    in_use = 1 if lg.in_use else 0
    is_mono = bool(set(lg.tags) & _MONOCHROME_TAGS)
    not_mono = 0 if is_mono else 1
    w = max(0, lg.width)
    h = max(0, lg.height)
    area = min(w, 512) * min(h, 512) if (w > 0 and h > 0) else 0
    feed_exact = 1 if (matched_feed_id and lg.feed == matched_feed_id) else 0
    candidates.append(
      ((in_use, fmt_rank, not_mono, area, feed_exact, 0, 0), url)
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
      if not url.startswith(("http://", "https://")):
        continue
      cat = str(entry.get("category") or "").strip().lower()
      not_mono = 0 if cat in {"white", "gray"} else 1
      cat_rank = _SD_CAT_ORDER.get(cat, 2)
      w_raw = entry.get("width")
      h_raw = entry.get("height")
      w = int(w_raw) if isinstance(w_raw, (int, float)) else 360
      h = int(h_raw) if isinstance(h_raw, (int, float)) else 270
      area = min(max(w, 0), 512) * min(max(h, 0), 512)
      candidates.append(
        ((1, _FORMAT_RANK["PNG"], not_mono, area, 0, 1, cat_rank), url)
      )

  if not candidates:
    return None
  candidates.sort(key=lambda item: item[0], reverse=True)
  return candidates[0][1]

"""Shared lineup normalization, SD/HD pairing, and alias derivation.

Normalizes provider titles/callsigns, pairs SD/HD channels, infers regions and
languages, and assigns 2D dial groups via `dial_grouping`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from bellhop.common.dial import (
  SUBCHANNEL_CHNO_BASE,
  default_channel_number,
  dial_sort_key,
)
from bellhop.common.text_utils import (
  compact_alnum,
  dedupe_casefold,
  strip_accents,
)
from bellhop.pipeline.dial_grouping import assign_dial_contiguous_groups
from bellhop.pipeline.iptv_org import IptvOrgIndex
from bellhop.pipeline.lineup_loader import (
  _load_official_logo_index,
  is_bell_fibe_lineup,
)
from bellhop.pipeline.matcher_vocab import (
  CA_METRO_MARKERS,
  CALLSIGN_ROOT_RE,
  INITIALISM_SKIP_WORDS,
  LETTER_DIGIT_RE,
  OTA_CALLSIGN_RE,
  PAREN_CITY_RE,
  US_METRO_MARKERS,
  US_OTA_CALLSIGN_RE,
  US_OTA_VIRTUAL_DIGIT_RE,
)
from bellhop.pipeline.models import LineupChannel

TRAILING_NOISE_RE = re.compile(
  r"(?:\bChannel\s+\d+\b|\bNational\s+Schedule\b|\bNetwork\s+Feed\b"
  r"|\b(?:Satellite|Canadian|National|Cable|SD|HD|Outer\s+Market|Out\s+of\s+Market)\s+Feed\b"
  r"|\b(?:Out\s+of\s+Market|Outer\s+Market|Time\s+Shifting)\b"
  r"|\bBlackout(?:\s+[A-Za-z]+)?\b|\bB/O\b|\[CHARTER\]"
  r"|\bTelevision\s+Inc\.?\b|\bCable\s+Network\b"
  r"|\bSchedule\b|\bAffiliate\b)",
  re.IGNORECASE,
)
HD_SUFFIX_RE = re.compile(
  r"(?:\s+(?:HD|FHD|4K|UHD|DT|SD)|\s*-\s*(?:HD|DT))$", re.IGNORECASE
)
CALLSIGN_HD_SUFFIX_RE = re.compile(
  r"(?:FHD|UHD|HD|SD|-HD|-SD|-DT|DT)$", re.IGNORECASE
)
CALLSIGN_PAC_SUFFIX_RE = re.compile(r"(?:HDP|HDW|PA|WST)$", re.IGNORECASE)
LOCAL_CALLSIGN_CITY_RE = re.compile(
  r"^([A-Z0-9-]{3,8})\s+([A-Za-zÀ-ÿ .'-]+),\s*([A-Za-zÀ-ÿ .'-]+?)(?:\s*\(([^()]+)\))?$"
)

COUNTRY_PARENS = frozenset(
  {
    "canada",
    "usa",
    "us",
    "u.s.",
    "united states",
    "north america",
    "latin america",
    "uk",
    "france",
    "korea",
    "international",
    "english",
    "french",
    "french hd",
    "english hd",
    "spanish",
    "east",
    "west",
    "pacific",
    "atlantic",
    "central",
    "mountain",
    "hd",
    "sd",
    "echostar",
    "starchoice",
    "rogers cable",
    "french entry point",
    "charter",
  }
)

_DESCRIPTOR_PAREN_TOKENS = frozenset(
  {
    "north",
    "south",
    "latin",
    "central",
    "america",
    "asia",
    "europe",
    "korea",
    "india",
    "china",
    "canada",
    "canadian",
    "usa",
    "us",
    "united",
    "states",
    "uk",
    "france",
    "french",
    "francais",
    "english",
    "anglais",
    "spanish",
    "espanol",
    "arabic",
    "international",
    "national",
    "regional",
    "local",
    "east",
    "west",
    "pacific",
    "atlantic",
    "mountain",
    "hd",
    "fhd",
    "uhd",
    "4k",
    "sd",
    "dt",
    "feed",
    "cable",
    "satellite",
    "rogers",
    "bell",
    "shaw",
    "starchoice",
    "echostar",
    "directv",
    "charter",
    "entry",
    "point",
    "b",
    "o",
    "blackout",
    "vod",
    "demand",
    "montreal",
    "quebec",
    "city",
    "toronto",
    "ottawa",
    "vancouver",
    "calgary",
    "edmonton",
    "winnipeg",
    "halifax",
    "moncton",
    "ontario",
    "alberta",
    "victoria",
    "barrie",
    "durham",
    "peterborough",
    "regina",
    "kingston",
    "london",
    "burlington",
    "plattsburgh",
    "vermont",
    "vt",
    "new",
    "york",
    "ny",
    "los",
    "angeles",
    "chicago",
    "detroit",
    "seattle",
    "boston",
  }
)

_COUNTRY_SUFFIX_RE = re.compile(
  r"\s+(?:Canada|USA|U\.S\.A\.|US)$", re.IGNORECASE
)
_GENERIC_SINGLE_BRAND_TOKENS = frozenset(
  {
    "tv",
    "news",
    "sports",
    "sport",
    "movies",
    "movie",
    "music",
    "radio",
    "plus",
    "life",
    "world",
    "channel",
    "network",
    "comedy",
    "drama",
    "cinema",
    "action",
    "family",
    "kids",
  }
)
_BRAND_SYNONYMS: dict[str, tuple[str, ...]] = {
  "ms now": ("MSNBC",),
  "the movie channel": ("TMC",),
  "the movie channel extra": ("TMC Extra",),
  "history 2": ("H2",),
  "oxygen true crime": ("Oxygen",),
  "assemblee nationale": (
    "Le Canal de l'Assemblee",
    "Canal de l'Assemblee",
  ),
}

INITIALISM_END_NOUNS = frozenset(
  {
    "network",
    "television",
    "channel",
    "broadcasting",
    "legislature",
    "parliament",
    "corporation",
    "entertainment",
    "movies",
  }
)

FRENCH_KEYWORDS = frozenset(
  {
    "radio-canada",
    "ici",
    "tva",
    "noovo",
    "rds",
    "lcn",
    "rdi",
    "tele-quebec",
    "telequebec",
    "unis",
    "tv5",
    "meteo media",
    "meteomedia",
    "super ecran",
    "cinemama",
    "cinepop",
    "canal vie",
    "canal d",
    "zeste",
    "evasion",
    "historia",
    "series plus",
    "series+",
    "addik",
    "illico",
    "elle fictions",
    "temoin",
    "prisme",
    "teletoon fr",
    "tele-mag",
    "matv",
    "savoir",
    "assemblee nationale",
    "cpac fr",
    "ami-tele",
    "canal m",
    "musiqueplus",
    "france 2",
    "france 3",
    "france 24",
    "tv5monde",
    "bfm",
    "tf1",
    "m6",
    "planete+",
    "mewa",
    "cbft",
    "cfjp",
    "cftm",
    "civm",
    "cftu",
  }
)

SPANISH_KEYWORDS = frozenset(
  {
    "espanol",
    "spanish",
    "telemundo",
    "univision",
    "unimas",
    "galavision",
    "tudn",
    "azteca",
    "cinelatino",
    "cine latino",
    "cine estelar",
    "centroamerica",
    "centroamericatv",
    "telefe",
    "caracol international",
    "nuestra tele",
    "teleritmo",
    "mexicanal",
    "multimedios",
    "estrella tv",
    "estrellatv",
  }
)

_FRENCH_KEYWORD_RE = re.compile(
  r"(?<![a-z0-9])(?:"
  + "|".join(
    re.escape(k) for k in sorted(FRENCH_KEYWORDS, key=len, reverse=True)
  )
  + r")(?![a-z0-9])",
  re.IGNORECASE,
)
_SPANISH_KEYWORD_RE = re.compile(
  r"(?<![a-z0-9])(?:"
  + "|".join(
    re.escape(k) for k in sorted(SPANISH_KEYWORDS, key=len, reverse=True)
  )
  + r")(?![a-z0-9])",
  re.IGNORECASE,
)


@dataclass(slots=True)
class RawProviderSlot:
  """Intermediate channel slot extracted from an upstream lineup backend."""

  chno: int
  raw_name: str
  channel_number: str = ""
  callsign: str | None = None
  network_name: str | None = None
  station_id: str | None = None
  logo_url: str | None = None
  language: str | None = None
  country: str = "CAN"
  is_hd_hint: bool | None = None


@dataclass(slots=True)
class _ParsedSlot:
  slot: RawProviderSlot
  clean_name: str
  base_identity_key: str
  base_callsign: str
  is_hd: bool
  language: str
  regions: list[str]
  aliases: list[str] = field(default_factory=list)


def _is_descriptor_paren(text: str) -> bool:
  """Return True if a parenthetical holds only geo/language/provider terms."""
  toks = re.findall(r"[a-z0-9]+", strip_accents(text.strip().lower()))
  return bool(toks) and all(t in _DESCRIPTOR_PAREN_TOKENS for t in toks)


def _extract_callsign_variants(
  callsign: str, display: str
) -> tuple[str, str, str, bool]:
  """Return `(cs_base, cs_root, cs_dir_trimmed, is_pacific)` from callsign."""
  cs_clean = callsign.strip()
  cs_base = CALLSIGN_HD_SUFFIX_RE.sub("", cs_clean).strip("-")
  is_pacific = False
  if CALLSIGN_PAC_SUFFIX_RE.search(cs_base):
    cs_root = CALLSIGN_PAC_SUFFIX_RE.sub("", cs_base).strip("-")
    is_pacific = True
  else:
    if cs_base.upper().endswith(("-W", "-P")):
      is_pacific = True
    cs_root = CALLSIGN_ROOT_RE.sub("", cs_base).strip("-")

  disp_low = display.lower()
  disp_comp = compact_alnum(display)
  disp_words_cs = re.findall(r"[a-z0-9]+", strip_accents(disp_low))
  disp_first_word = disp_words_cs[0] if disp_words_cs else ""
  cs_root_up = cs_root.upper()
  if US_OTA_VIRTUAL_DIGIT_RE.match(cs_root_up) and (
    any(
      disp_words_cs[i : i + 2] == [cs_root_up[:4].lower(), cs_root_up[4:]]
      for i in range(len(disp_words_cs) - 1)
    )
    or any(
      b in disp_words_cs for b in ("cbs", "nbc", "abc", "fox", "pbs", "cw")
    )
  ):
    cs_root = cs_root[:4]
    cs_root_up = cs_root.upper()
  cs_dir_trimmed = cs_root
  if len(cs_root) >= 4 and (
    (
      cs_root_up[-1] in {"E", "W", "P"}
      and any(d in disp_low for d in ("pacific", "west", "east"))
    )
    or cs_root_up in {"YTVP", "YTVW", "YTVE"}
  ):
    cs_dir_trimmed = cs_root[:-1]
    if cs_root_up[-1] in {"W", "P"} and "east" not in disp_low:
      is_pacific = True
  elif re.match(r"^[CWK][A-Z]{3}[PW]$", cs_root_up) or (
    len(cs_root) >= 4
    and not OTA_CALLSIGN_RE.match(cs_root.lower())
    and cs_root_up[-1] in {"P", "W"}
    and cs_root_up[:-1].lower() in {disp_comp, disp_first_word}
    and not disp_comp.endswith(cs_root_up.lower())
  ):
    cs_dir_trimmed = cs_root[:-1]
    is_pacific = True
  elif (
    len(cs_root) >= 4
    and cs_root_up.endswith("HW")
    and (not disp_comp.endswith(cs_root_up.lower()))
  ):
    cs_dir_trimmed = cs_root[:-2]
    is_pacific = True
  return cs_base, cs_root, cs_dir_trimmed, is_pacific


def _clean_station_title(
  raw_name: str,
  callsign: str | None,
  network_name: str | None,
) -> tuple[str, list[str], bool]:
  """Return `(clean_name, aliases, is_hd)` from raw provider strings."""
  text = raw_name.strip()
  aliases: list[str] = []

  is_hd = bool(
    re.search(r"\b(?:HD|FHD|4K|UHD)\b", text, re.IGNORECASE)
    or (callsign and CALLSIGN_HD_SUFFIX_RE.search(callsign))
  )

  # Check local affiliate pattern: "CBFT Montreal, Quebec (Radio-Canada)"
  m_local = LOCAL_CALLSIGN_CITY_RE.match(text)
  if m_local:
    cs, city, _prov, net = m_local.groups()
    city_clean = city.strip()
    net_clean = (net or network_name or "").strip()
    if net_clean and net_clean.lower() not in COUNTRY_PARENS:
      display = f"{net_clean} ({city_clean})"
      aliases.extend(
        [
          f"{net_clean} {city_clean}",
          display,
          net_clean,
          f"{cs} {city_clean}",
          cs,
        ]
      )
      return display, dedupe_casefold(aliases), is_hd

  # Extract parenthetical hints; never promote geo/language descriptors alone
  parens = PAREN_CITY_RE.findall(text)
  stripped = PAREN_CITY_RE.sub("", text).strip()
  stripped = TRAILING_NOISE_RE.sub("", stripped).strip(" -–—/")
  stripped_no_hd = HD_SUFFIX_RE.sub("", stripped).strip(" -–—/")
  # Normalize mid-title HD markers ("Cartoon Network HD Canada" -> "Cartoon
  # Network Canada", "Super Écran HD2" -> "Super Écran 2")
  stripped_no_hd = re.sub(
    r"\bHD\s*([1-9])\b", r"\1", stripped_no_hd, flags=re.IGNORECASE
  )
  stripped_no_hd = re.sub(
    r"\s+\b(?:HD|FHD|4K|UHD)\b(?=\s)",
    "",
    stripped_no_hd,
    flags=re.IGNORECASE,
  ).strip(" -–—/")

  display = stripped_no_hd or stripped or text
  # Keep the primary channel title first in `aliases` for top specificity rank.
  aliases.append(display)
  if stripped and stripped != display:
    aliases.append(stripped)

  # Strip leading Gracenote provider prefix ("DIRECTV Lifetime" -> "Lifetime")
  m_dtv_prefix = re.match(r"^(?:DIRECTV|Direct\s+TV)\s+([A-Za-z].+)$", display)
  if m_dtv_prefix:
    unprefixed = m_dtv_prefix.group(1).strip()
    if (
      len(unprefixed) >= 4
      and not re.match(r"^(?:DT|DTV)\s*\d", unprefixed, re.I)
      and not unprefixed.lower().startswith(
        ("cinema", "news mix", "sports", "valu", "go4it", "getit")
      )
    ):
      aliases.append(unprefixed)
  m_digit_lead = re.match(r"^\d+([A-Z][a-z]+\s+.+)$", display)
  if m_digit_lead:
    aliases.append(m_digit_lead.group(1).strip())

  # Split hyphenated bilingual/subtitle titles ("Historia - Canal Histoire")
  if " - " in display:
    left_part, right_part = (p.strip() for p in display.split(" - ", 1))
    if (
      len(left_part) >= 2
      and left_part.lower() not in _GENERIC_SINGLE_BRAND_TOKENS
      and (
        len(right_part.split()) >= 2
        or right_part.lower()
        in {"canada", "usa", "us", "uk", "france", "hd", "sd"}
      )
    ):
      aliases.append(left_part)

  # Derive domestic un-suffixed brand from trailing country ("NBA TV Canada")
  for src_title in list(aliases):
    m_ctry = _COUNTRY_SUFFIX_RE.search(src_title)
    if m_ctry:
      ctry_stem = src_title[: m_ctry.start()].strip(" -–—/")
      stem_toks = re.findall(r"[a-z0-9]+", ctry_stem.lower())
      if len(stem_toks) >= 2 or (
        len(stem_toks) == 1
        and len(stem_toks[0]) >= 3
        and stem_toks[0] not in _GENERIC_SINGLE_BRAND_TOKENS
      ):
        aliases.append(ctry_stem)

  disp_folded_low = strip_accents(display).lower()
  if disp_folded_low in _BRAND_SYNONYMS:
    aliases.extend(_BRAND_SYNONYMS[disp_folded_low])
  if re.match(r"^reseau\s+des\s+sports\b", disp_folded_low):
    aliases.append(
      re.sub(r"^reseau\s+des\s+sports\b", "RDS", disp_folded_low).strip()
    )
  if callsign and callsign.strip().upper().startswith("SHO"):
    m_sho = re.match(r"^sho(?:\s*(\d+))?$", disp_folded_low)
    if m_sho:
      aliases.append(
        f"Showtime {m_sho.group(1)}" if m_sho.group(1) else "Showtime"
      )

  for raw_p in parens:
    p = raw_p.strip()
    if not p or p.lower() in COUNTRY_PARENS or p.lower() in display.lower():
      continue
    if _is_descriptor_paren(p):
      aliases.append(f"{display} {p}")
    else:
      aliases.append(p)
      aliases.append(f"{display} {p}")

  if network_name and network_name.strip():
    net_raw = network_name.strip()
    aliases.append(net_raw)
    net_short_map = {
      "national broadcasting company": "NBC",
      "american broadcasting company": "ABC",
      "cbs television network": "CBS",
      "fox entertainment": "FOX",
      "fox broadcasting company": "FOX",
      "public broadcasting service": "PBS",
      "the cw television network": "CW",
      "mynetworktv": "MyNet",
      "société radio-canada": "ICI Radio-Canada Télé",
      "societe radio-canada": "ICI Radio-Canada Télé",
    }
    short_net = net_short_map.get(net_raw.lower())
    is_src_radio = (
      "premiere" in disp_folded_low
      or "musique" in disp_folded_low
      or bool(callsign and callsign.strip().upper().endswith(("RAD", "FM")))
    )
    if short_net == "ICI Radio-Canada Télé" and is_src_radio:
      short_net = None
    if short_net:
      aliases.append(short_net)
      if callsign and callsign.strip():
        cs_stem_for_net = CALLSIGN_HD_SUFFIX_RE.sub("", callsign.strip()).strip(
          "-"
        )
        if compact_alnum(display) == compact_alnum(cs_stem_for_net):
          display = f"{short_net} ({cs_stem_for_net})"
          aliases.append(f"{short_net} {cs_stem_for_net}")
  aliases.extend(_extract_initialisms(display))
  if callsign and callsign.strip():
    cs_clean = callsign.strip()
    cs_base, cs_root, cs_dir_trimmed, _ = _extract_callsign_variants(
      cs_clean, display
    )
    disp_comp = compact_alnum(display)
    disp_words = re.findall(r"[a-z0-9]+", disp_folded_low)
    generic_cs_words = _GENERIC_SINGLE_BRAND_TOKENS | {
      "tele",
      "series",
      "serie",
      "faith",
      "mega",
      "megatv",
    }

    def _allow_callsign_alias(cs_var: str) -> bool:
      if len(cs_var) < 3:
        return False
      low_cs = cs_var.lower()
      cs_no_qual = re.sub(r"(?:fhd|uhd|hd|sd|4k|dt|tv)+$", "", low_cs)
      cs_probes = {low_cs} | ({cs_no_qual} if len(cs_no_qual) >= 3 else set())
      if (cs_probes & generic_cs_words) and compact_alnum(cs_var) != disp_comp:
        return False
      if (
        len(disp_words) >= 2
        and disp_words[0] in cs_probes
        and not (
          US_OTA_CALLSIGN_RE.match(low_cs)
          and len(disp_words) == 2
          and disp_words[1].isdigit()
        )
      ):
        return False
      return not (len(disp_words) >= 3 and bool(cs_probes & set(disp_words)))

    for cs_var in (cs_base, cs_root, cs_dir_trimmed, cs_clean):
      if _allow_callsign_alias(cs_var):
        aliases.append(cs_var)

  return display, dedupe_casefold(aliases), is_hd


def _extract_initialisms(title: str) -> list[str]:
  """Derive multi-word initialisms from non-acronym channel titles."""
  folded = strip_accents(title)
  words = [
    w
    for w in re.findall(r"[A-Za-z0-9]+", folded)
    if w.lower() not in INITIALISM_SKIP_WORDS
    and w.lower() not in {"east", "west", "pacific", "atlantic"}
  ]
  out: list[str] = []
  has_existing_acronym = (not folded.isupper()) and any(
    len(w) >= 2 and w.isupper() for w in words
  )
  last_two_low = [w.lower() for w in words[-2:]] if len(words) >= 2 else []
  if not has_existing_acronym:
    if (
      3 <= len(words) <= 6
      and all(w[0].isalpha() for w in words)
      and words[-1].lower() in INITIALISM_END_NOUNS
      and last_two_low != ["cable", "network"]
    ):
      acronym = "".join(w[0] for w in words).upper()
      if 3 <= len(acronym) <= 5:
        out.append(acronym)
      # If trailing word is "Television", also emit `<Stem>TV` (e.g.
      # "Home & Garden Television" -> "HGTV", "New Tang Dynasty" -> "NTDTV").
      if words[-1].lower() == "television" and 2 <= len(words) - 1 <= 4:
        stem_acr = "".join(w[0] for w in words[:-1]).upper()
        if len(stem_acr) >= 3:
          out.append(stem_acr)
        out.append(f"{stem_acr}TV")
    elif (
      len(words) == 2
      and all(w[0].isalpha() for w in words)
      and words[1].lower() == "television"
      and len(words[0]) >= 4
    ):
      out.append(f"{words[0][0].upper()}TV")

    if len(words) >= 4 and words[-1].lower() in {
      "info",
      "plus",
      "extra",
      "xtra",
      "1",
      "2",
      "3",
      "4",
      "network",
    }:
      head = words[:-1]
      if 3 <= len(head) <= 5 and all(w[0].isalpha() for w in head):
        head_acr = "".join(w[0] for w in head).upper()
        out.append(f"{head_acr} {words[-1]}")

  return out


_PRESERVED_ISO_LANGS = frozenset(
  {
    "fr",
    "es",
    "it",
    "pt",
    "ar",
    "zh",
    "hi",
    "pa",
    "ur",
    "tl",
    "el",
    "ru",
    "uk",
    "ko",
    "vi",
    "ja",
    "de",
    "pl",
    "ro",
    "tr",
  }
)


def _infer_language(
  display_name: str, callsign: str | None, explicit_lang: str | None
) -> str:
  hay = strip_accents(f"{display_name} {callsign or ''}").lower()
  if explicit_lang:
    low = explicit_lang.strip().lower()
    if low.startswith("fr"):
      return "fr"
    iso2 = low[:2]
    if iso2 in _PRESERVED_ISO_LANGS:
      return iso2
  # Detect unambiguous French/Spanish station markers even on "en" defaults.
  if _SPANISH_KEYWORD_RE.search(hay):
    return "es"
  if _FRENCH_KEYWORD_RE.search(hay):
    return "fr"
  return "en"


_EXPLICIT_NAME_METROS: tuple[tuple[str, tuple[str, ...]], ...] = (
  ("montreal", ("montreal", "qc")),
  ("quebec city", ("qc",)),
  ("toronto", ("toronto", "on")),
  ("ottawa", ("ottawa", "on")),
  ("vancouver", ("vancouver", "bc", "west")),
  ("calgary", ("calgary", "ab", "west")),
  ("edmonton", ("edmonton", "ab", "west")),
  ("winnipeg", ("winnipeg", "mb")),
  ("halifax", ("halifax", "atlantic")),
  ("moncton", ("moncton", "atlantic")),
  ("new york", ("newyork", "ny")),
  ("los angeles", ("losangeles", "us_ca", "west")),
  ("chicago", ("chicago", "il")),
)

_CA_FSA_REGION_MAP: dict[str, tuple[str, ...]] = {
  "A": ("atlantic",),
  "B": ("halifax", "atlantic"),
  "C": ("atlantic",),
  "E": ("atlantic",),
  "G": ("qc",),
  "H": ("montreal", "qc"),
  "J": ("qc",),
  "K": ("on",),
  "L": ("on",),
  "M": ("toronto", "on"),
  "N": ("on",),
  "P": ("on",),
  "R": ("winnipeg", "mb"),
  "S": ("sk",),
  "T": ("ab", "west"),
  "V": ("vancouver", "bc", "west"),
  "X": ("west",),
  "Y": ("west",),
}

_US_WEST_STATE_CODES = frozenset(
  {
    "AK",
    "AZ",
    "CA",
    "CO",
    "HI",
    "ID",
    "MT",
    "NM",
    "NV",
    "OR",
    "UT",
    "WA",
    "WY",
  }
)


def _append_unique(items: list[str], *values: str) -> None:
  for val in values:
    if val and val not in items:
      items.append(val)


def _build_callsign_metro_map() -> dict[str, tuple[str, ...]]:
  out: dict[str, tuple[str, ...]] = {}
  ca_sub: dict[str, tuple[str, ...]] = {
    "montreal": ("montreal", "qc"),
    "quebeccity": ("quebeccity", "qc"),
    "toronto": ("toronto", "on"),
    "ottawa": ("ottawa", "on"),
    "peterborough": ("peterborough", "on"),
    "durham": ("durham", "on"),
    "vancouver": ("vancouver", "bc", "west"),
    "calgary": ("calgary", "ab", "west"),
    "edmonton": ("edmonton", "ab", "west"),
    "winnipeg": ("winnipeg", "mb"),
    "halifax": ("halifax", "atlantic"),
  }
  us_sub: dict[str, tuple[str, ...]] = {
    "burlington": ("burlington", "vt"),
    "newyork": ("newyork", "ny"),
    "losangeles": ("losangeles", "us_ca", "west"),
    "chicago": ("chicago", "il"),
    "seattle": ("seattle", "west"),
  }
  for metro, markers in CA_METRO_MARKERS.items():
    for tok in markers:
      if OTA_CALLSIGN_RE.match(tok) or tok == "chex2":
        out[tok] = ca_sub.get(metro, (metro,))
  for metro, markers in US_METRO_MARKERS.items():
    for tok in markers:
      if OTA_CALLSIGN_RE.match(tok):
        out[tok] = us_sub.get(metro, (metro,))
  # Regional/non-standard callsigns outside CA_METRO_MARKERS & US_METRO_MARKERS
  out.update(
    {
      "chlt": ("qc",),
      "cfks": ("qc",),
      "cjpm": ("qc",),
      "cktv": ("qc",),
      "cfrs": ("qc",),
      "chot": ("qc",),
      "chem": ("qc",),
      "cfkm": ("qc",),
      "cfvs": ("qc",),
      "cimt": ("qc",),
      "cfem": ("qc",),
      "ciiiot": ("ottawa", "on"),
      "civi": ("vancouver", "bc", "west"),
      "ckck": ("sk",),
      "wsbk": (),
    }
  )
  return out


_CALLSIGN_METRO_REGIONS = _build_callsign_metro_map()


def _infer_regions(
  display_name: str,
  country: str,
  postal_code: str,
  language: str,
  market: str = "",
  *,
  callsign: str | None = None,
  raw_name: str = "",
) -> list[str]:
  regions: list[str] = []
  hay = strip_accents(f"{display_name} {raw_name}").lower()
  market_norm = strip_accents(market).lower()
  postal_clean = re.sub(r"\s+", "", postal_code.strip().upper())
  country_up = country.strip().upper()
  is_canada = country_up in {"CAN", "CA"}
  is_usa = country_up in {"USA", "US"}

  # 1. Explicit metro/timezone qualifiers in channel display name or callsign
  explicit_metro = False
  for needle, implied in _EXPLICIT_NAME_METROS:
    if needle in hay:
      explicit_metro = True
      _append_unique(regions, *implied)
  if re.search(r"\b(?:west|pacific)\b", hay):
    explicit_metro = True
    _append_unique(regions, "west")
  elif re.search(r"\b(?:east|eastern)\b", hay):
    explicit_metro = True

  if callsign and callsign.strip():
    cs_base, cs_root, _cs_dir, is_pac = _extract_callsign_variants(
      callsign, display_name
    )
    if is_pac:
      explicit_metro = True
      _append_unique(regions, "west")
    cs_root_low = cs_root.lower()
    cs_probes = (
      cs_root_low,
      cs_root_low[:4] if US_OTA_VIRTUAL_DIGIT_RE.match(cs_root_low) else "",
      cs_base.lower(),
    )
    for cs_probe in cs_probes:
      if cs_probe and cs_probe in _CALLSIGN_METRO_REGIONS:
        explicit_metro = True
        _append_unique(regions, *_CALLSIGN_METRO_REGIONS[cs_probe])
        break
    else:
      # Any non-local Western US `Kxxx` broadcast affiliate avoids headend bias
      if is_usa and re.match(r"^K[A-Z]{3}\d*$", cs_root.upper()):
        explicit_metro = True

  # 2. Headend postal-code & market inference (when channel isn't an
  #    out-of-market feed)
  if not explicit_metro:
    if is_canada:
      fsa_first = (
        postal_clean[:1] if postal_clean and postal_clean[0].isalpha() else ""
      )
      if fsa_first in _CA_FSA_REGION_MAP:
        _append_unique(regions, *_CA_FSA_REGION_MAP[fsa_first])
      if postal_clean[:2] in {"K1", "K2"} or "ottawa" in market_norm:
        _append_unique(regions, "ottawa", "on")
      if "montreal" in market_norm:
        _append_unique(regions, "montreal", "qc")
      elif "toronto" in market_norm:
        _append_unique(regions, "toronto", "on")
      elif "vancouver" in market_norm:
        _append_unique(regions, "vancouver", "bc", "west")
      elif "calgary" in market_norm:
        _append_unique(regions, "calgary", "ab", "west")
      elif "edmonton" in market_norm:
        _append_unique(regions, "edmonton", "ab", "west")
      elif "winnipeg" in market_norm:
        _append_unique(regions, "winnipeg", "mb")
      elif "halifax" in market_norm:
        _append_unique(regions, "halifax", "atlantic")

      state_token = (
        market_norm.rsplit(",", 1)[-1].strip().upper()
        if "," in market_norm
        else ""
      )
      if state_token == "QC":
        _append_unique(regions, "qc")
      elif state_token == "ON":
        _append_unique(regions, "on")
      elif state_token == "BC":
        _append_unique(regions, "bc", "west")
      elif state_token == "AB":
        _append_unique(regions, "ab", "west")
    elif is_usa:
      zip3 = (
        postal_clean[:3]
        if len(postal_clean) >= 5 and postal_clean[:5].isdigit()
        else ""
      )
      state_token = (
        market_norm.rsplit(",", 1)[-1].strip().upper()
        if "," in market_norm
        else ""
      )
      if (
        "burlington" in market_norm
        or "plattsburgh" in market_norm
        or "vermont" in market_norm
        or state_token == "VT"
        or zip3
        in {
          "050",
          "051",
          "052",
          "053",
          "054",
          "056",
          "057",
          "058",
          "059",
          "129",
        }
      ):
        _append_unique(regions, "burlington", "vt")
      elif (
        "new york" in market_norm
        or "manhattan" in market_norm
        or zip3 in {"100", "101", "102", "103", "104", "110", "111", "112"}
      ):
        _append_unique(regions, "newyork", "ny")
      elif "los angeles" in market_norm or (
        zip3.isdigit() and 900 <= int(zip3) <= 918
      ):
        _append_unique(regions, "losangeles", "us_ca", "west")
      elif "chicago" in market_norm or zip3 in {"606", "607", "608"}:
        _append_unique(regions, "chicago", "il")

      if state_token == "NY":
        _append_unique(regions, "ny")
      elif state_token == "VT":
        _append_unique(regions, "vt")
      elif state_token == "CA":
        _append_unique(regions, "us_ca", "west")
      elif state_token == "IL":
        _append_unique(regions, "il")

      if state_token in _US_WEST_STATE_CODES or (
        zip3.isdigit() and int(zip3) >= 800
      ):
        _append_unique(regions, "west")

  # French-Canadian networks carry Quebec affinity even when market metadata is
  # minimal
  if is_canada and (language == "fr" or "quebec" in hay):
    _append_unique(regions, "qc")

  if is_canada:
    _append_unique(regions, "ca", "us")
  elif is_usa:
    _append_unique(regions, "us")
  else:
    _append_unique(regions, country.lower()[:2])
  return regions


def normalize_provider_slots(
  raw_slots: list[RawProviderSlot],
  *,
  postal_code: str = "",
  market: str = "",
  provider_name: str = "",
  lineup_id: str = "",
  excluded_channels: set[int] | None = None,
  pair_sd_hd: bool = True,
  iptv_org_index: IptvOrgIndex | None = None,
) -> list[LineupChannel]:
  """Convert raw provider slots into paired `LineupChannel` objects."""
  excluded = excluded_channels or set()
  official_logos_by_chno = (
    _load_official_logo_index()
    if is_bell_fibe_lineup(lineup_id=lineup_id, provider=provider_name)
    else {}
  )

  parsed_list: list[_ParsedSlot] = []
  for rs in raw_slots:
    if rs.chno <= 0:
      continue
    display, aliases, detected_hd = _clean_station_title(
      rs.raw_name,
      rs.callsign,
      rs.network_name,
    )
    is_hd = (
      rs.is_hd_hint
      if rs.is_hd_hint is not None
      else (detected_hd or (1000 <= rs.chno < 2000))
    )
    cs_base = (
      CALLSIGN_HD_SUFFIX_RE.sub("", (rs.callsign or "").strip())
      .strip("-")
      .upper()
    )
    base_id = (
      compact_alnum(cs_base) if len(cs_base) >= 3 else compact_alnum(display)
    )
    lang = _infer_language(display, rs.callsign, rs.language)
    regs = _infer_regions(
      display,
      rs.country,
      postal_code,
      lang,
      market=market,
      callsign=rs.callsign,
      raw_name=rs.raw_name,
    )

    parsed_list.append(
      _ParsedSlot(
        slot=rs,
        clean_name=display,
        base_identity_key=base_id,
        base_callsign=cs_base,
        is_hd=is_hd,
        language=lang,
        regions=regs,
        aliases=aliases,
      )
    )

  parsed_list.sort(
    key=lambda p: dial_sort_key(p.slot.chno, p.slot.channel_number)
  )

  # Pair SD and HD whole-channel slots representing the same station
  by_chno: dict[int, _ParsedSlot] = {p.slot.chno: p for p in parsed_list}
  consumed_sd_chnos: set[int] = set()
  sd_for_hd: dict[int, int] = {}

  def _dial_pair_key(title: str) -> str:
    cleaned = re.sub(
      r"\b(?:the|canada|canadian|television|tv|network|channel)\b",
      "",
      strip_accents(title).lower(),
    )
    return compact_alnum(cleaned)

  def _slots_match_sd_hd(sd_slot: _ParsedSlot, hd_slot: _ParsedSlot) -> bool:
    sd_name_key = compact_alnum(sd_slot.clean_name)
    hd_name_key = compact_alnum(hd_slot.clean_name)
    sd_pair_key = _dial_pair_key(sd_slot.clean_name)
    hd_pair_key = _dial_pair_key(hd_slot.clean_name)
    return bool(
      sd_slot.base_identity_key == hd_slot.base_identity_key
      or (sd_name_key and sd_name_key == hd_name_key)
      or (len(sd_pair_key) >= 3 and sd_pair_key == hd_pair_key)
      or (
        len(hd_slot.base_callsign) >= 3
        and sd_slot.base_callsign == f"{hd_slot.base_callsign}1"
      )
      or (
        sd_slot.slot.logo_url and sd_slot.slot.logo_url == hd_slot.slot.logo_url
      )
      or (
        sd_slot.slot.station_id
        and sd_slot.slot.station_id == hd_slot.slot.station_id
      )
    )

  whole_parsed = [p for p in parsed_list if p.slot.chno < SUBCHANNEL_CHNO_BASE]
  if pair_sd_hd:
    # Pass 1: Classic +1000 (Bell/Telus) and +600 (Vidéotron) offset pairing
    for p in whole_parsed:
      cand_sd: int | None = None
      if p.slot.chno >= 1000:
        cand_sd = p.slot.chno - 1000
      elif p.slot.chno >= 600:
        cand_sd = p.slot.chno - 600
      if cand_sd is None or cand_sd <= 0 or cand_sd in consumed_sd_chnos:
        continue
      sd_slot = by_chno.get(cand_sd)
      if sd_slot is not None and _slots_match_sd_hd(sd_slot, p):
        consumed_sd_chnos.add(cand_sd)
        sd_for_hd[p.slot.chno] = cand_sd

    # Pass 2: Same base_identity_key pairing within cable dial tier (< 2000)
    # so satellite mirrors (4000s/9000s) do not swallow `< 1000` dials.
    unpaired_sd_by_key: dict[str, _ParsedSlot] = {}
    for p in whole_parsed:
      if (
        p.slot.chno < 2000
        and p.slot.chno not in consumed_sd_chnos
        and not p.is_hd
        and p.base_identity_key
      ):
        unpaired_sd_by_key.setdefault(p.base_identity_key, p)

    for p in whole_parsed:
      if (
        p.slot.chno >= 2000
        or p.slot.chno in sd_for_hd
        or p.slot.chno in consumed_sd_chnos
      ):
        continue
      if p.is_hd and p.base_identity_key in unpaired_sd_by_key:
        sd_match = unpaired_sd_by_key.pop(p.base_identity_key)
        if sd_match.slot.chno != p.slot.chno:
          consumed_sd_chnos.add(sd_match.slot.chno)
          sd_for_hd[p.slot.chno] = sd_match.slot.chno

  channels: list[LineupChannel] = []
  for p in parsed_list:
    chno = p.slot.chno
    if chno in consumed_sd_chnos:
      continue

    sd_no = sd_for_hd.get(chno)
    if chno in excluded or (sd_no is not None and sd_no in excluded):
      continue
    merged_aliases = list(p.aliases)
    if sd_no is not None and sd_no in by_chno:
      merged_aliases = dedupe_casefold(merged_aliases + by_chno[sd_no].aliases)

    cs = p.base_callsign or (
      p.slot.callsign.strip() if p.slot.callsign else None
    )
    country_tld = "ca" if p.slot.country.upper() in {"CAN", "CA"} else "us"
    tvg_id = f"{cs}.{country_tld}" if cs else None
    logo = official_logos_by_chno.get(chno) or p.slot.logo_url or None
    ch_label = default_channel_number(chno, p.slot.channel_number)

    channels.append(
      LineupChannel(
        chno=chno,
        channel_number=ch_label,
        sd_chno=sd_no,
        name=p.clean_name,
        group="General",
        language=p.language,
        callsign=cs,
        tvg_id=tvg_id,
        logo=logo,
        gracenote_station_id=p.slot.station_id,
        regions=p.regions,
        aliases=merged_aliases,
        exclude=[],
      )
    )

  primary_country = parsed_list[0].slot.country if parsed_list else "CAN"
  assign_dial_contiguous_groups(
    channels,
    iptv_org_index=iptv_org_index,
    market=market,
    country=primary_country,
  )

  # Infer automatic sibling exclusions (e.g., "RDS" excludes "2" and "info" if
  # "RDS2" / "RDS Info" exist)
  populate_sibling_exclusions(channels)
  channels.sort(key=lambda c: dial_sort_key(c.chno, c.channel_number))
  return channels


def _split_alnum_tokens(text: str) -> tuple[str, ...]:
  raw_toks = re.findall(r"[a-z0-9]+", strip_accents(text).lower())
  out: list[str] = []
  for tok in raw_toks:
    m = LETTER_DIGIT_RE.match(tok)
    if m:
      out.append(m.group(1))
      out.append(m.group(2))
    else:
      out.append(tok)
  return tuple(
    t for t in out if t not in {"hd", "fhd", "sd", "4k", "uhd", "dt"}
  )


def populate_sibling_exclusions(channels: list[LineupChannel]) -> None:
  """Populate sibling exclusion phrases (`RDS` vs `RDS 2`) across `channels`."""
  per_channel_phrases: list[tuple[LineupChannel, set[tuple[str, ...]]]] = []
  for ch in channels:
    phrases: set[tuple[str, ...]] = set()
    for candidate_str in [ch.name, ch.callsign or "", *ch.aliases]:
      toks = _split_alnum_tokens(candidate_str)
      if toks:
        phrases.add(toks)
    per_channel_phrases.append((ch, phrases))

  ignorable_suffix_starts = {
    "ca",
    "us",
    "east",
    "west",
    "pacific",
    "montreal",
    "quebec",
    "toronto",
    "ontario",
    "ottawa",
    "vancouver",
    "bc",
    "calgary",
    "edmonton",
    "alberta",
    "winnipeg",
    "halifax",
    "atlantic",
    "canada",
    "tv",
    "channel",
  }

  by_prefix: dict[
    tuple[str, ...], list[tuple[LineupChannel, tuple[str, ...]]]
  ] = {}
  for other_ch, other_phrases in per_channel_phrases:
    for other_toks in other_phrases:
      for k in range(1, len(other_toks)):
        if other_toks[k] not in ignorable_suffix_starts:
          by_prefix.setdefault(other_toks[:k], []).append(
            (other_ch, other_toks)
          )

  for ch, my_phrases in per_channel_phrases:
    exclusions: set[str] = set()
    for my_toks in my_phrases:
      for other_ch, other_toks in by_prefix.get(my_toks, ()):
        if (
          other_ch.chno == ch.chno
          or other_ch.channel_id == ch.channel_id
          or other_toks in my_phrases
        ):
          continue
        exclusions.add(" ".join(other_toks))
    if exclusions:
      ch.exclude = sorted(exclusions)

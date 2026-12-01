"""Regional, broadcast, quality, and regex vocabularies for `ChannelMatcher`."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence

from bellhop.common.text_utils import strip_accents

# Dummy separator rows common in Xtream catalogs (e.g. "##### CANADA #####")
SEPARATOR_RE = re.compile(r"^[\s#=*_~<>|-]{3,}.*[\s#=*_~<>|-]{3,}$")

# Explicit prefix blocks at the beginning of stream names:
# e.g. "[CA-FR] ", "(QC) ", "VIP | CA | ", "CA: ", "QC - "
LEADING_BRACKET_RE = re.compile(r"^\s*(?:[\[\(]([^\]\)]{1,20})[\]\)]\s*)+")
DELIMITER_SPLIT_RE = re.compile(r"\s*(?:\||¦|::|—|–|\s-\s|:)\s*")

# Codec / framerate / resolution tokens stripped before channel comparison.
QUALITY_AND_TECH_TOKENS = frozenset(
  [
    "4k",
    "8k",
    "uhd",
    "fhd",
    "hd",
    "sd",
    "raw",
    "lq",
    "hq",
    "2160p",
    "1080p",
    "1080i",
    "720p",
    "576p",
    "540p",
    "480p",
    "480i",
    "hevc",
    "h265",
    "x265",
    "h264",
    "x264",
    "avc",
    "mpeg2",
    "mpeg4",
    "60fps",
    "59fps",
    "50fps",
    "30fps",
    "fps",
    "aac",
    "ac3",
    "eac3",
    "dolby",
    "stereo",
    "vip",
    "backup",
    "bkp",
    "bk",
    "alt",
    "feed",
  ]
)

# Leading country/market tokens stripped safely before channel core matching.
COUNTRY_PREFIX_CODES = frozenset(
  [
    "ca",
    "can",
    "qc",
    "frca",
    "cafr",
    "enca",
    "caen",
    "us",
    "usa",
    "uk",
    "gb",
    "fr",
  ]
)

# Benign tokens inside a stream name that do NOT change channel identity.
BENIGN_QUALIFIER_TOKENS = frozenset(
  [
    "ca",
    "can",
    "canada",
    "canadian",
    "qc",
    "quebec",
    "montreal",
    "mtl",
    "burlington",
    "plattsburgh",
    "vermont",
    "vt",
    "ny",
    "us",
    "usa",
    "america",
    "american",
    "east",
    "est",
    "eastern",
    "fr",
    "francais",
    "french",
    "en",
    "english",
    "the",
    "le",
    "la",
    "les",
    "l",
    "channel",
    "network",
    "tv",
    "tele",
    "television",
    "canal",
    "chaine",
    "live",
    "local",
    "national",
    "main",
    "primary",
    "cable",
    "inc",
    "corp",
    "r",
    "&",
  ]
)

FAST_PLATFORM_TOKENS = frozenset(
  ["rk", "roku", "pluto", "tubi", "xumo", "plex", "freevee"]
)
BOUQUET_PREFIX_TOKENS = FAST_PLATFORM_TOKENS | frozenset(
  ["vip", "prime", "tv", "att"]
)

CONGLOMERATE_PREFIX_RULES: tuple[
  tuple[tuple[str, ...], frozenset[str]], ...
] = (
  (
    ("nbc",),
    frozenset(
      [
        "usa",
        "cnbc",
        "bravo",
        "syfy",
        "eexclamation",
        "oxygen",
        "telemundo",
        "universo",
      ]
    ),
  ),
  (("fox", "sports"), frozenset({"yes"})),
)

BROADCAST_WRAPPER_TOKENS = frozenset(
  [
    "canal",
    "chaine",
    "tele",
    "television",
    "tv",
    "channel",
    "network",
    "fr",
    "francais",
    "french",
    "qc",
    "quebec",
    "ca",
    "canada",
    "en",
    "english",
  ]
)

# Tokens indicating a distinct spin-off channel if not present in the alias.
SPINOFF_MODIFIER_TOKENS = frozenset(
  [
    "1",
    "2",
    "3",
    "4",
    "5",
    "6",
    "+",
    "plus",
    "info",
    "news",
    "nouvelles",
    "sports",
    "sport",
    "kids",
    "jr",
    "junior",
    "xd",
    "family",
    "wild",
    "life",
    "drama",
    "comedy",
    "scifi",
    "speed",
    "movies",
    "movie",
    "cinema",
    "action",
    "world",
    "international",
    "languages",
    "archives",
    "now",
    "extra",
    "xtra",
    "hits",
    "premiere",
    "proud",
    "zona",
    "redzone",
    "golazo",
    "spanish",
    "espanol",
    "latino",
    "arabic",
    "west",
    "pacific",
    "ontario",
    "alberta",
    "atlantic",
    "bc",
    "vancouver",
    "toronto",
    "calgary",
    "edmonton",
    "winnipeg",
    "ottawa",
    "halifax",
    "moncton",
    "acadie",
    "saguenay",
    "mauricie",
    "estrie",
    "gatineau",
    "manitoba",
    "saskatchewan",
    "yukon",
    "quebeccity",
    "sherbrooke",
  ]
)

# Umbrella networks whose "<Brand> News/International" spinoffs never collapse.
MAJOR_SPINOFF_UMBRELLA_BRANDS = frozenset(
  [
    "abc",
    "nbc",
    "cbs",
    "fox",
    "pbs",
    "cw",
    "cbc",
    "ctv",
    "global",
    "tva",
    "bbc",
    "sky",
    "cnn",
    "cnbc",
    "msnbc",
    "tsn",
    "rds",
  ]
)

MONTREAL_MARKERS = frozenset(
  [
    "montreal",
    "mtl",
    "cbft",
    "cfjp",
    "cftm",
    "civm",
    "cftu",
    "cfcf",
    "ckmi",
    "cjnt",
    "cbmt",
    "habs",
    "canadiens",
  ]
)

QUEBEC_MARKERS = frozenset(
  ["qc", "quebec", "franco", "francophone", "cafr", "frca"]
)

CA_METRO_MARKERS: dict[str, frozenset[str]] = {
  "montreal": MONTREAL_MARKERS,
  "quebeccity": frozenset(["quebeccity", "cfcm", "cbvt", "cfap"]),
  "toronto": frozenset(["toronto", "gta", "cfto", "cblt", "ciii", "cp24"]),
  "ottawa": frozenset(["ottawa", "cjoh", "cbco", "cbot", "chot"]),
  "vancouver": frozenset(["vancouver", "cbut", "chan", "civt"]),
  "calgary": frozenset(["calgary", "cfcn", "cbrt", "cict"]),
  "edmonton": frozenset(["edmonton", "cfrn", "cbxt", "citv"]),
  "winnipeg": frozenset(["winnipeg", "cbwt", "cknd", "cjay"]),
  "halifax": frozenset(["halifax", "cjch", "cbht"]),
  "london": frozenset(["london", "cfpl"]),
  "barrie": frozenset(["barrie", "ckvr"]),
  "windsor": frozenset(["windsor", "cbew", "chwi"]),
  "kitchener": frozenset(["kitchener", "ckco"]),
  "kingston": frozenset(["kingston", "ckws"]),
  "peterborough": frozenset(["peterborough", "chex"]),
  "durham": frozenset(["durham", "chex2"]),
}

US_METRO_MARKERS: dict[str, frozenset[str]] = {
  "burlington": frozenset(
    [
      "burlington",
      "plattsburgh",
      "vermont",
      "vt",
      "wvny",
      "wcax",
      "wptz",
      "wfff",
      "wetk",
      "wyci",
      "wcfe",
    ]
  ),
  "newyork": frozenset(
    ["newyork", "nyc", "manhattan", "wnbc", "wcbs", "wabc", "wnyw", "wpix"]
  ),
  "losangeles": frozenset(
    ["losangeles", "knbc", "kcbs", "kabc", "kttv", "ktla"]
  ),
  "chicago": frozenset(["chicago", "wmaq", "wbbm", "wls", "wgn", "wfld"]),
  "seattle": frozenset(["seattle", "komo", "king", "kiro", "kcts", "kcpq"]),
  "detroit": frozenset(["detroit", "wdiv", "wjbk", "wwj"]),
}

CA_PROVINCE_MARKERS: dict[str, frozenset[str]] = {
  "qc": QUEBEC_MARKERS,
  "on": frozenset({"ontario"}),
  "bc": frozenset(["bc", "britishcolumbia"]),
  "ab": frozenset({"alberta"}),
  "mb": frozenset({"manitoba"}),
  "sk": frozenset({"saskatchewan"}),
  "atlantic": frozenset(["atlantic", "maritimes", "novascotia"]),
}

US_STATE_MARKERS: dict[str, frozenset[str]] = {
  "vt": frozenset(["vt", "vermont", "burlington", "plattsburgh"]),
  "ny": frozenset(["ny", "newyork"]),
  "us_ca": frozenset(["california", "socal", "norcal"]),
  "il": frozenset({"illinois"}),
}

KNOWN_LOCAL_REGION_KEYS: frozenset[str] = (
  frozenset(CA_METRO_MARKERS)
  | frozenset(US_METRO_MARKERS)
  | frozenset(CA_PROVINCE_MARKERS)
  | frozenset(US_STATE_MARKERS)
  | frozenset({"west", "moncton"})
)

# Non-self extra qualifier tokens allowed for a target region key.
TARGET_REGION_QUALIFIER_TOKENS: dict[str, frozenset[str]] = {
  "burlington": frozenset(["plattsburgh", "vermont", "vt"]),
  "vt": frozenset(["vermont", "burlington", "plattsburgh"]),
  "montreal": frozenset({"mtl"}),
  "quebeccity": frozenset({"quebec"}),
  "qc": frozenset({"quebec"}),
  "toronto": frozenset(["gta", "ontario", "on"]),
  "on": frozenset({"ontario"}),
  "vancouver": frozenset(["bc", "west", "pacific"]),
  "bc": frozenset(["west", "pacific"]),
  "calgary": frozenset(["alberta", "ab", "west"]),
  "edmonton": frozenset(["alberta", "ab", "west"]),
  "ab": frozenset(["alberta", "west"]),
  "winnipeg": frozenset(["manitoba", "mb"]),
  "mb": frozenset(["manitoba", "winnipeg"]),
  "halifax": frozenset({"atlantic"}),
  "moncton": frozenset(["acadie", "atlantic"]),
  "atlantic": frozenset(["moncton", "acadie"]),
  "newyork": frozenset(["new", "york", "nyc", "ny"]),
  "ny": frozenset(["new", "york"]),
  "losangeles": frozenset(["los", "angeles", "la", "west", "pacific"]),
  "us_ca": frozenset(["california", "west", "pacific"]),
  "chicago": frozenset(["il", "illinois", "central"]),
  "il": frozenset(["illinois", "chicago"]),
  "seattle": frozenset(["west", "pacific"]),
  "west": frozenset({"pacific"}),
}

CANADA_PRIMARY_REGIONS = (
  frozenset(CA_METRO_MARKERS) | frozenset(CA_PROVINCE_MARKERS) | {"ca"}
)
US_PRIMARY_REGIONS = (
  frozenset(US_METRO_MARKERS) | frozenset(US_STATE_MARKERS) | {"us"}
)

CANADA_MARKERS = frozenset(["ca", "can", "canada", "canadian"])
US_MARKERS = frozenset(
  [
    "us",
    "usa",
    "burlington",
    "plattsburgh",
    "vermont",
    "wvny",
    "wcax",
    "wptz",
    "wfff",
    "wetk",
  ]
)
UK_MARKERS = frozenset(["uk", "gb", "british"])
FOREIGN_PREFIX_MARKERS = frozenset(
  [
    "au",
    "aus",
    "australia",
    "nz",
    "in",
    "ind",
    "india",
    "za",
    "sa",
    "ie",
    "irl",
    "de",
    "ger",
    "es",
    "esp",
    "it",
    "ita",
    "pt",
    "por",
    "br",
    "bra",
    "mx",
    "mex",
    "ar",
    "arg",
    "tr",
    "turk",
    "arab",
    "arabic",
    "af",
    "africa",
    "nl",
    "pl",
    "ro",
    "gr",
  ]
)

NON_LINEAR_RE = re.compile(
  r"(?:\b(?:24/7|24x7|24-7|ppv|vod|catchup|xxx|adult(?!\s*swim)|audio\s+only)\b|(?<!\w)18\+(?!\w))",
  re.IGNORECASE,
)
TIMESHIFT_RE = re.compile(r"(?:^|\s)\+[123](?:\s|$|\])")
LETTER_DIGIT_RE = re.compile(r"^([a-z]{2,})(\d+)$")
GLUED_HD_SUFFIX_RE = re.compile(r"^([a-z]{4,})(fhd|uhd|hd)$")
DECADE_OR_NUM_RE = re.compile(r"^\d+s?$")
OTA_CALLSIGN_RE = re.compile(r"^(?:[cwk][a-z]{3}|[wk][a-z]{2})$")
US_OTA_CALLSIGN_RE = re.compile(r"^[wk][a-z]{3}$")
US_OTA_VIRTUAL_DIGIT_RE = re.compile(r"^[kw][a-z]{3}\d{1,2}$", re.IGNORECASE)

INITIALISM_SKIP_WORDS = frozenset(
  ["the", "of", "de", "du", "des", "la", "le", "les", "l", "d", "and", "et"]
)
PRIMARY_OTA_BRAND_TOKENS = frozenset(
  [
    "abc",
    "cbs",
    "nbc",
    "fox",
    "pbs",
    "cw",
    "mynet",
    "cbc",
    "ctv",
    "global",
    "citytv",
    "tva",
    "noovo",
    "ici",
    "radio",
    "tele",
    "omni",
    "independent",
    "yestv",
  ]
)
METRO_CITY_TOKENS = (
  frozenset(CA_METRO_MARKERS)
  | frozenset(US_METRO_MARKERS)
  | frozenset(
    [
      "mtl",
      "quebec",
      "moncton",
      "plattsburgh",
      "nyc",
      "manhattan",
      "regina",
      "sherbrooke",
      "saguenay",
      "gatineau",
    ]
  )
)

PAREN_CITY_RE = re.compile(r"\(([^()]+)\)")
CALLSIGN_ROOT_RE = re.compile(r"-(?:e|w|c|f|p|tv|dt|hd)$", re.IGNORECASE)
E_EXCLAMATION_RE = re.compile(r"(?<![a-z0-9])e!(?![a-z0-9])", re.IGNORECASE)
INFIX_PLUS_RE = re.compile(r"(?<=[a-z0-9])\s+\+\s+(?=[a-z0-9])", re.IGNORECASE)
CARDINAL_WORD_MAP: dict[str, str] = {
  "one": "1",
  "two": "2",
  "three": "3",
  "four": "4",
  "five": "5",
}
CARDINAL_AFTER_BRAND_RE = re.compile(
  r"(?<=[a-z0-9])\s+\b(one|two|three|four|five)\b",
  re.IGNORECASE,
)
CODEC_CLEAN_RE = re.compile(
  r"\b(?:h\.?26[45]|x26[45]|hevc|mpeg-?[24]|1080[pi]|720p|2160p|540p|480[pi]|[356]0\s*fps|5\.1)\b",
  re.IGNORECASE,
)

INITIALISM_END_NOUNS = frozenset(
  [
    "network",
    "television",
    "channel",
    "broadcasting",
    "legislature",
    "parliament",
    "corporation",
    "entertainment",
    "movies",
  ]
)
_INITIALISM_HEAD_SUFFIX_WORDS = frozenset(
  ["+", "info", "plus", "extra", "xtra", "1", "2", "3", "4", "network"]
)
_INITIALISM_STRIP_TAIL_WORDS = frozenset(
  ["channel", "network", "television", "tv", "canada", "usa"]
)
_ATT_RE = re.compile(r"\bat&t\b", re.IGNORECASE)
_PLUS_NOT_TIMESHIFT_RE = re.compile(r"\+(?![123]\b)")
_AND_WORD_RE = re.compile(r"\band\b")
_PLUS_WORD_RE = re.compile(r"\bplus\b")
_YEAR_2000S_RE = re.compile(r"\b2000s\b")
_DECADE_19XX_RE = re.compile(r"\b19([6789]0s)\b")
_RAW_TOKEN_RE = re.compile(r"[a-z0-9]+|[+&]")
_XTRA_WORD_RE = re.compile(r"\bxtra\b")
_INTERNACIONAL_WORD_RE = re.compile(r"\binternacional\b")
_SCIFI_RE = re.compile(r"\bsci[\s-]+fi\b")


def normalize_channel_symbols(text: str) -> str:
  """Fold accents and normalize symbols/numerals for channel comparison."""
  s = strip_accents(text)
  s = _ATT_RE.sub("att", s)
  s = E_EXCLAMATION_RE.sub(" eexclamation ", s)
  # Spaced infix " + " acts as conjunction "&" ("Crime + Investigation").
  s = INFIX_PLUS_RE.sub(" & ", s)
  # Attached/trailing "+" stays "+" unless it is a timeshift like +1 / +2.
  s = _PLUS_NOT_TIMESHIFT_RE.sub(" + ", s)
  s = s.replace("&", " & ").lower()
  s = _SCIFI_RE.sub("scifi", s)
  s = _AND_WORD_RE.sub("&", s)
  s = _PLUS_WORD_RE.sub("+", s)
  s = _XTRA_WORD_RE.sub("extra", s)
  s = _INTERNACIONAL_WORD_RE.sub("international", s)
  s = _YEAR_2000S_RE.sub("00s", s)
  s = _DECADE_19XX_RE.sub(r"\1", s)
  return CARDINAL_AFTER_BRAND_RE.sub(
    lambda m: f" {CARDINAL_WORD_MAP[m.group(1).lower()]}", s
  )


def tokenize_channel_name(text: str, *, split_alnum: bool = True) -> list[str]:
  """Tokenize a channel or stream name into normalized lowercase tokens."""
  raw_tokens = _RAW_TOKEN_RE.findall(normalize_channel_symbols(text))
  if not split_alnum:
    return raw_tokens
  out: list[str] = []
  for tok in raw_tokens:
    if tok in {"+", "&"}:
      out.append(tok)
      continue
    if m := LETTER_DIGIT_RE.match(tok):
      out.extend((m.group(1), m.group(2)))
    elif m_hd := GLUED_HD_SUFFIX_RE.match(tok):
      out.extend((m_hd.group(1), m_hd.group(2)))
    else:
      out.append(tok)
  return out


def strip_quality_tokens(tokens: Iterable[str]) -> list[str]:
  """Drop resolution/codec/feed quality markers from a token iterable."""
  return [t for t in tokens if t not in QUALITY_AND_TECH_TOKENS]


def _alpha_head_acronym(words: Sequence[str], suffix: str) -> str | None:
  """Return uppercase acronym of 3..5 leading alpha words when suffix hits."""
  if (
    len(words) >= 3
    and suffix.lower() in _INITIALISM_HEAD_SUFFIX_WORDS
    and 3 <= len(words) <= 5
    and all(w and w[0].isalpha() for w in words)
  ):
    return "".join(w[0] for w in words)
  return None


def extract_initialism_forms(title: str) -> list[str]:
  """Derive multi-word initialisms from non-acronym channel titles."""
  folded = strip_accents(title)
  words = [
    w
    for w in re.findall(r"[A-Za-z0-9]+", folded)
    if w.lower() not in INITIALISM_SKIP_WORDS
    and w.lower() not in {"east", "west", "pacific", "atlantic"}
  ]
  has_existing_acronym = (not folded.isupper()) and any(
    len(w) >= 2 and w.isupper() for w in words
  )
  if has_existing_acronym:
    return []

  out: list[str] = []
  last_two_low = [w.lower() for w in words[-2:]] if len(words) >= 2 else []
  if (
    3 <= len(words) <= 6
    and all(w[0].isalpha() for w in words)
    and words[-1].lower() in INITIALISM_END_NOUNS
    and last_two_low != ["cable", "network"]
  ):
    acronym = "".join(w[0] for w in words).upper()
    if 3 <= len(acronym) <= 5:
      out.append(acronym)
    if words[-1].lower() == "television" and 2 <= len(words) - 1 <= 4:
      stem_acr = "".join(w[0] for w in words[:-1]).upper()
      if len(stem_acr) >= 3:
        out.append(stem_acr)
      out.append(f"{stem_acr}TV")

  if len(words) >= 4 and (
    head_acr := _alpha_head_acronym(words[:-1], words[-1])
  ):
    out.append(f"{head_acr.upper()} {words[-1]}")
  return out


def build_initialism_spaceless_set(tokens: Sequence[str]) -> frozenset[str]:
  """Build lowercase spaceless initialisms for `tokens`."""
  forms: set[str] = set()
  alpha_all = [w for w in tokens if w and w[0].isalpha()]
  for word_list in (
    [w for w in alpha_all if w not in INITIALISM_SKIP_WORDS],
    alpha_all,
  ):
    if not word_list:
      continue
    forms.add("".join(w[0] for w in word_list))
    if head := [w for w in word_list if w not in _INITIALISM_STRIP_TAIL_WORDS]:
      stem = "".join(w[0] for w in head)
      forms.update((stem, f"{stem}tv"))
  if len(tokens) >= 4:
    pref = [w for w in tokens[:-1] if w and w[0].isalpha()]
    for cand_head in (
      [w for w in pref if w not in INITIALISM_SKIP_WORDS],
      pref,
    ):
      if acr := _alpha_head_acronym(cand_head, tokens[-1]):
        forms.update((f"{acr}{tokens[-1]}", f"{acr}{tokens[-1][0]}"))
  return frozenset(forms)

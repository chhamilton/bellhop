"""Multi-signal matcher mapping Xtream streams to cable lineup slots."""

from __future__ import annotations

import difflib
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass

from bellhop.common.text_utils import compact_alnum, strip_accents
from bellhop.pipeline.matcher_vocab import (
  BENIGN_QUALIFIER_TOKENS,
  BOUQUET_PREFIX_TOKENS,
  BROADCAST_WRAPPER_TOKENS,
  CA_METRO_MARKERS,
  CA_PROVINCE_MARKERS,
  CALLSIGN_ROOT_RE,
  CANADA_MARKERS,
  CANADA_PRIMARY_REGIONS,
  CODEC_CLEAN_RE,
  CONGLOMERATE_PREFIX_RULES,
  COUNTRY_PREFIX_CODES,
  DECADE_OR_NUM_RE,
  DELIMITER_SPLIT_RE,
  FAST_PLATFORM_TOKENS,
  FOREIGN_PREFIX_MARKERS,
  KNOWN_LOCAL_REGION_KEYS,
  LEADING_BRACKET_RE,
  MAJOR_SPINOFF_UMBRELLA_BRANDS,
  METRO_CITY_TOKENS,
  MONTREAL_MARKERS,
  NON_LINEAR_RE,
  OTA_CALLSIGN_RE,
  PAREN_CITY_RE,
  PRIMARY_OTA_BRAND_TOKENS,
  QUALITY_AND_TECH_TOKENS,
  QUEBEC_MARKERS,
  SEPARATOR_RE,
  SPINOFF_MODIFIER_TOKENS,
  TARGET_REGION_QUALIFIER_TOKENS,
  TIMESHIFT_RE,
  UK_MARKERS,
  US_MARKERS,
  US_METRO_MARKERS,
  US_OTA_CALLSIGN_RE,
  US_OTA_VIRTUAL_DIGIT_RE,
  US_PRIMARY_REGIONS,
  US_STATE_MARKERS,
  build_initialism_spaceless_set,
  strip_quality_tokens,
  tokenize_channel_name,
)
from bellhop.pipeline.models import (
  LineupChannel,
  MappedChannel,
  MatchCandidate,
  XtreamStream,
)

_BARKER_ORIGINATION_RE = re.compile(
  r"(?:\b(?:epg\s+local\s+origination|local\s+origination|local\s+programming|"
  r"ppv\s+barker|barker\s+channel|vod\s+entry\s+point|"
  r"time\s+shifting\s+information|on\s*demand|sur\s+demande)\b|"
  r"^(?:ditv|dtv|dt)\s*\d+$|^direct\s*tv\s+(?:dt\s*)?\d+\b|"
  r"\b(?:hottest\s+products|as\s+seen\s+on\s+tv|coolest\s+products|"
  r"productos\s+mejores)\b)",
  re.IGNORECASE,
)
_QUAL_4K_RE = re.compile(r"\b(?:4K|UHD|2160P)\b")
_QUAL_FHD_RE = re.compile(r"\b(?:FHD|1080P|1080I)\b")
_QUAL_HD_RE = re.compile(r"\b(?:HD|720P)\b")
_QUAL_SD_RE = re.compile(r"\b(?:SD|480P|540P|LQ)\b")
_QUAL_RAW_RE = re.compile(r"\b(?:60FPS|59FPS|RAW)\b")
_QUAL_CAT_HD_RE = re.compile(r"\b(?:4K|UHD|FHD|HD|RAW|60FPS)\b")
_QUAL_CAT_FPS_RE = re.compile(r"\b(?:60FPS|59FPS)\b")
_CODEC_HEVC_RE = re.compile(r"\b(?:HEVC|H\.?265)\b")
_BACKUP_FEED_RE = re.compile(r"(?:\b(?:BACKUP|BKP|BK|LOW)\b|\(BK\))")

_SOFT_GENRE_SPINOFFS = frozenset({"movies", "movie", "cinema", "+"})
_GENERIC_1W_TARGETS = frozenset(
  ["first", "one", "live", "max", "now", "star", "series", "tele"]
)
_ARTICLE_SET = frozenset(["the", "le", "la", "les", "l", "+", "&"])

_ALL_METRO_KEYS: tuple[str, ...] = tuple(CA_METRO_MARKERS) + tuple(
  US_METRO_MARKERS
)
_ALL_SUBREGION_KEYS: tuple[str, ...] = tuple(CA_PROVINCE_MARKERS) + tuple(
  US_STATE_MARKERS
)
_PREFIX_LANG_META_TOKENS: frozenset[str] = frozenset(
  COUNTRY_PREFIX_CODES
  | BOUQUET_PREFIX_TOKENS
  | MONTREAL_MARKERS
  | QUEBEC_MARKERS
  | CANADA_MARKERS
  | US_MARKERS
  | UK_MARKERS
  | FOREIGN_PREFIX_MARKERS
  | frozenset(
    ["en", "english", "french", "francais", "france", "euro", "latam"]
  )
)
_NON_CORE_TAIL_TOKENS: frozenset[str] = frozenset(
  QUALITY_AND_TECH_TOKENS | BENIGN_QUALIFIER_TOKENS | {"west", "pacific"}
)
_NATIVE_EPG_STOPWORDS: frozenset[str] = BENIGN_QUALIFIER_TOKENS | frozenset(
  {"ici", "radio", "plus", "and"}
)
_LANG_RULES: dict[str, tuple[frozenset[str], float, frozenset[str]]] = {
  "fr": (
    frozenset(["fr", "francais", "french", "qc", "quebec", "cafr", "frca"]),
    6.0,
    frozenset(["en", "english", "caen", "enca"]),
  ),
  "en": (
    frozenset(["en", "english", "caen", "enca"]),
    6.0,
    frozenset(
      ["fr", "francais", "french", "cafr", "frca", "es", "espanol", "spanish"]
    ),
  ),
  "es": (
    frozenset(["es", "espanol", "spanish", "latino", "mx"]),
    8.0,
    frozenset(["en", "english", "fr", "francais", "french"]),
  ),
}


def _contains_token_sequence(
  haystack: tuple[str, ...], needle: tuple[str, ...]
) -> bool:
  n = len(needle)
  return 0 < n <= len(haystack) and any(
    haystack[i : i + n] == needle for i in range(len(haystack) - n + 1)
  )


def _score_quality_tags(
  raw_name: str, category_name: str = ""
) -> tuple[float, str, list[str]]:
  upper = strip_accents(raw_name).upper()
  cat_upper = strip_accents(category_name).upper()
  score = 0.0
  tier = "unknown"
  notes: list[str] = []

  if _QUAL_4K_RE.search(upper):
    score, tier = 15.0, "4k"
    notes.append("quality:4K")
  elif _QUAL_FHD_RE.search(upper):
    score, tier = 14.0, "fhd"
    notes.append("quality:1080p/FHD")
  elif _QUAL_HD_RE.search(upper):
    score, tier = 10.0, "hd"
    notes.append("quality:HD")
  elif _QUAL_SD_RE.search(upper):
    score, tier = -8.0, "sd"
    notes.append("quality:SD")
  elif _QUAL_RAW_RE.search(upper):
    score, tier = 9.0, "hd"
    notes.append("quality:RAW")
  elif _QUAL_CAT_HD_RE.search(cat_upper):
    score, tier = 5.5, "hd"
    notes.append("quality:cat_HD")

  if _QUAL_RAW_RE.search(upper) and "quality:RAW" not in notes:
    score += 3.0
    notes.append("60fps/raw")
  elif "quality:RAW" not in notes and _QUAL_CAT_FPS_RE.search(cat_upper):
    score += 2.0
    notes.append("cat:60fps")

  if _CODEC_HEVC_RE.search(upper):
    score += 2.0
    notes.append("codec:HEVC")
  if _BACKUP_FEED_RE.search(upper):
    score -= 10.0
    notes.append("backup_feed")

  prefix_part = f"{raw_name.split(':', 1)[0]} {category_name}"
  if (
    set(tokenize_channel_name(prefix_part, split_alnum=False))
    & FAST_PLATFORM_TOKENS
  ):
    score -= 6.0
    notes.append("fast_platform")

  return score, tier, notes


def _compact_epg_stem(epg_id_lower: str) -> str:
  return compact_alnum(epg_id_lower.rsplit(".", 1)[0]) if epg_id_lower else ""


def _epg_tld_matches_target(
  epg_id_lower: str,
  target_regions: AbstractSet[str] | None,
  *,
  channel_language: str | None = None,
) -> bool:
  """Verify `.ca`/`.fr`/`.uk` EPG TLDs belong to target lineup regions."""
  if target_regions is None or "." not in epg_id_lower:
    return True
  tld = epg_id_lower.rsplit(".", 1)[1]
  if tld == "ca":
    return "ca" in target_regions
  if tld == "uk":
    return "uk" in target_regions
  if tld == "fr":
    return "fr" in target_regions or (
      "qc" in target_regions and channel_language in (None, "fr")
    )
  return True


def _is_plausible_native_epg(
  epg_id_lower: str,
  *,
  tvg_id_lower: str | None,
  callsign_tok: str | None,
  alias_specs: Sequence[tuple[int, str, tuple[str, ...]]],
  epg_compact: str | None = None,
  tvg_compact: str | None = None,
  target_regions: AbstractSet[str] | None = None,
  channel_language: str | None = None,
) -> bool:
  """Verify a provider's epg_channel_id plausibly belongs to this channel."""
  if not epg_id_lower or not _epg_tld_matches_target(
    epg_id_lower, target_regions, channel_language=channel_language
  ):
    return False
  if tvg_id_lower and epg_id_lower == tvg_id_lower:
    return True
  compact_epg = (
    epg_compact if epg_compact is not None else _compact_epg_stem(epg_id_lower)
  )
  if not compact_epg:
    return False
  if (
    callsign_tok
    and len(callsign_tok) >= 3
    and compact_epg.startswith(callsign_tok)
  ):
    return True
  if tvg_id_lower:
    compact_tvg = (
      tvg_compact
      if tvg_compact is not None
      else _compact_epg_stem(tvg_id_lower)
    )
    if len(compact_tvg) >= 3 and (
      compact_tvg in compact_epg or compact_epg in compact_tvg
    ):
      return True

  saw_distinctive = False
  for _, _, a_toks in alias_specs:
    joined = "".join(a_toks)
    if len(joined) >= 4 and (
      compact_epg.startswith(joined)
      or (len(compact_epg) >= 4 and joined.startswith(compact_epg))
    ):
      return True
    for tok in a_toks:
      if tok in _NATIVE_EPG_STOPWORDS:
        continue
      saw_distinctive = True
      if (len(tok) >= 6 and tok in compact_epg) or (
        len(tok) >= 4 and compact_epg.startswith(tok)
      ):
        return True

  if not saw_distinctive:
    return any(
      len(a_toks) >= 2 and all(t in compact_epg for t in a_toks)
      for _, _, a_toks in alias_specs
    )
  return False


@dataclass(slots=True)
class _PreparedStream:
  stream: XtreamStream
  core_tokens: tuple[str, ...]
  trimmed_core_tokens: tuple[str, ...]
  full_tokens: frozenset[str]
  full_str: str
  regions: frozenset[str]
  prefix_regions: frozenset[str]
  has_foreign_prefix: bool
  quality_score: float
  quality_tier: str
  quality_notes: tuple[str, ...]
  is_nonlinear: bool
  is_timeshift: bool
  epg_id_lower: str
  epg_compact: str


def _infer_stream_regions(
  full_tokens: frozenset[str],
  full_str: str,
  prefix_toks: frozenset[str],
  epg_lower: str,
) -> tuple[frozenset[str], frozenset[str]]:
  """Infer channel and prefix region codes from normalized metadata."""
  regions: set[str] = set()
  prefix_regions: set[str] = set()

  for markers, country in ((CA_METRO_MARKERS, "ca"), (US_METRO_MARKERS, "us")):
    for metro, toks in markers.items():
      if (
        (full_tokens & toks)
        or (metro == "montreal" and bool(full_tokens & MONTREAL_MARKERS))
        or (metro == "newyork" and "new york" in full_str)
        or (metro == "losangeles" and "los angeles" in full_str)
      ):
        regions.update((metro, country))
  for prov, toks in CA_PROVINCE_MARKERS.items():
    if prov != "qc" and (full_tokens & toks):
      regions.update((prov, "ca"))
  for st_code, toks in US_STATE_MARKERS.items():
    if full_tokens & toks:
      regions.update((st_code, "us"))

  has_fr_prefix = bool(prefix_toks & {"fr", "french", "francais"})
  if re.search(
    r"\b(?:tva|noovo|ici|citytv|cbc|ctv|global)\s+(?:tv\s+)?quebec\b",
    full_str,
  ):
    regions.update(("quebeccity", "qc", "ca"))
  if (
    (prefix_toks & QUEBEC_MARKERS)
    or bool(full_tokens & (QUEBEC_MARKERS - {"quebec"}))
    or (bool(prefix_toks & {"ca", "canada"}) and has_fr_prefix)
  ):
    regions.update(("qc", "ca"))
    prefix_regions.add("qc")
  elif "quebec" in full_tokens and "quebeccity" not in regions:
    regions.update(("qc", "ca"))

  epg_stem = _compact_epg_stem(epg_lower)
  if len(epg_stem) >= 6:
    for markers, country in (
      (CA_METRO_MARKERS, "ca"),
      (US_METRO_MARKERS, "us"),
    ):
      for metro in markers:
        if len(metro) >= 6 and metro in epg_stem:
          regions.update((metro, country))

  if (full_tokens & CANADA_MARKERS) or epg_lower.endswith(".ca"):
    regions.add("ca")
  if prefix_toks & CANADA_MARKERS:
    prefix_regions.add("ca")
  if (full_tokens & US_MARKERS) or epg_lower.endswith(".us"):
    regions.add("us")
  if prefix_toks & US_MARKERS:
    prefix_regions.add("us")
  if (prefix_toks & UK_MARKERS) or epg_lower.endswith(".uk"):
    regions.add("uk")
    prefix_regions.add("uk")
  if (
    "france" in prefix_toks
    or (
      "fr" in prefix_toks
      and not (prefix_toks & {"ca", "can", "canada", "qc", "quebec"})
    )
    or epg_lower.endswith(".fr")
  ):
    regions.add("fr")
    prefix_regions.add("fr")
  if prefix_toks & FOREIGN_PREFIX_MARKERS:
    regions.update(("foreign",))
    prefix_regions.add("foreign")
  return frozenset(regions), frozenset(prefix_regions)


def _prepare_stream(stream: XtreamStream) -> _PreparedStream | None:
  raw_name = stream.name.strip()
  if not raw_name or SEPARATOR_RE.match(raw_name):
    return None

  is_nonlinear = bool(
    NON_LINEAR_RE.search(raw_name) or NON_LINEAR_RE.search(stream.category_name)
  )
  prefix_chunks: list[str] = []
  working = raw_name
  if m_bracket := LEADING_BRACKET_RE.match(working):
    prefix_chunks.append(m_bracket.group(0))
    working = working[m_bracket.end() :].strip()

  cat_prefix_toks = (
    frozenset(tokenize_channel_name(stream.category_name, split_alnum=False))
    - QUALITY_AND_TECH_TOKENS
    - {"live", "streams", "channels"}
  )
  parts = [p.strip() for p in DELIMITER_SPLIT_RE.split(working) if p.strip()]
  idx = 0
  while idx < len(parts) - 1:
    seg_tokens = tokenize_channel_name(parts[idx], split_alnum=False)
    is_meta = len(seg_tokens) <= 3 and any(
      t in _PREFIX_LANG_META_TOKENS for t in seg_tokens
    )
    next_toks = tokenize_channel_name(parts[idx + 1], split_alnum=True)
    is_cat = (
      bool(seg_tokens)
      and len(seg_tokens) <= 3
      and set(seg_tokens) <= cat_prefix_toks
      and not (set(next_toks) <= _NON_CORE_TAIL_TOKENS)
    )
    if not (is_meta or is_cat):
      break
    prefix_chunks.append(parts[idx])
    idx += 1
  core_source = " ".join(parts[idx:]) if len(parts) >= 2 else working

  core_cleaned = CODEC_CLEAN_RE.sub(" ", core_source)
  raw_core_tokens = strip_quality_tokens(
    tokenize_channel_name(core_cleaned, split_alnum=True)
  ) or tokenize_channel_name(core_source, split_alnum=True)
  if not raw_core_tokens:
    return None

  core_tokens = tuple(raw_core_tokens)
  if len(core_tokens) >= 2 and core_tokens[0] in COUNTRY_PREFIX_CODES:
    trimmed = core_tokens[1:]
  elif len(core_tokens) >= 3 and f"{core_tokens[0]}{core_tokens[1]}" in {
    "cafr",
    "frca",
    "enca",
    "caen",
  }:
    trimmed = core_tokens[2:]
  else:
    trimmed = core_tokens

  for carrier_prefix, subnetworks in CONGLOMERATE_PREFIX_RULES:
    plen = len(carrier_prefix)
    if (
      len(trimmed) >= plen + 2
      and trimmed[:plen] == carrier_prefix
      and trimmed[plen] in subnetworks
    ):
      trimmed = trimmed[plen:]
      core_tokens = trimmed
      break

  combined_meta = (
    f"{' '.join(prefix_chunks)} {stream.category_name} "
    f"{CODEC_CLEAN_RE.sub(' ', raw_name)}"
  )
  full_token_list = strip_quality_tokens(
    tokenize_channel_name(combined_meta, split_alnum=True)
  )
  prefix_toks = frozenset(
    tokenize_channel_name(
      f"{' '.join(prefix_chunks)} {stream.category_name}", split_alnum=False
    )
  )
  epg_lower = stream.epg_channel_id.strip().lower()
  regions, prefix_regions = _infer_stream_regions(
    frozenset(full_token_list),
    f" {' '.join(full_token_list)} ",
    prefix_toks,
    epg_lower,
  )
  has_foreign_prefix = bool(
    prefix_regions & {"foreign", "uk", "fr"}
    and not (prefix_regions == {"fr"} and (regions & {"qc", "ca"}))
  )
  q_score, q_tier, q_notes = _score_quality_tags(raw_name, stream.category_name)

  return _PreparedStream(
    stream=stream,
    core_tokens=core_tokens,
    trimmed_core_tokens=trimmed,
    full_tokens=frozenset(full_token_list),
    full_str=f" {' '.join(full_token_list)} ",
    regions=regions,
    prefix_regions=prefix_regions,
    has_foreign_prefix=has_foreign_prefix,
    quality_score=q_score,
    quality_tier=q_tier,
    quality_notes=tuple(q_notes),
    is_nonlinear=is_nonlinear,
    is_timeshift=bool(TIMESHIFT_RE.search(raw_name)),
    epg_id_lower=epg_lower,
    epg_compact=_compact_epg_stem(epg_lower),
  )


def _station_group_key(ch: LineupChannel) -> str:
  """Group same-lineup identical stations or HD/4K twins of the same brand."""
  brand_core = "".join(
    t
    for t in strip_quality_tokens(
      tokenize_channel_name(ch.name, split_alnum=True)
    )
    if t not in {"canada", "usa", "us"}
  )
  name_low = ch.name.lower()
  dir_tag = (
    "west"
    if ("west" in ch.regions or any(w in name_low for w in ("west", "pacific")))
    else ("east" if any(w in name_low for w in ("east", "eastern")) else "")
  )
  if ch.gracenote_station_id and ch.gracenote_station_id.strip():
    if brand_core and len(brand_core) >= 4:
      return f"gn:{ch.language}:{brand_core}:{dir_tag}"
    return f"gn:{ch.language}:{ch.gracenote_station_id.strip()}"
  cs = (ch.callsign or "").strip().upper()
  nm = compact_alnum(ch.name)
  return f"cs:{ch.language}:{cs}:{nm}" if cs else f"nm:{ch.language}:{nm}"


def _resolve_cs_root(callsign_tok: str, channel: LineupChannel) -> str:
  """Return canonical callsign root, stripping virtual digits on US OTA."""
  root = CALLSIGN_ROOT_RE.sub("", callsign_tok).strip("-")
  if US_OTA_VIRTUAL_DIGIT_RE.match(root):
    name_words = set(tokenize_channel_name(channel.name, split_alnum=False))
    alias_toks = set(
      tokenize_channel_name(" ".join(channel.aliases), split_alnum=True)
    )
    if root[:4] in name_words or bool(alias_toks & PRIMARY_OTA_BRAND_TOKENS):
      return root[:4]
  return root


@dataclass(frozen=True, slots=True)
class _ChannelQuery:
  channel: LineupChannel
  alias_specs: tuple[tuple[int, str, tuple[str, ...]], ...]
  rebrand_flags: tuple[bool, ...]
  callsign_tok: str | None
  cs_root: str | None
  cs_split: tuple[str, ...]
  cs_tail: str | None
  callsign_tuples: frozenset[tuple[str, ...]]
  tvg_id_lower: str | None
  tvg_compact: str
  target_regions: frozenset[str]
  base_allowed_extra: frozenset[str]
  is_local: bool
  is_ota_cs: bool
  is_ota_diginet: bool
  station_brand_tokens: frozenset[str]
  primary_claim_tokens: frozenset[str]
  alias_text_low: str
  alias_raw_toks: frozenset[str]
  prefers_west: bool
  exclude_phrases: tuple[str, ...]


def _build_channel_query(channel: LineupChannel) -> _ChannelQuery:
  alias_specs_list: list[tuple[int, str, tuple[str, ...]]] = []
  for idx, alias in enumerate(channel.aliases or [channel.name]):
    toks = strip_quality_tokens(
      tokenize_channel_name(alias, split_alnum=True)
    ) or tokenize_channel_name(alias, split_alnum=True)
    if toks:
      alias_specs_list.append((idx, alias, tuple(toks)))

  cs_tok = channel.callsign.lower() if channel.callsign else None
  cs_root = _resolve_cs_root(cs_tok, channel) if cs_tok else None
  cs_split = (
    tuple(tokenize_channel_name(cs_tok, split_alnum=True)) if cs_tok else ()
  )
  cs_tuples = frozenset(
    tup
    for tup in (
      (cs_tok,) if cs_tok else (),
      (cs_root,) if cs_root else (),
      cs_split,
    )
    if tup
  )
  tvg_low = channel.tvg_id.lower() if channel.tvg_id else None
  target_regions = frozenset(channel.regions)
  alias_low = " ".join(channel.aliases).lower()
  alias_toks_set = set(tokenize_channel_name(alias_low, split_alnum=True))
  is_ota_cs = bool(cs_root and OTA_CALLSIGN_RE.match(cs_root))
  name_toks = set(tokenize_channel_name(f"{channel.name} {alias_low}"))
  is_local = (
    is_ota_cs
    or bool(name_toks & METRO_CITY_TOKENS)
    or ("local" in channel.group.lower())
  )

  allowed_extra = set(BENIGN_QUALIFIER_TOKENS)
  for reg_key in target_regions:
    if is_local or reg_key == "west":
      if reg_key in KNOWN_LOCAL_REGION_KEYS:
        allowed_extra.add(reg_key)
      allowed_extra.update(TARGET_REGION_QUALIFIER_TOKENS.get(reg_key, ()))
  base_allowed = frozenset(allowed_extra)

  ch_name_toks = tuple(
    strip_quality_tokens(tokenize_channel_name(channel.name, split_alnum=True))
  )
  cs_ignore = {t for t in (cs_tok, cs_root) if t}
  brand_only = [
    t
    for t in ch_name_toks
    if len(t) >= 2
    and not t.isdigit()
    and t not in base_allowed
    and t not in cs_ignore
  ]
  is_ota_diginet = bool(
    is_ota_cs
    and (
      bool(cs_tok and re.search(r"(?:dt|tv|cd|lp)[2-9]$", cs_tok))
      or (channel.chno >= 1_000_000 and (channel.chno % 100) >= 2)
      or (bool(brand_only) and not (set(brand_only) & PRIMARY_OTA_BRAND_TOKENS))
    )
  )
  cs_tail = (
    cs_root[1:]
    if (
      not is_ota_diginet
      and cs_root
      and US_OTA_CALLSIGN_RE.match(cs_root)
      and cs_root[1:] not in MAJOR_SPINOFF_UMBRELLA_BRANDS
    )
    else None
  )

  claim_toks: set[str] = set()
  for src in (channel.name, channel.callsign or ""):
    claim_toks.update(
      set(strip_quality_tokens(tokenize_channel_name(src)))
      - BENIGN_QUALIFIER_TOKENS
      - {"+", "&"}
    )

  rebrand_ignore = base_allowed | QUALITY_AND_TECH_TOKENS | {"+", "&"}
  primary_brand = frozenset(ch_name_toks) - rebrand_ignore
  primary_compact = "".join(primary_brand)
  init_forms = build_initialism_spaceless_set(ch_name_toks)
  rebrand_flags: list[bool] = []
  for rank_idx, _raw, a_toks in alias_specs_list:
    a_comp = "".join(t for t in a_toks if t != "&")
    is_cs_or_init = bool(
      a_comp in init_forms
      or a_toks in cs_tuples
      or (
        len(a_comp) >= 4
        and (
          a_comp in primary_compact
          or (len(primary_compact) >= 4 and primary_compact in a_comp)
        )
      )
      or (is_ota_cs and (set(a_toks) & PRIMARY_OTA_BRAND_TOKENS))
    )
    rebrand_flags.append(
      bool(
        rank_idx > 0
        and (set(a_toks) - primary_brand - rebrand_ignore)
        and (primary_brand - set(a_toks) - rebrand_ignore)
        and not is_cs_or_init
      )
    )

  exclude_phrases = tuple(
    f" {' '.join(ex_toks)} "
    for ex in channel.exclude
    if (ex_toks := tokenize_channel_name(ex, split_alnum=True))
  )
  # Append "<Brand> 1" when sibling "<Brand> 2" is excluded (e.g. Super Ecran).
  if (
    ch_name_toks
    and not any(t.isdigit() for t in ch_name_toks)
    and f" {' '.join((*ch_name_toks, '2'))} " in exclude_phrases
    and f" {' '.join((*ch_name_toks, '1'))} " not in exclude_phrases
  ):
    alias_specs_list.append(
      (len(alias_specs_list), f"{channel.name} 1", (*ch_name_toks, "1"))
    )
    rebrand_flags.append(False)

  return _ChannelQuery(
    channel=channel,
    alias_specs=tuple(alias_specs_list),
    rebrand_flags=tuple(rebrand_flags),
    callsign_tok=cs_tok,
    cs_root=cs_root,
    cs_split=cs_split,
    cs_tail=cs_tail,
    callsign_tuples=cs_tuples,
    tvg_id_lower=tvg_low,
    tvg_compact=_compact_epg_stem(tvg_low) if tvg_low else "",
    target_regions=target_regions,
    base_allowed_extra=base_allowed,
    is_local=is_local,
    is_ota_cs=is_ota_cs,
    is_ota_diginet=is_ota_diginet,
    station_brand_tokens=frozenset(
      (set(ch_name_toks) | (alias_toks_set & PRIMARY_OTA_BRAND_TOKENS))
      - base_allowed
      - cs_ignore
    ),
    primary_claim_tokens=frozenset(claim_toks),
    alias_text_low=alias_low,
    alias_raw_toks=frozenset(tokenize_channel_name(alias_low)),
    prefers_west=(
      "west" in target_regions
      or any(w in alias_low for w in ("west", "pacific"))
    ),
    exclude_phrases=exclude_phrases,
  )


def _brand_typo_similarity(a_brand: list[str], c_brand: list[str]) -> float:
  """Return `[0, 1]` typo similarity for near-identical brand stems."""
  if len(a_brand) == len(c_brand):
    if all(
      wa == wc
      or (
        min(len(wa), len(wc)) >= 5
        and wa[0] == wc[0]
        and difflib.SequenceMatcher(None, wa, wc).ratio() >= 0.84
      )
      for wa, wc in zip(a_brand, c_brand, strict=True)
    ):
      return difflib.SequenceMatcher(
        None, " ".join(a_brand), " ".join(c_brand)
      ).ratio()
    return 0.0
  a_j, c_j = "".join(a_brand), "".join(c_brand)
  if (
    min(len(a_j), len(c_j)) >= 5
    and a_j[:4] == c_j[:4]
    and abs(len(a_j) - len(c_j)) <= 1
  ):
    return difflib.SequenceMatcher(None, a_j, c_j).ratio()
  return 0.0


class ChannelMatcher:
  """Indexes an Xtream catalog and ranks candidates for each lineup slot."""

  def __init__(
    self,
    streams: Iterable[XtreamStream],
    *,
    pinned_streams: Mapping[str | int, int] | None = None,
    min_score: float = 45.0,
    on_progress: Callable[[int, int], None] | None = None,
  ) -> None:
    self.pinned_streams: dict[str | int, int] = dict(pinned_streams or {})
    self.min_score = min_score
    self._streams_by_id: dict[int, XtreamStream] = {}
    self._prepared: list[_PreparedStream] = []
    self._token_index: dict[str, set[int]] = defaultdict(set)
    self._compound_index: dict[str, set[int]] = defaultdict(set)
    self._epg_index: dict[str, list[int]] = defaultdict(list)
    self._typo_buckets: dict[tuple[str, int], list[tuple[str, set[int]]]] = (
      defaultdict(list)
    )

    stream_list = list(streams)
    total_streams = len(stream_list)
    step = max(1, total_streams // 20) if total_streams else 1
    if on_progress is not None and total_streams > 0:
      on_progress(0, total_streams)

    for s_idx, stream in enumerate(stream_list, start=1):
      if (
        on_progress is not None and s_idx % step == 0 and s_idx < total_streams
      ):
        on_progress(s_idx, total_streams)
      self._streams_by_id[stream.stream_id] = stream
      prep = _prepare_stream(stream)
      if prep is None:
        continue
      idx = len(self._prepared)
      self._prepared.append(prep)
      for tok in set(prep.core_tokens) | set(prep.trimmed_core_tokens):
        self._token_index[tok].add(idx)
      for core in (prep.core_tokens, prep.trimmed_core_tokens):
        joined = "".join(t for t in core if t not in {"+", "&"})
        if len(joined) >= 4:
          self._compound_index[joined].add(idx)
      if prep.epg_id_lower:
        self._epg_index[prep.epg_id_lower].append(idx)

    for vocab_tok, idxs in self._token_index.items():
      if len(vocab_tok) >= 3:
        self._typo_buckets[(vocab_tok[0], len(vocab_tok))].append(
          (vocab_tok, idxs)
        )

    if on_progress is not None and total_streams > 0:
      on_progress(total_streams, total_streams)

  def with_pins(
    self, pinned_streams: Mapping[str | int, int] | None = None
  ) -> ChannelMatcher:
    """Return a matcher sharing prebuilt indices with new `pinned_streams`."""
    clone = ChannelMatcher.__new__(ChannelMatcher)
    clone.pinned_streams = dict(pinned_streams or {})
    clone.min_score = self.min_score
    clone._streams_by_id = self._streams_by_id
    clone._prepared = self._prepared
    clone._token_index = self._token_index
    clone._compound_index = self._compound_index
    clone._epg_index = self._epg_index
    clone._typo_buckets = self._typo_buckets
    return clone

  def match_lineup(
    self,
    channels: Iterable[LineupChannel],
    *,
    max_candidates: int = 10,
    invalid_stream_ids_by_channel: Mapping[str | int, set[int]] | None = None,
    on_progress: Callable[[int, int, str], None] | None = None,
  ) -> list[MappedChannel]:
    """Multipass matcher: strong brands claim streams before fuzzy pass."""
    channel_list = list(channels)
    pool_limit = max(max_candidates * 2, 20)
    raw_by_cid: dict[str, list[MatchCandidate]] = {}
    total_channels = len(channel_list)
    step = max(1, min(20, total_channels // 20)) if total_channels else 1
    for c_idx, ch in enumerate(channel_list, start=1):
      raw_by_cid[ch.channel_id] = self.find_candidates(ch, limit=pool_limit)
      if on_progress is not None and (
        c_idx % step == 0 or c_idx == total_channels
      ):
        on_progress(c_idx, total_channels, ch.name)
    group_by_cid: dict[str, str] = {
      ch.channel_id: _station_group_key(ch) for ch in channel_list
    }
    city_by_group: dict[str, str] = {}
    for ch in channel_list:
      gk = group_by_cid[ch.channel_id]
      if gk not in city_by_group:
        parens = PAREN_CITY_RE.findall(ch.name)
        city_by_group[gk] = compact_alnum(parens[-1]) if parens else ""

    stream_claims: dict[int, list[tuple[float, int, str, str]]] = defaultdict(
      list
    )
    for ch in channel_list:
      bad_ids: set[int] = set()
      if invalid_stream_ids_by_channel:
        bad_ids |= invalid_stream_ids_by_channel.get(ch.channel_id) or set()
        bad_ids |= invalid_stream_ids_by_channel.get(ch.chno) or set()
      viable = [
        c
        for c in raw_by_cid[ch.channel_id]
        if c.stream.stream_id not in bad_ids
      ]
      if viable and viable[0].is_high_confidence:
        stream_claims[viable[0].stream.stream_id].append(
          (
            viable[0].score,
            -ch.chno,
            ch.channel_id,
            group_by_cid[ch.channel_id],
          )
        )

    exclusive_owner: dict[int, str] = {}
    best_claim_score: dict[int, float] = {}
    for sid, claims in stream_claims.items():
      best_by_group: dict[str, tuple[float, int, str]] = {}
      for sc, neg_chno, cid, gk in claims:
        cand_key = (sc, neg_chno, cid)
        if gk not in best_by_group or cand_key > best_by_group[gk]:
          best_by_group[gk] = cand_key
      ranked = sorted(best_by_group.items(), key=lambda kv: kv[1], reverse=True)
      win_gk, (win_score, _, _) = ranked[0]
      best_claim_score[sid] = win_score
      if len(ranked) == 1:
        exclusive_owner[sid] = win_gk
        continue
      runner_gk, (runner_score, _, _) = ranked[1]
      win_city = city_by_group.get(win_gk, "")
      run_city = city_by_group.get(runner_gk, "")
      if win_score >= runner_score + 6.0 or (
        bool(win_city and run_city and win_city != run_city)
      ):
        exclusive_owner[sid] = win_gk

    out: list[MappedChannel] = []
    for ch in channel_list:
      gk = group_by_cid[ch.channel_id]
      filtered = [
        c
        for c in raw_by_cid[ch.channel_id]
        if exclusive_owner.get(c.stream.stream_id) in (None, gk)
        and (
          c.stream.stream_id not in best_claim_score
          or c.score >= best_claim_score[c.stream.stream_id] - 5.5
        )
      ]
      out.append(
        MappedChannel(channel=ch, candidates=filtered[:max_candidates])
      )
    return out

  def _gather_candidate_indices(self, query: _ChannelQuery) -> set[int]:
    cands: set[int] = set()
    if query.tvg_id_lower and query.tvg_id_lower in self._epg_index:
      cands.update(self._epg_index[query.tvg_id_lower])
    if query.callsign_tok:
      for cs_var in {query.callsign_tok, query.cs_root}:
        if not cs_var:
          continue
        if cs_var in self._token_index:
          cands.update(self._token_index[cs_var])
        for sfx in (".ca", ".us"):
          if (cs_epg := f"{cs_var}{sfx}") in self._epg_index:
            cands.update(self._epg_index[cs_epg])
      if (
        query.cs_tail
        and query.cs_tail in self._token_index
        and len(self._token_index[query.cs_tail]) <= 220
      ):
        cands.update(self._token_index[query.cs_tail])

    selective_cap = max(220, len(self._prepared) // 25)
    for _, _, a_toks in query.alias_specs:
      compound_key = "".join(t for t in a_toks if t not in {"+", "&"})
      if len(compound_key) >= 4 and compound_key in self._compound_index:
        cands.update(self._compound_index[compound_key])
      if len(a_toks) >= 2 and a_toks[0] in {"the", "le", "la", "les"}:
        no_art = "".join(t for t in a_toks[1:] if t not in {"+", "&"})
        if len(no_art) >= 4 and no_art in self._compound_index:
          cands.update(self._compound_index[no_art])

      postings = [
        self._token_index[t] for t in a_toks if t in self._token_index
      ]
      if len(postings) == len(a_toks) and postings:
        cands.update(set(postings[0]).intersection(*postings[1:]))

      if (
        len(a_toks) == 1
        and len(a_toks[0]) == 1
        and a_toks[0] in self._token_index
        and len(self._token_index[a_toks[0]]) <= selective_cap
      ):
        cands.update(self._token_index[a_toks[0]])

      ranked_anchors = sorted(
        (
          t
          for t in a_toks
          if t in self._token_index
          and len(t) >= 2
          and not t.isdigit()
          and t not in {"+", "&"}
        ),
        key=lambda t: len(self._token_index[t]),
      )
      if ranked_anchors:
        added_selective = False
        for anchor_tok in ranked_anchors[:3]:
          pset = self._token_index[anchor_tok]
          if len(pset) <= selective_cap:
            cands.update(pset)
            added_selective = True
        if not added_selective and len(ranked_anchors) >= 2:
          cands.update(
            self._token_index[ranked_anchors[0]]
            & self._token_index[ranked_anchors[1]]
          )
      elif len(a_toks) == 1 and len(a_toks[0]) >= 5:
        needle = a_toks[0]
        n_len = len(needle)
        for cand_len in range(max(3, n_len - 2), n_len + 3):
          for vocab_tok, idxs in self._typo_buckets.get(
            (needle[0], cand_len), ()
          ):
            if (
              len(idxs) <= selective_cap
              and difflib.SequenceMatcher(None, needle, vocab_tok).ratio()
              >= 0.84
            ):
              cands.update(idxs)
    return cands

  def find_candidates(
    self, channel: LineupChannel, *, limit: int = 10
  ) -> list[MatchCandidate]:
    """Score and rank Xtream streams for a single `LineupChannel`."""
    results: list[MatchCandidate] = []
    seen_ids: set[int] = set()

    pinned_id = self.pinned_streams.get(channel.channel_id)
    if pinned_id is None:
      pinned_id = self.pinned_streams.get(channel.chno)
    if pinned_id is None and channel.sd_chno is not None:
      pinned_id = self.pinned_streams.get(channel.sd_chno)
    if pinned_id is not None and pinned_id in self._streams_by_id:
      p_stream = self._streams_by_id[pinned_id]
      _, p_tier, _ = _score_quality_tags(p_stream.name, p_stream.category_name)
      results.append(
        MatchCandidate(
          stream=p_stream,
          score=1000.0,
          reasons=["pinned_stream_id"],
          quality_tier=p_tier,
          has_native_epg=bool(p_stream.epg_channel_id.strip()),
          is_high_confidence=True,
        )
      )
      seen_ids.add(pinned_id)
    elif _BARKER_ORIGINATION_RE.search(channel.name):
      return []

    query = _build_channel_query(channel)
    for idx in self._gather_candidate_indices(query):
      prep = self._prepared[idx]
      if prep.stream.stream_id in seen_ids or prep.is_nonlinear:
        continue
      if any(ex in prep.full_str for ex in query.exclude_phrases):
        continue
      if (cand := self._score_candidate(query=query, prep=prep)) is not None:
        results.append(cand)

    results.sort(
      key=lambda c: (-c.score, not c.has_native_epg, c.stream.stream_id)
    )
    return results[:limit]

  def _is_rare_specialty_brand(
    self,
    a_toks: tuple[str, ...],
    c_toks: tuple[str, ...],
    allowed_extra: AbstractSet[str],
  ) -> bool:
    """Return True if tokens share an ultra-rare non-umbrella brand."""
    alias_set = set(a_toks)
    cand_set = set(c_toks)
    if (alias_set | cand_set) & MAJOR_SPINOFF_UMBRELLA_BRANDS:
      return False
    if any(
      len(t) >= 3
      and t not in allowed_extra
      and len(self._token_index.get(t, ())) <= 3
      for t in cand_set
    ):
      return True
    a_clean = "".join(t for t in a_toks if t != "&")
    c_clean = "".join(t for t in c_toks if t != "&")
    return (
      len(a_clean) >= 5
      and len(self._compound_index.get(a_clean, ())) <= 3
      and c_clean.startswith(a_clean)
    )

  def _extract_brand_stems(
    self,
    a_toks: tuple[str, ...],
    c_toks: tuple[str, ...],
    *,
    allowed_extra: AbstractSet[str],
    effective_spinoff_tokens: AbstractSet[str],
    is_ota_cs: bool = False,
  ) -> tuple[list[str], list[str], bool] | None:
    """Extract normalized `(a_brand, c_brand, rare_intl_ok)` or `None`."""
    if not a_toks or not c_toks:
      return None
    if {t for t in a_toks if DECADE_OR_NUM_RE.match(t)} != {
      t for t in c_toks if DECADE_OR_NUM_RE.match(t)
    }:
      return None

    alias_set = set(a_toks)
    cand_set = set(c_toks)
    added_sp = (cand_set - alias_set) & effective_spinoff_tokens
    dropped_sp = (alias_set - cand_set) & SPINOFF_MODIFIER_TOKENS
    if added_sp and dropped_sp:
      return None

    eff_extra = set(allowed_extra)
    rare_intl_ok = False
    if added_sp:
      if not (
        added_sp <= {"international", "news"}
        and not (is_ota_cs and "news" in added_sp)
        and self._is_rare_specialty_brand(a_toks, c_toks, eff_extra)
      ):
        return None
      eff_extra |= added_sp
      rare_intl_ok = True

    if dropped_sp:
      is_rare_drop = dropped_sp <= {
        "international"
      } and self._is_rare_specialty_brand(a_toks, c_toks, eff_extra)
      is_soft_drop = (
        dropped_sp <= _SOFT_GENRE_SPINOFFS
        and len((cand_set - eff_extra) - {"+", "&"}) >= 2
      )
      if not (is_rare_drop or is_soft_drop):
        return None
      eff_extra |= dropped_sp
      rare_intl_ok = is_rare_drop

    if len(a_toks) == 1 and len(a_toks[0]) <= 2 and a_toks[0] not in cand_set:
      return None

    def _strip_side(toks: tuple[str, ...]) -> list[str]:
      kept = [t for t in toks if t not in eff_extra and t not in {"+", "&"}]
      if len("".join(kept)) <= 2 and "tv" in toks:
        kept = [
          t
          for t in toks
          if t not in (eff_extra - {"tv"}) and t not in {"+", "&"}
        ]
      return kept

    a_brand = _strip_side(a_toks)
    c_brand = _strip_side(c_toks)
    if (
      a_brand
      and c_brand
      and a_brand[0] in {"atn", "stc"}
      and len(a_brand) >= 2
      and a_brand[1:] == c_brand
      and len("".join(c_brand)) >= 4
      and bool(set(c_brand) - SPINOFF_MODIFIER_TOKENS)
    ):
      a_brand = a_brand[1:]

    if (
      len(c_brand) == 1
      and c_brand[0] in _GENERIC_1W_TARGETS
      and [t for t in a_toks if t not in _ARTICLE_SET]
      != [t for t in c_toks if t not in _ARTICLE_SET]
    ):
      return None

    if not a_brand or not c_brand:
      return None
    return a_brand, c_brand, rare_intl_ok

  def _score_alias_identity(
    self,
    *,
    query: _ChannelQuery,
    prep: _PreparedStream,
    cand_cores: tuple[tuple[str, ...], ...],
    allowed_extra: set[str],
    effective_spinoff_tokens: frozenset[str],
    has_direct_callsign: bool,
  ) -> tuple[float, str, bool, bool, bool]:
    """Score exact, stem, phrase, typo, and EPG-acronym alias hits."""
    best_score = 0.0
    best_reason = ""
    used_legacy = False
    is_strong = False
    matched_cs_alias = False

    for (rank_idx, alias_raw, a_toks), is_legacy in zip(
      query.alias_specs, query.rebrand_flags, strict=True
    ):
      spec_bonus = max(0.0, 4.0 - rank_idx * 0.75)
      a_spaceless = "".join(t for t in a_toks if t != "&")
      legacy_adj = -15.0 if is_legacy else 0.0
      is_cs_alias = a_toks in query.callsign_tuples

      def _consider(
        cand_score: float,
        reason: str,
        *,
        strong: bool,
        legacy_flag: bool = is_legacy,
        cs_flag: bool = is_cs_alias,
      ) -> None:
        nonlocal \
          best_score, \
          best_reason, \
          used_legacy, \
          is_strong, \
          matched_cs_alias
        if cand_score > best_score:
          best_score = cand_score
          best_reason = reason
          used_legacy = legacy_flag
          is_strong = strong
          matched_cs_alias = cs_flag

      for candidate_core in cand_cores:
        c_spaceless = "".join(t for t in candidate_core if t != "&")

        # Tier 1: Exact and spaceless compound match
        if candidate_core == a_toks:
          _consider(
            65.0 + spec_bonus + legacy_adj,
            f"exact_alias:{alias_raw}",
            strong=True,
          )
          continue
        if len(a_spaceless) >= 3 and a_spaceless == c_spaceless:
          _consider(
            63.5 + spec_bonus + legacy_adj,
            f"compound_alias:{alias_raw}",
            strong=True,
          )
          continue

        # Tier 2: Single-char wrapper, symmetric brand stem, & phrase match
        if len(a_toks) == 1 and len(a_toks[0]) == 1:
          extra_1ch = set(candidate_core) - {a_toks[0]}
          if (
            a_toks[0] in candidate_core
            and 1 <= len(extra_1ch) <= 2
            and extra_1ch <= BROADCAST_WRAPPER_TOKENS
          ):
            _consider(
              57.0 + spec_bonus - 1.5 * len(extra_1ch) + legacy_adj,
              f"wrapper_alias:{alias_raw}",
              strong=False,
            )
          continue

        stems = self._extract_brand_stems(
          a_toks,
          candidate_core,
          allowed_extra=allowed_extra,
          effective_spinoff_tokens=effective_spinoff_tokens,
          is_ota_cs=query.is_ota_cs,
        )
        if stems is not None:
          a_brand, c_brand, rare_intl_ok = stems
          a_joined = "".join(a_brand)
          if a_brand == c_brand or (
            len(a_joined) >= 3 and a_joined == "".join(c_brand)
          ):
            diff_cnt = len(set(a_toks) ^ set(candidate_core))
            base = 57.0 if rare_intl_ok else 60.0
            _consider(
              base
              + spec_bonus
              - (2.0 if rare_intl_ok else 1.5) * diff_cnt
              + legacy_adj,
              f"phrase_alias:{alias_raw}",
              strong=not rare_intl_ok,
            )
            continue

        if _contains_token_sequence(candidate_core, a_toks):
          alias_set = set(a_toks)
          extra_tokens = [t for t in candidate_core if t not in alias_set]
          if any(t in effective_spinoff_tokens for t in extra_tokens):
            continue
          unknown_extras = [t for t in extra_tokens if t not in allowed_extra]
          if unknown_extras:
            if (
              query.is_ota_cs
              and a_toks in {(query.cs_root,), (query.callsign_tok,)}
              and not has_direct_callsign
            ) or (
              len(a_toks) == 1
              and candidate_core[0] != a_toks[0]
              and candidate_core[0]
              not in (allowed_extra | BROADCAST_WRAPPER_TOKENS)
            ):
              continue
            sc = (
              (36.0 if len(a_toks) == 1 else 48.0)
              + spec_bonus
              - (8.0 if len(a_toks) == 1 else 6.0) * len(unknown_extras)
            )
            strong_hit = False
          else:
            sc = 60.0 + spec_bonus - 1.5 * len(extra_tokens)
            strong_hit = True
          _consider(
            sc + legacy_adj, f"phrase_alias:{alias_raw}", strong=strong_hit
          )
          continue

        # Tier 3: Brand-stem typo fallback (`SequenceMatcher`)
        if stems is not None:
          edit_sim = _brand_typo_similarity(stems[0], stems[1])
          if (
            rank_idx > 0
            and len(a_toks) == 1
            and alias_raw.isupper()
            and len(a_toks[0]) >= 4
            and edit_sim < 0.95
          ):
            edit_sim = 0.0
          if edit_sim >= 0.85:
            _consider(
              45.0
              + 17.0 * ((edit_sim - 0.85) / 0.15)
              + spec_bonus * 0.75
              + legacy_adj,
              f"edit_alias:{alias_raw}({edit_sim:.2f})",
              strong=edit_sim >= 0.90,
            )
            continue

        # Tier 4: EPG-confirmed acronym reduction (`BNN Bloomberg` -> `CA: BNN`)
        if (
          len(candidate_core) == 1
          and len(candidate_core[0]) >= 3
          and candidate_core[0] not in allowed_extra
          and prep.epg_compact
          and len(self._token_index.get(candidate_core[0], ()))
          <= max(3, len(self._prepared) // 200)
        ):
          cand_set = set(candidate_core)
          alias_set = set(a_toks)
          if cand_set < alias_set:
            a_nums = {t for t in alias_set if DECADE_OR_NUM_RE.match(t)}
            c_nums = {t for t in cand_set if DECADE_OR_NUM_RE.match(t)}
            dropped_sp = (alias_set - cand_set) & SPINOFF_MODIFIER_TOKENS
            rare_intl = dropped_sp <= {
              "international"
            } and self._is_rare_specialty_brand(
              a_toks, candidate_core, allowed_extra
            )
            if a_nums == c_nums and (not dropped_sp or rare_intl):
              missing = (alias_set - cand_set) - allowed_extra
              if missing and all(
                len(tok) >= 3 and tok in prep.epg_compact for tok in missing
              ):
                _consider(
                  56.0 + spec_bonus * 0.75 + legacy_adj,
                  f"epg_acronym_alias:{alias_raw}",
                  strong=False,
                )

    return best_score, best_reason, used_legacy, is_strong, matched_cs_alias

  @staticmethod
  def _score_regional_and_language_alignment(
    *,
    query: _ChannelQuery,
    prep: _PreparedStream,
    has_direct_callsign: bool,
  ) -> tuple[float, list[str]]:
    """Score metro, region, timezone, and language alignment."""
    delta = 0.0
    notes: list[str] = []
    channel = query.channel
    target_regions = query.target_regions

    target_metros = {m for m in _ALL_METRO_KEYS if m in target_regions}
    stream_metros = {m for m in _ALL_METRO_KEYS if m in prep.regions}
    alias_mentions_metro = bool(stream_metros & query.alias_raw_toks) or (
      "quebeccity" in stream_metros and "quebec city" in query.alias_text_low
    )
    if query.is_local:
      for metro in target_metros & stream_metros:
        delta += 24.0
        notes.append(f"region:{metro}")
      if (
        not has_direct_callsign
        and stream_metros
        and not (target_metros & stream_metros)
        and not alias_mentions_metro
      ):
        delta -= 45.0
        notes.append("penalty:wrong_metro")
    elif (set(prep.core_tokens) & METRO_CITY_TOKENS) - query.alias_raw_toks:
      delta -= 12.0
      notes.append("penalty:unexpected_metro_feed")

    for sub in _ALL_SUBREGION_KEYS:
      if sub in target_regions and sub in prep.regions:
        if sub == "qc" and not (
          channel.language == "fr"
          or "quebec" in query.alias_text_low
          or "qc" in query.alias_raw_toks
        ):
          continue
        delta += 16.0
        notes.append(f"region:{sub}")
    if "ca" in target_regions and "ca" in prep.regions:
      delta += (
        12.0
        if channel.regions and channel.regions[0] in CANADA_PRIMARY_REGIONS
        else 6.0
      )
      notes.append("region:ca")
    elif "us" in target_regions and "us" in prep.regions:
      delta += (
        12.0
        if channel.regions and channel.regions[0] in US_PRIMARY_REGIONS
        else 5.0
      )
      notes.append("region:us")
    elif "uk" in target_regions and "uk" in prep.regions:
      delta += 8.0
      notes.append("region:uk")

    if "foreign" in prep.prefix_regions:
      delta -= 45.0
      notes.append("penalty:foreign_region")
    elif "uk" in prep.prefix_regions and "uk" not in target_regions:
      delta -= 40.0
      notes.append("penalty:uk_feed")
    elif (
      "fr" in prep.prefix_regions
      and "fr" not in target_regions
      and "qc" not in prep.regions
      and "ca" not in prep.regions
    ):
      delta -= 40.0
      notes.append("penalty:france_feed")
    elif (
      "us" in prep.prefix_regions
      and "us" not in target_regions
      and "ca" not in prep.regions
    ):
      delta -= 18.0
      notes.append("penalty:us_feed_for_ca_only")
    elif (
      "ca" in prep.prefix_regions
      and "ca" not in target_regions
      and "us" not in prep.regions
    ):
      delta -= 18.0
      notes.append("penalty:ca_feed_for_us_only")

    if query.prefers_west:
      if {"west", "pacific"} & prep.full_tokens:
        delta += 8.0
        notes.append("tz:west")
      if {"east", "est", "eastern"} & prep.full_tokens and not any(
        w in query.alias_text_low for w in ("east", "eastern")
      ):
        delta -= 12.0
        notes.append("penalty:east_feed")
    else:
      if {"east", "est", "eastern"} & prep.full_tokens:
        delta += 5.0
        notes.append("tz:east")
      if {"west", "pacific"} & prep.full_tokens:
        delta -= 22.0
        notes.append("penalty:west_feed")

    if prep.is_timeshift:
      delta -= 18.0
      notes.append("penalty:timeshift")

    if rule := _LANG_RULES.get(channel.language):
      pos_toks, pos_pts, neg_toks = rule
      if pos_toks & prep.full_tokens:
        delta += pos_pts
        notes.append(f"lang:{channel.language}")
      elif neg_toks & prep.full_tokens:
        delta -= 26.0

    return delta, notes

  def _score_candidate(
    self, *, query: _ChannelQuery, prep: _PreparedStream
  ) -> MatchCandidate | None:
    channel = query.channel
    allowed_extra = set(query.base_allowed_extra)
    has_brand_in_stream = any(
      len(t) >= 2 and not t.isdigit() and t in prep.full_tokens
      for t in query.station_brand_tokens
    )
    cs_root = query.cs_root
    cs_tok = query.callsign_tok

    # Prevent OTA diginets (WWJ-DT2) from claiming parent root EPG (WWJ.us).
    has_epg_callsign = bool(
      cs_root
      and len(cs_root) >= 3
      and prep.epg_compact in {cs_tok, cs_root}
      and (
        not query.is_ota_diginet
        or (cs_tok != cs_root and prep.epg_compact == cs_tok)
        or has_brand_in_stream
      )
    )
    raw_cs_hit = bool(
      cs_tok
      and len(cs_tok) >= 3
      and (
        cs_tok in prep.full_tokens
        or (
          len(query.cs_split) >= 2
          and _contains_token_sequence(prep.core_tokens, query.cs_split)
        )
        or (
          (not query.is_ota_diginet or has_brand_in_stream)
          and cs_root
          and len(cs_root) >= 3
          and cs_root in prep.full_tokens
        )
      )
    )
    stripped_core = tuple(
      t
      for t in prep.core_tokens
      if t not in allowed_extra
      and t not in METRO_CITY_TOKENS
      and not (t.isdigit() and 1 <= int(t) <= 69)
    )
    is_sole_cs_core = bool(
      cs_root
      and (
        (
          not query.is_ota_diginet
          and (
            prep.core_tokens == (cs_root,)
            or prep.trimmed_core_tokens == (cs_root,)
          )
        )
        or (cs_tok and prep.core_tokens == (cs_tok,))
        or (
          not query.is_ota_diginet
          and query.is_ota_cs
          and stripped_core == (cs_root,)
        )
      )
    )
    has_direct_cs = has_epg_callsign or (
      raw_cs_hit
      and (not query.is_ota_cs or is_sole_cs_core or has_brand_in_stream)
    )
    has_ota_tail_brand = bool(
      query.cs_tail
      and query.cs_tail in prep.full_tokens
      and has_brand_in_stream
    )
    allow_cs_only = bool(
      has_epg_callsign
      or is_sole_cs_core
      or (
        not query.is_ota_diginet
        and query.is_ota_cs
        and (raw_cs_hit or has_ota_tail_brand)
        and has_brand_in_stream
      )
    )

    # Treat callsign tokens as benign extras only when brand tokens also match.
    if has_brand_in_stream:
      if cs_tok and has_direct_cs:
        allowed_extra.add(cs_tok)
        allowed_extra.update(
          ct for ct in query.cs_split if len(ct) >= 2 or ct.isdigit()
        )
      if cs_root and has_direct_cs and not query.is_ota_diginet:
        allowed_extra.add(cs_root)
      if has_ota_tail_brand and query.cs_tail:
        allowed_extra.add(query.cs_tail)
    effective_spinoffs = SPINOFF_MODIFIER_TOKENS - allowed_extra

    raw_cores = (
      (prep.core_tokens,)
      if prep.trimmed_core_tokens == prep.core_tokens
      else (prep.core_tokens, prep.trimmed_core_tokens)
    )
    cand_cores = (
      tuple(
        tuple(t for t in c if not (t.isdigit() and 1 <= int(t) <= 69)) or c
        for c in raw_cores
      )
      if (query.is_ota_cs and (has_direct_cs or has_ota_tail_brand))
      else raw_cores
    )

    best_alias_score, best_alias_reason, used_legacy, is_strong, matched_cs = (
      self._score_alias_identity(
        query=query,
        prep=prep,
        cand_cores=cand_cores,
        allowed_extra=allowed_extra,
        effective_spinoff_tokens=effective_spinoffs,
        has_direct_callsign=has_direct_cs,
      )
    )

    score = 0.0
    reasons: list[str] = []
    if best_alias_score > 0:
      score += best_alias_score
      reasons.append(best_alias_reason)
      if used_legacy:
        reasons.append("legacy_alias")

    has_native_epg = False
    if (
      prep.epg_id_lower
      and (best_alias_score > 0 or has_direct_cs or has_ota_tail_brand)
      and _epg_tld_matches_target(
        prep.epg_id_lower,
        query.target_regions,
        channel_language=channel.language,
      )
      and (
        has_epg_callsign
        or _is_plausible_native_epg(
          prep.epg_id_lower,
          tvg_id_lower=query.tvg_id_lower,
          callsign_tok=cs_tok,
          alias_specs=query.alias_specs,
          epg_compact=prep.epg_compact,
          tvg_compact=query.tvg_compact,
        )
      )
    ):
      has_native_epg = True
      has_exact_id = bool(
        (query.tvg_id_lower and prep.epg_id_lower == query.tvg_id_lower)
        or (
          cs_root
          and len(cs_root) >= 3
          and prep.epg_compact in {cs_tok, cs_root}
        )
      )
      lang_rule = _LANG_RULES.get(channel.language)
      has_lang_conflict = bool(
        lang_rule
        and channel.language in {"en", "fr"}
        and (lang_rule[2] & prep.full_tokens)
      )
      if used_legacy and not has_exact_id:
        score += 12.0
        reasons.append(f"native_epg_legacy:{prep.stream.epg_channel_id}")
      elif has_lang_conflict:
        score += 12.0
        reasons.append(f"native_epg_lang_conflict:{prep.stream.epg_channel_id}")
      elif has_exact_id:
        score += 32.0
        reasons.append(f"native_epg_exact:{prep.stream.epg_channel_id}")
      else:
        score += 22.0
        reasons.append(f"native_epg:{prep.stream.epg_channel_id}")

    if (has_direct_cs or has_ota_tail_brand) and (
      best_alias_score > 0 or allow_cs_only
    ):
      if best_alias_score == 0:
        score += 56.0
      elif not matched_cs or has_epg_callsign or has_brand_in_stream:
        score += 18.0
      reasons.append(f"callsign:{channel.callsign}")

    if score < 40.0:
      return None

    reg_delta, reg_notes = self._score_regional_and_language_alignment(
      query=query,
      prep=prep,
      has_direct_callsign=has_direct_cs or has_ota_tail_brand,
    )
    score += reg_delta + prep.quality_score
    reasons.extend(reg_notes)
    reasons.extend(prep.quality_notes)

    if score < self.min_score:
      return None

    cand_core_set = frozenset(prep.core_tokens)
    cand_joined = "".join(t for t in prep.core_tokens if t not in {"+", "&"})
    primary_overlap = not query.primary_claim_tokens or (
      bool(query.primary_claim_tokens & cand_core_set)
      or any(
        len(t) >= 4 and t in cand_joined for t in query.primary_claim_tokens
      )
    )
    return MatchCandidate(
      stream=prep.stream,
      score=round(score, 2),
      reasons=reasons,
      quality_tier=prep.quality_tier,
      has_native_epg=has_native_epg,
      is_rebrand=used_legacy,
      is_high_confidence=bool(
        score >= 76.0
        and not prep.has_foreign_prefix
        and is_strong
        and primary_overlap
      ),
    )

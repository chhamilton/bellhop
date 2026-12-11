"""Shared immutable data structures, normalizers, and diagnostics models."""

from __future__ import annotations

import enum
import itertools
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
  from bellhop.pipeline.matching.taxonomy import IptvOrgTaxonomy

MATCHER_ALGO_VERSION = 1

DiagnosticKind = Literal["zero_hit", "over_match"]

FAST_NETWORKS: frozenset[str] = frozenset(
  {
    "pluto tv",
    "plex",
    "samsung tv plus",
    "xumo",
    "roku",
    "the roku channel",
    "tubi",
    "freevee",
    "amazon freevee",
    "sling",
    "sling freestream",
    "filmrise",
    "vevo",
    "stingray",
    "cbs news",
    "local now",
    "allen media group",
  }
)

FAST_URL_DOMAINS: tuple[str, ...] = (
  "pluto.tv",
  "plex.tv",
  "tubitv.com",
  "therokuchannel",
  "xumo.tv",
  "filmrise.com",
  "stingray.com",
  "vevo.com",
  "samsungtvplus",
)

ISO_639_1_TO_3: dict[str, str] = {
  "ar": "ara",
  "de": "deu",
  "en": "eng",
  "es": "spa",
  "fr": "fra",
  "hi": "hin",
  "it": "ita",
  "ja": "jpn",
  "ko": "kor",
  "nl": "nld",
  "pl": "pol",
  "pt": "por",
  "ru": "rus",
  "ur": "urd",
  "zh": "zho",
}

NON_CALLSIGN_WORDS: frozenset[str] = frozenset(
  {
    "KIDS",
    "KING",
    "KINO",
    "KICK",
    "KISS",
    "KITE",
    "WEST",
    "WILD",
    "WINE",
    "WIFI",
    "WIDE",
    "WORK",
    "WORD",
    "WIRE",
    "WAVE",
    "WAIT",
    "WAKE",
    "WALK",
    "WALL",
    "WANT",
    "WARD",
    "WARM",
    "WARN",
    "WASH",
    "WARS",
    "WEAR",
    "WEEK",
    "WELL",
    "WERE",
    "WHAT",
    "WHEN",
    "WHICH",
    "WHOM",
    "WILL",
    "WIND",
    "WING",
    "WINS",
    "WISH",
    "WITH",
    "WOLF",
    "WOOD",
    "WOOL",
    "WORLD",
    "CLUB",
    "CHEF",
    "CINE",
    "CITY",
    "CAFE",
    "CFMT",
  }
)

ALWAYS_NON_CALLSIGN_WORDS: frozenset[str] = frozenset(
  {
    "WEST",
    "KIDS",
    "WILD",
    "WINE",
    "WIFI",
    "WIDE",
    "WORK",
    "WORD",
    "WIRE",
    "WORLD",
    "CITY",
    "CLUB",
    "CHEF",
    "CINE",
    "CAFE",
  }
)

ALNUM_STRIP_RE = re.compile(r"[^A-Z0-9]+")
CALLSIGN_SUFFIX_RE = re.compile(r"(?:DT\d*|TV|CD|LP|LD|HD|SD)$")


def callsign_keys(
  raw: str,
  *,
  min_norm_len: int = 1,
  min_stem_len: int = 4,
) -> list[str]:
  """Return normalized callsign key and stripped station stem when valid."""
  norm = ALNUM_STRIP_RE.sub("", raw.upper())
  if len(norm) < min_norm_len:
    return []
  keys = [norm]
  stem = CALLSIGN_SUFFIX_RE.sub("", norm)
  if len(stem) >= min_stem_len and stem != norm:
    keys.append(stem)
  return keys


def exact_norm(text: str) -> str:
  """Normalize NFC unicode and whitespace while preserving accents & script."""
  nfc = unicodedata.normalize("NFC", text).casefold()
  return " ".join(nfc.split())


def folded_norm(text: str) -> str:
  """Fold accents, normalize '&' and punctuation to single spaces."""
  nfkd = unicodedata.normalize("NFKD", text)
  stripped = "".join(ch for ch in nfkd if unicodedata.category(ch) != "Mn")
  lowered = stripped.casefold()
  lowered = lowered.replace("&", " and ")
  lowered = re.sub(r"(?<=\S)\+|\+(?!\s*\d)", " plus ", lowered)
  lowered = re.sub(r"[-'’“”\".,/:;()\[\]|!¡?]+", " ", lowered)
  return " ".join(lowered.split())


def compact_norm(text: str) -> str:
  """Reduce folded text to Unicode alphanumeric characters plus '+'."""
  folded = folded_norm(text)
  return "".join(ch for ch in folded if ch.isalnum() or ch == "+")


@dataclass(frozen=True, slots=True)
class CityInfo:
  """City metadata loaded from `iptv-org` `cities.json`."""

  code: str
  country: str
  subdivision: str
  name: str


@dataclass(frozen=True, slots=True)
class FeedInfo:
  """Feed metadata loaded from `iptv-org` `feeds.json`."""

  channel: str
  id: str
  name: str
  alt_names: tuple[str, ...]
  is_main: bool
  broadcast_area: tuple[str, ...]
  languages: tuple[str, ...]
  format_tag: str


@dataclass(frozen=True, slots=True)
class ChannelInfo:
  """Channel metadata loaded from `iptv-org` `channels.json`."""

  id: str
  name: str
  alt_names: tuple[str, ...]
  country: str
  categories: tuple[str, ...]
  closed: str | None
  replaced_by: str | None


@dataclass(frozen=True, slots=True)
class LogoInfo:
  """Logo metadata loaded from `iptv-org` `logos.json`."""

  channel: str
  feed: str | None
  in_use: bool
  tags: tuple[str, ...]
  width: int
  height: int
  fmt: str
  url: str


@dataclass(frozen=True, slots=True)
class BindingHint:
  """Pure conjunctive tag predicate: every non-None field must match."""

  country: str | None = None
  region: str | None = None
  subdivision: str | None = None
  lang: str | None = None
  fast: bool | None = None

  def is_empty(self) -> bool:
    return (
      self.country is None
      and self.region is None
      and self.subdivision is None
      and self.lang is None
      and self.fast is None
    )

  def geo_key(self) -> tuple[str | None, str | None, str | None]:
    return (self.country, self.region, self.subdivision)

  def matches_feed(
    self,
    ch: ChannelInfo,
    feed: FeedInfo,
    tax: IptvOrgTaxonomy,
    *,
    feed_is_fast: dict[tuple[str, str], bool] | None = None,
  ) -> bool:
    """Return True iff every non-None tag matches `(ch, feed)`."""
    if (
      self.fast is not None
      and feed_is_fast is not None
      and feed_is_fast.get((ch.id, feed.id), False) != self.fast
    ):
      return False

    if self.lang is not None and self.lang not in feed.languages:
      return False

    if self.country is not None:
      c_code = self.country
      country_ok = ch.country == c_code
      if not country_ok:
        for ba in feed.broadcast_area:
          if ba == f"c/{c_code}" or ba.startswith(f"s/{c_code}-"):
            country_ok = True
            break
          if ba.startswith("ct/") and tax.city_country.get(ba[3:]) == c_code:
            country_ok = True
            break
      if not country_ok:
        return False

    if self.region is not None:
      r_code = self.region
      r_countries = tax.region_countries[r_code]
      region_ok = ch.country in r_countries
      if not region_ok:
        for ba in feed.broadcast_area:
          if ba == f"r/{r_code}":
            region_ok = True
            break
          if ba.startswith("r/"):
            sub_r = tax.region_countries.get(ba[2:].upper())
            if sub_r and sub_r.issubset(r_countries):
              region_ok = True
              break
          elif ba.startswith("c/"):
            if ba[2:].upper() in r_countries:
              region_ok = True
              break
          elif ba.startswith("s/"):
            s_cc = (
              tax.subdivision_country.get(ba[2:].upper())
              or ba[2:].split("-")[0].upper()
            )
            if s_cc in r_countries:
              region_ok = True
              break
          elif (
            ba.startswith("ct/") and tax.city_country.get(ba[3:]) in r_countries
          ):
            region_ok = True
            break
      if not region_ok:
        return False

    if self.subdivision is not None:
      s_code = self.subdivision
      sub_ok = False
      for ba in feed.broadcast_area:
        if ba == f"s/{s_code}":
          sub_ok = True
          break
        if ba.startswith("ct/") and tax.city_subdivision.get(ba[3:]) == s_code:
          sub_ok = True
          break
      if not sub_ok:
        return False

    return True


def merge_hints(
  a: BindingHint,
  b: BindingHint,
  tax: IptvOrgTaxonomy,
) -> BindingHint | None:
  """Merge two `BindingHint`s conjunctively, returning None on conflicts."""
  country = a.country if a.country is not None else b.country
  if a.country is not None and b.country is not None and a.country != b.country:
    return None

  region = a.region if a.region is not None else b.region
  if a.region is not None and b.region is not None and a.region != b.region:
    return None

  subdivision = a.subdivision if a.subdivision is not None else b.subdivision
  if (
    a.subdivision is not None
    and b.subdivision is not None
    and a.subdivision != b.subdivision
  ):
    return None

  lang = a.lang if a.lang is not None else b.lang
  if a.lang is not None and b.lang is not None and a.lang != b.lang:
    return None

  fast = a.fast if a.fast is not None else b.fast
  if a.fast is not None and b.fast is not None and a.fast != b.fast:
    return None

  if (
    country
    and region
    and country not in tax.region_countries.get(region, frozenset())
  ):
    return None
  if country and subdivision:
    sub_cc = tax.subdivision_country.get(subdivision)
    if sub_cc and sub_cc != country:
      return None

  return BindingHint(
    country=country,
    region=region,
    subdivision=subdivision,
    lang=lang,
    fast=fast,
  )


def compile_preference_groups(
  groups: list[tuple[BindingHint, ...]],
  tax: IptvOrgTaxonomy,
) -> tuple[BindingHint, ...]:
  """Compile ordered hint groups into conjunctive tiers."""
  if not groups:
    return (BindingHint(),)
  if len(groups) == 1:
    seen_one: set[BindingHint] = set()
    out_one: list[BindingHint] = []
    for h in groups[0]:
      if h not in seen_one:
        seen_one.add(h)
        out_one.append(h)
    return tuple(out_one)

  k = len(groups)
  seen: set[BindingHint] = set()
  out: list[BindingHint] = []
  for size in range(k, 0, -1):
    for idxs in itertools.combinations(range(k), size):
      cur = [BindingHint()]
      for gi in idxs:
        nxt: list[BindingHint] = []
        for acc in cur:
          for h in groups[gi]:
            merged = merge_hints(acc, h, tax)
            if merged is not None:
              nxt.append(merged)
        cur = nxt
        if not cur:
          break
      for h in cur:
        if h not in seen:
          seen.add(h)
          out.append(h)
  return tuple(out) or (BindingHint(),)


@dataclass(frozen=True, slots=True)
class MatchQuery:
  """Source-agnostic structured input evaluated by `ThreeBandMatcher`."""

  category_name: str
  stream_name: str
  is_separator: bool
  dropped: bool
  rule_id: str | None
  matched_rules: tuple[str, ...]
  raw_title: str
  fallback_titles: tuple[str, ...]
  preferences: tuple[BindingHint, ...]
  primary_country: str | None
  primary_region: str | None
  primary_has_lang: bool
  ota_affiliates: bool
  location_hints: tuple[str, ...]
  subdivision_hint: str | None
  timeshift: str | None
  direction_tags: tuple[str, ...]
  tech_tags: tuple[str, ...]
  source_id: str | None = None
  affiliate_channel_id: str | None = None
  callsign_hints: tuple[str, ...] = ()
  default_direction: str | None = None
  callsign_fallbacks: tuple[str, ...] = ()


ParsedStream = MatchQuery


@dataclass(frozen=True, slots=True)
class MatchResult:
  """Prediction returned by `ThreeBandMatcher`."""

  status: str  # "matched" | "unmatched" | "missing_affiliate_feed"
  channel_id: str | None = None
  feed_id: str | None = None
  band: str | None = None
  step: str | None = None
  tier_index: int | None = None
  is_closed: bool = False
  candidate_channel_id: str | None = None
  detail: str = ""


class ChannelStatusGroup(str, enum.Enum):
  """Lifecycle status group controlling lookup precedence inside each tier."""

  ACTIVE = "active"
  REPLACED = "replaced"
  CLOSED = "closed"


@dataclass(frozen=True, slots=True)
class RuleDiagnostic:
  """Zero-hit or over-match warning emitted by preprocessor/override rules."""

  source: str
  rule_id: str
  kind: DiagnosticKind
  count: int
  limit: int | None = None
  sample_matches: tuple[str, ...] = ()
  message: str = ""

  def to_dict(self) -> dict[str, Any]:
    return {
      "source": self.source,
      "rule_id": self.rule_id,
      "kind": self.kind,
      "count": self.count,
      "limit": self.limit,
      "sample_matches": list(self.sample_matches),
      "message": self.message,
    }

  @classmethod
  def from_dict(cls, raw: dict[str, Any]) -> RuleDiagnostic:
    kind_raw = str(raw.get("kind") or "zero_hit")
    kind: DiagnosticKind = (
      "over_match" if kind_raw == "over_match" else "zero_hit"
    )
    lim_raw = raw.get("limit")
    return cls(
      source=str(raw.get("source") or ""),
      rule_id=str(raw.get("rule_id") or ""),
      kind=kind,
      count=int(raw.get("count") or 0),
      limit=int(lim_raw) if lim_raw is not None else None,
      sample_matches=tuple(str(x) for x in (raw.get("sample_matches") or ())),
      message=str(raw.get("message") or ""),
    )


@dataclass(slots=True)
class SideDiagnostics:
  """Persisted rule diagnostics and hit counts for one matching side."""

  warnings: tuple[RuleDiagnostic, ...] = ()
  rule_hit_counts: dict[str, int] = field(default_factory=dict)

  def to_dict(self) -> dict[str, Any]:
    return {
      "warnings": [w.to_dict() for w in self.warnings],
      "rule_hit_counts": dict(self.rule_hit_counts),
    }

  @classmethod
  def from_dict(cls, raw: dict[str, Any] | None) -> SideDiagnostics:
    if not raw:
      return cls()
    raw_warnings = raw.get("warnings") or []
    raw_hits = raw.get("rule_hit_counts") or {}
    return cls(
      warnings=tuple(
        RuleDiagnostic.from_dict(w) for w in raw_warnings if isinstance(w, dict)
      ),
      rule_hit_counts={str(k): int(v) for k, v in raw_hits.items()},
    )


class MatcherStrictError(ValueError):
  """Raised under `strict: true` when rule diagnostics report violations."""

  def __init__(self, diagnostics: Sequence[RuleDiagnostic]) -> None:
    self.diagnostics = tuple(diagnostics)
    summary = "; ".join(
      d.message or f"{d.source}:{d.rule_id} ({d.kind})"
      for d in self.diagnostics[:10]
    )
    extra = (
      f" (+{len(self.diagnostics) - 10} more)"
      if len(self.diagnostics) > 10
      else ""
    )
    super().__init__(
      f"Strict mode enabled; matcher rule diagnostics failed: {summary}{extra}"
    )

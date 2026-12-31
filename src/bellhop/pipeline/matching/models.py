"""Shared immutable data structures, normalizers, and diagnostics models."""

from __future__ import annotations

import enum
import itertools
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
  from bellhop.pipeline.matching.taxonomy import IptvOrgTaxonomy

MATCHER_ALGO_VERSION = 5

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
CALLSIGN_SUFFIX_RE = re.compile(r"(?:DT\d*|TV|CD|LP|LD|HD|SD|CAB)$")
_LEGACY_US_3LETTER_CALLSIGN_RE = re.compile(r"^[KW][A-Z]{2}$")
_FOLD_PLUS_RE = re.compile(r"(?<=\S)\+|\+(?!\s*\d)")
_FOLD_PUNCT_RE = re.compile(r"[-'’“”\".,/:;()\[\]|!¡?]+")
_EMPTY_BRACKETS_RE = re.compile(r"\(\s*\)|\[\s*\]")


def clean_empty_brackets(text: str) -> str:
  """Remove empty `()` / `[]` pairs and collapse whitespace."""
  return " ".join(_EMPTY_BRACKETS_RE.sub(" ", text).split()).strip()


def callsign_keys(
  raw: str,
  *,
  min_norm_len: int = 1,
  min_stem_len: int = 4,
  allow_us_3letter_stem: bool = False,
) -> list[str]:
  """Return normalized callsign key and stripped station stem when valid."""
  norm = ALNUM_STRIP_RE.sub("", raw.upper())
  if len(norm) < min_norm_len:
    return []
  keys = [norm]
  stem = CALLSIGN_SUFFIX_RE.sub("", norm)
  if stem != norm and (
    len(stem) >= min_stem_len
    or (
      allow_us_3letter_stem and bool(_LEGACY_US_3LETTER_CALLSIGN_RE.match(stem))
    )
  ):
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
  lowered = stripped.casefold().replace("&", " and ")
  lowered = _FOLD_PLUS_RE.sub(" plus ", lowered)
  lowered = _FOLD_PUNCT_RE.sub(" ", lowered)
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
class ChannelLocaleInfo:
  """Localized channel names loaded from `iptv-org` `channel_locales`."""

  channel: str
  locale: str
  name: str | None
  alt_names: tuple[str, ...]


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


def _ba_country(ba: str, tax: IptvOrgTaxonomy) -> str | None:
  """Resolve ISO-3166 alpha-2 country code from one `broadcast_area` token."""
  if "/" not in ba:
    return None
  kind, code = ba.split("/", 1)
  if kind == "c":
    return code.upper()
  if kind == "s":
    up = code.upper()
    return tax.subdivision_country.get(up) or (
      up.split("-", 1)[0] if "-" in up else None
    )
  if kind == "ct":
    return tax.city_country.get(code)
  return None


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
      if ch.country != c_code and not any(
        _ba_country(ba, tax) == c_code for ba in feed.broadcast_area
      ):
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
          elif _ba_country(ba, tax) in r_countries:
            region_ok = True
            break
      if not region_ok:
        return False

    if self.subdivision is not None:
      s_code = self.subdivision
      if not any(
        ba == f"s/{s_code}"
        or (ba.startswith("ct/") and tax.city_subdivision.get(ba[3:]) == s_code)
        for ba in feed.broadcast_area
      ):
        return False

    return True


def merge_hints(
  a: BindingHint,
  b: BindingHint,
  tax: IptvOrgTaxonomy,
) -> BindingHint | None:
  """Merge two `BindingHint`s conjunctively, returning None on conflicts."""
  vals: dict[str, Any] = {}
  for attr in ("country", "region", "subdivision", "lang", "fast"):
    av, bv = getattr(a, attr), getattr(b, attr)
    if av is not None and bv is not None and av != bv:
      return None
    vals[attr] = av if av is not None else bv

  country, region, subdivision = (
    vals["country"],
    vals["region"],
    vals["subdivision"],
  )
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

  return BindingHint(**vals)


def compile_preference_groups(
  groups: list[tuple[BindingHint, ...]],
  tax: IptvOrgTaxonomy,
) -> tuple[BindingHint, ...]:
  """Compile ordered hint groups into conjunctive tiers."""
  if not groups:
    return (BindingHint(),)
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
  raw_title: str = ""
  is_separator: bool = False
  dropped: bool = False
  fallback_titles: tuple[str, ...] = ()
  preferences: tuple[BindingHint, ...] = ()
  primary_country: str | None = None
  primary_region: str | None = None
  primary_has_lang: bool = False
  ota_affiliates: bool = True
  location_hints: tuple[str, ...] = ()
  subdivision_hint: str | None = None
  direction_tags: tuple[str, ...] = ()
  tech_tags: tuple[str, ...] = ()
  source_id: str | None = None
  affiliate_channel_id: str | None = None
  callsign_hints: tuple[str, ...] = ()
  default_direction: str | None = None
  callsign_fallbacks: tuple[str, ...] = ()
  allow_global_unambiguous: bool = False


@dataclass(frozen=True, slots=True)
class MatchResult:
  """Prediction returned by `ThreeBandMatcher`."""

  status: str  # "matched" | "unmatched" | "missing_affiliate_feed"
  channel_id: str | None = None
  feed_id: str | None = None
  band: str | None = None
  step: str | None = None
  is_fallback: bool = False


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
    out = asdict(self)
    out["sample_matches"] = list(self.sample_matches)
    return out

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

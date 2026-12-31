"""Language-agnostic article and media-noun stripping profiles."""

from __future__ import annotations

import collections
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bellhop.common.file_utils import hash_files_sha256
from bellhop.pipeline.matching._rules import load_yaml_mapping
from bellhop.pipeline.matching.models import (
  BindingHint,
  ChannelInfo,
  FeedInfo,
  folded_norm,
)
from bellhop.pipeline.matching.taxonomy import IptvOrgTaxonomy

_VALID_LANG_KEYS = frozenset(
  {
    "version",
    "language",
    "name",
    "default_countries",
    "default_regions",
    "leading_articles",
    "leading_media_nouns",
    "trailing_media_nouns",
  }
)


_BCP47_PREFIX_TO_ISO639_3: dict[str, str] = {
  "en": "eng",
  "fr": "fra",
  "es": "spa",
  "de": "deu",
  "pt": "por",
  "it": "ita",
  "nl": "nld",
  "ru": "rus",
  "uk": "ukr",
  "ar": "ara",
  "zh": "zho",
  "ja": "jpn",
  "ko": "kor",
  "pl": "pol",
  "tr": "tur",
  "el": "ell",
  "he": "heb",
  "vi": "vie",
  "hi": "hin",
  "pa": "pan",
  "fa": "fas",
  "ro": "ron",
  "ca": "cat",
}


def _has_ascii_latin(text: str) -> bool:
  return any(c.isascii() and c.isalpha() for c in text)


def default_languages_data_dir() -> Path:
  """Return the packaged YAML language-stripping config directory."""
  return Path(__file__).resolve().parents[2] / "data" / "languages"


def compute_languages_digest(languages_dir: Path | None = None) -> str:
  """Return deterministic SHA-256 digest across sorted `*.yaml` configs."""
  target_dir = (
    languages_dir if languages_dir is not None else default_languages_data_dir()
  )
  if not target_dir.is_dir():
    return "missing"
  return hash_files_sha256(
    sorted(target_dir.glob("*.yaml")),
    include_names=True,
    missing_digest="missing",
  )


def _compile_prefix_regex(
  terms: tuple[str, ...], *, allow_apostrophe: bool
) -> re.Pattern[str] | None:
  if not terms:
    return None
  parts: list[str] = []
  for term in sorted(terms, key=len, reverse=True):
    if allow_apostrophe and term.endswith(("'", "\u2019")):
      base = re.escape(term[:-1])
      parts.append(f"{base}['\\u2019]\\s*")
    else:
      parts.append(f"{re.escape(term)}\\s+")
  return re.compile(r"(?i)^(?:" + "|".join(parts) + r")")


def _compile_suffix_regex(terms: tuple[str, ...]) -> re.Pattern[str] | None:
  if not terms:
    return None
  parts = [re.escape(term) for term in sorted(terms, key=len, reverse=True)]
  return re.compile(r"(?i)\s+(?:" + "|".join(parts) + r")\s*$")


@dataclass(frozen=True, slots=True)
class LanguageStripProfile:
  """Compiled article & media-noun stripping profile for one language."""

  language: str
  name: str
  default_countries: frozenset[str]
  default_regions: frozenset[str]
  lead_article_re: re.Pattern[str] | None
  lead_media_re: re.Pattern[str] | None
  trail_media_re: re.Pattern[str] | None

  def iter_lead_strips(self, text: str) -> list[tuple[str, str]]:
    """Return `(kind, stripped)` variants produced by leading article/nouns."""
    stripped = text.strip()
    out: list[tuple[str, str]] = []
    no_art = (
      self.lead_article_re.sub("", stripped).strip()
      if self.lead_article_re is not None
      else stripped
    )
    if no_art != stripped and len(folded_norm(no_art)) >= 3:
      out.append(("lead_article", no_art))
    if self.lead_media_re is not None:
      bases = (stripped, no_art) if no_art != stripped else (stripped,)
      for base in bases:
        no_med = self.lead_media_re.sub("", base).strip()
        if no_med != base and len(folded_norm(no_med)) >= 3:
          out.append(("lead_media", no_med))
    return out

  def iter_trail_media_strips(
    self, text: str, *, max_iters: int = 2
  ) -> list[str]:
    """Return iterative trailing-media-noun stripped forms of `text`."""
    if self.trail_media_re is None:
      return []
    out: list[str] = []
    cur = text.strip()
    for _ in range(max_iters):
      nxt = self.trail_media_re.sub("", cur).strip()
      if nxt == cur or len(folded_norm(nxt)) < 3:
        break
      cur = nxt
      out.append(cur)
    return out

  def strip_variants(
    self, name: str, *, max_trail_iters: int = 2
  ) -> list[tuple[str, str]]:
    """Return ordered `(kind, variant)` stripped forms for Band 3 indexing."""
    stripped = name.strip()
    out: list[tuple[str, str]] = []
    seen: set[str] = {folded_norm(stripped)}
    lead_forms: list[str] = []

    def _emit(kind: str, val: str) -> None:
      fn = folded_norm(val)
      if fn not in seen:
        seen.add(fn)
        out.append((kind, val))

    for kind, val in self.iter_lead_strips(stripped):
      lead_forms.append(val)
      _emit(kind, val)

    for val in self.iter_trail_media_strips(
      stripped, max_iters=max_trail_iters
    ):
      _emit("trail_media", val)

    for lead_base in lead_forms:
      for val in self.iter_trail_media_strips(
        lead_base, max_iters=max_trail_iters
      ):
        _emit("both_lead_trail", val)

    return out

  def query_stripped_variants(
    self, title: str, kind: str, *, max_trail_iters: int = 2
  ) -> list[str]:
    """Return unique folded title forms for symmetric Band 3 probing."""
    stripped = title.strip()
    out: list[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
      fn = folded_norm(val)
      if len(fn) >= 3 and fn not in seen:
        seen.add(fn)
        out.append(fn)

    _add(stripped)
    for _, val in self.iter_lead_strips(stripped):
      _add(val)
    if kind == "trail_media":
      for val in self.iter_trail_media_strips(
        stripped, max_iters=max_trail_iters
      ):
        _add(val)
    return out


class LanguageStripRegistry:
  """Loader & taxonomy-validated registry of per-language strip files."""

  def __init__(self, profiles: dict[str, LanguageStripProfile]) -> None:
    self.profiles: dict[str, LanguageStripProfile] = dict(profiles)
    by_country: dict[str, list[str]] = collections.defaultdict(list)
    by_region: dict[str, list[str]] = collections.defaultdict(list)
    for lang_code in sorted(
      profiles, key=lambda c: (0 if c == "eng" else 1, c)
    ):
      prof = profiles[lang_code]
      for cc in sorted(prof.default_countries):
        by_country[cc].append(lang_code)
      for rc in sorted(prof.default_regions):
        by_region[rc].append(lang_code)
    self._by_country: dict[str, tuple[str, ...]] = {
      k: tuple(v) for k, v in by_country.items()
    }
    self._by_region: dict[str, tuple[str, ...]] = {
      k: tuple(v) for k, v in by_region.items()
    }

  @classmethod
  def from_dir(
    cls,
    languages_dir: Path,
    tax: IptvOrgTaxonomy,
  ) -> LanguageStripRegistry:
    """Discover and validate `<iso639_3>.yaml` language strip files."""
    if not languages_dir.is_dir():
      raise FileNotFoundError(
        f"Languages strip config directory not found: {languages_dir}"
      )
    yaml_files = sorted(languages_dir.glob("*.yaml"))
    if not yaml_files:
      raise FileNotFoundError(
        f"No *.yaml language strip files found in {languages_dir}"
      )

    def _str_list(doc: dict[str, Any], key: str, path: Path) -> tuple[str, ...]:
      raw = doc.get(key, [])
      if not isinstance(raw, list) or not all(
        isinstance(x, str) and bool(x.strip()) for x in raw
      ):
        raise ValueError(f"{path}: `{key}` must be a list of non-empty strings")
      return tuple(x.strip() for x in raw)

    profiles: dict[str, LanguageStripProfile] = {}
    for yf in yaml_files:
      raw_doc = load_yaml_mapping(yf, valid_top_keys=_VALID_LANG_KEYS)

      lang_raw = raw_doc.get("language")
      if not isinstance(lang_raw, str) or not lang_raw.strip():
        raise ValueError(f"{yf}: missing non-empty `language`")
      lang_code = tax.resolve_lang(lang_raw.strip())
      if lang_raw.strip() != yf.stem or lang_code != yf.stem:
        raise ValueError(
          f"{yf}: `language` {lang_raw!r} must match filename stem {yf.stem!r} "
          f"and canonical ISO-639-3 code {lang_code!r}"
        )

      name_raw = str(
        raw_doc.get("name") or tax.language_names.get(lang_code, lang_code)
      ).strip()
      countries = frozenset(
        tax.resolve_country(c)
        for c in _str_list(raw_doc, "default_countries", yf)
      )
      regions = frozenset(
        tax.resolve_region(r) for r in _str_list(raw_doc, "default_regions", yf)
      )
      lead_articles = _str_list(raw_doc, "leading_articles", yf)
      lead_media = _str_list(raw_doc, "leading_media_nouns", yf)
      trail_media = _str_list(raw_doc, "trailing_media_nouns", yf)

      profiles[lang_code] = LanguageStripProfile(
        language=lang_code,
        name=name_raw,
        default_countries=countries,
        default_regions=regions,
        lead_article_re=_compile_prefix_regex(
          lead_articles, allow_apostrophe=True
        ),
        lead_media_re=_compile_prefix_regex(lead_media, allow_apostrophe=False),
        trail_media_re=_compile_suffix_regex(trail_media),
      )
    return cls(profiles)

  def active_languages_for_tier(self, tier: BindingHint) -> tuple[str, ...]:
    """Return configured strip-profile language codes matching `tier`."""
    if tier.lang is not None:
      return (tier.lang,) if tier.lang in self.profiles else ()
    if tier.country is not None:
      return self._by_country.get(tier.country, ())
    if tier.region is not None:
      return self._by_region.get(tier.region, ())
    return ("eng",) if "eng" in self.profiles else ()

  def channel_languages(
    self,
    ch: ChannelInfo,
    feeds: list[FeedInfo],
  ) -> tuple[str, ...]:
    """Return strip-profile languages associated with an `iptv-org` channel."""
    langs: set[str] = set()
    for f in feeds:
      for lg in f.languages:
        if lg in self.profiles:
          langs.add(lg)
    if langs:
      return tuple(sorted(langs, key=lambda c: (0 if c == "eng" else 1, c)))
    return self._by_country.get(ch.country, ())

  def resolve_languages_for_tier(
    self,
    tier: BindingHint,
    sample_title: str = "",
  ) -> tuple[tuple[str, ...], bool]:
    """Return `(languages, is_latin_fallback)` for `tier`."""
    direct = self.active_languages_for_tier(tier)
    if direct:
      return (direct, False)
    if "eng" in self.profiles and _has_ascii_latin(sample_title):
      return (("eng",), True)
    return ((), False)

  def resolve_channel_languages(
    self,
    ch: ChannelInfo,
    feeds: list[FeedInfo],
  ) -> tuple[tuple[str, ...], bool]:
    """Return `(languages, is_latin_fallback)` for an `iptv-org` channel."""
    direct = self.channel_languages(ch, feeds)
    if direct:
      return (direct, False)
    if "eng" in self.profiles and any(
      _has_ascii_latin(nm) for nm in (ch.name, *ch.alt_names)
    ):
      return (("eng",), True)
    return ((), False)

  def resolve_locale_language(self, locale: str) -> str | None:
    """Return configured strip-profile language matching a BCP-47 locale."""
    subtag = locale.strip().replace("_", "-").split("-", 1)[0].lower()
    if not subtag:
      return None
    mapped = _BCP47_PREFIX_TO_ISO639_3.get(subtag)
    if mapped is None and len(subtag) == 3:
      mapped = subtag
    return mapped if (mapped is not None and mapped in self.profiles) else None

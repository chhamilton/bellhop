"""Declarative YAML-backed single-pass stream playlist preprocessor."""

from __future__ import annotations

import collections
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from bellhop.pipeline.matching.models import (
  BindingHint,
  ParsedStream,
  RuleDiagnostic,
  SideDiagnostics,
  compile_preference_groups,
)
from bellhop.pipeline.matching.taxonomy import IptvOrgTaxonomy

_VALID_STRIP_MODES = frozenset({"always", "optional", "never"})
_VALID_HINT_KEYS = frozenset(
  {"country", "region", "subdivision", "lang", "fast"}
)
_VALID_TOP_KEYS = frozenset({"name", "version", "rules"})
_VALID_RULE_KEYS = frozenset(
  {
    "id",
    "category_regex",
    "category_not_regex",
    "title_regex",
    "if_no_preferences",
    "drop",
    "stop",
    "strip",
    "tech_tag",
    "subdivision_country",
    "flags",
    "preferences",
    "max_matches",
    "note",
  }
)


@dataclass(frozen=True, slots=True)
class PreprocessorRule:
  """Compiled single-pass top-down stream preprocessing directive."""

  rule_id: str
  category_regex: re.Pattern[str] | None
  category_not_regex: re.Pattern[str] | None
  title_regex: re.Pattern[str] | None
  if_no_preferences: bool
  drop: bool
  stop: bool
  strip: str
  tech_tag: bool | str
  subdivision_country: str | None
  flags: dict[str, bool]
  preferences: tuple[BindingHint, ...]
  max_matches: int | None = None


class PlaylistPreprocessor:
  """Declarative YAML-backed single-pass playlist directive processor."""

  def __init__(
    self,
    name: str,
    raw_rules: list[dict[str, Any]],
    tax: IptvOrgTaxonomy,
    *,
    version: int = 2,
    track_zero_hit: bool = True,
  ) -> None:
    self.name = name
    self.version = version
    self.raw_config: dict[str, Any] = {
      "name": name,
      "version": version,
      "rules": raw_rules,
    }
    self._tax = tax
    self._track_zero_hit = track_zero_hit
    self._rules: tuple[PreprocessorRule, ...] = self._compile_rules(
      raw_rules, tax
    )
    self._hit_counts: collections.Counter[str] = collections.Counter()
    self._matched_samples: dict[str, list[str]] = collections.defaultdict(list)

  @classmethod
  def from_file(
    cls,
    config_path: Path,
    tax: IptvOrgTaxonomy,
  ) -> PlaylistPreprocessor:
    """Load and validate a standalone YAML preprocessor file."""
    cfg = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    if not isinstance(cfg, dict):
      raise ValueError(f"Expected YAML mapping in {config_path}")
    unknown_top = set(cfg) - _VALID_TOP_KEYS
    if unknown_top:
      raise ValueError(
        f"Unknown top-level keys in {config_path}: {sorted(unknown_top)}"
      )
    raw_rules = cfg.get("rules", [])
    if not isinstance(raw_rules, list):
      raise ValueError(f"`rules` in {config_path} must be a list")
    name = str(cfg.get("name") or config_path.stem).strip() or config_path.stem
    ver_raw = cfg.get("version", 2)
    return cls(
      name=name,
      raw_rules=raw_rules,
      tax=tax,
      version=int(ver_raw) if isinstance(ver_raw, int) else 2,
      track_zero_hit=True,
    )

  @classmethod
  def from_rules(
    cls,
    name: str,
    raw_rules: list[dict[str, Any]],
    tax: IptvOrgTaxonomy,
    *,
    track_zero_hit: bool = True,
  ) -> PlaylistPreprocessor:
    """Construct a `PlaylistPreprocessor` directly from raw rule dicts."""
    return cls(
      name=name,
      raw_rules=raw_rules,
      tax=tax,
      version=2,
      track_zero_hit=track_zero_hit,
    )

  @staticmethod
  def _compile_rules(
    raw_rules: list[dict[str, Any]],
    tax: IptvOrgTaxonomy,
  ) -> tuple[PreprocessorRule, ...]:
    rules: list[PreprocessorRule] = []
    seen_ids: set[str] = set()
    for idx, raw_rule in enumerate(raw_rules):
      if not isinstance(raw_rule, dict):
        raise ValueError(f"Preprocessor rule #{idx} must be a mapping")
      unknown_keys = set(raw_rule) - _VALID_RULE_KEYS
      if unknown_keys:
        raise ValueError(
          f"Preprocessor rule #{idx} unknown keys: {sorted(unknown_keys)}"
        )
      rid_raw = raw_rule.get("id")
      if not isinstance(rid_raw, str) or not rid_raw.strip():
        raise ValueError(
          f"Preprocessor rule #{idx} must have a non-empty string `id`"
        )
      rid = rid_raw.strip()
      if rid in seen_ids:
        raise ValueError(f"Duplicate preprocessor rule id {rid!r}")
      seen_ids.add(rid)

      strip_mode = str(raw_rule.get("strip", "never"))
      if strip_mode not in _VALID_STRIP_MODES:
        raise ValueError(f"Rule {rid!r} invalid strip mode: {strip_mode!r}")

      cat_pat = raw_rule.get("category_regex")
      cat_not_pat = raw_rule.get("category_not_regex")
      title_pat = raw_rule.get("title_regex")
      sub_cc_raw = raw_rule.get("subdivision_country")
      sub_cc = tax.resolve_country(str(sub_cc_raw)) if sub_cc_raw else None

      hints: list[BindingHint] = []
      for h_idx, raw_hint in enumerate(raw_rule.get("preferences", [])):
        if not isinstance(raw_hint, dict):
          raise ValueError(f"Rule {rid!r} hint #{h_idx} must be a mapping")
        unknown_h = set(raw_hint) - _VALID_HINT_KEYS
        if unknown_h:
          raise ValueError(
            f"Rule {rid!r} hint #{h_idx} unknown keys: {sorted(unknown_h)}"
          )
        c_val = (
          tax.resolve_country(str(raw_hint["country"]))
          if raw_hint.get("country")
          else None
        )
        r_val = (
          tax.resolve_region(str(raw_hint["region"]))
          if raw_hint.get("region")
          else None
        )
        s_raw = raw_hint.get("subdivision")
        s_val = (
          tax.resolve_subdivision(str(s_raw), country=c_val or sub_cc)
          if s_raw
          else None
        )
        l_val = (
          tax.resolve_lang(str(raw_hint["lang"]))
          if raw_hint.get("lang")
          else None
        )
        f_val = bool(raw_hint["fast"]) if "fast" in raw_hint else None
        hints.append(
          BindingHint(
            country=c_val,
            region=r_val,
            subdivision=s_val,
            lang=l_val,
            fast=f_val,
          )
        )

      max_raw = raw_rule.get("max_matches")
      max_matches: int | None = None
      if max_raw is not None:
        if isinstance(max_raw, bool) or not isinstance(max_raw, int):
          raise ValueError(f"Rule {rid!r} `max_matches` must be an integer")
        if max_raw < 1:
          raise ValueError(f"Rule {rid!r} `max_matches` must be >= 1")
        max_matches = max_raw

      drop_flag = bool(raw_rule.get("drop", False))
      stop_flag = bool(raw_rule.get("stop", False)) or drop_flag
      raw_tech = raw_rule.get("tech_tag", False)
      tech_tag: bool | str = (
        raw_tech if isinstance(raw_tech, str) else bool(raw_tech)
      )
      raw_flags = raw_rule.get("flags") or {}
      flags = {str(k): bool(v) for k, v in raw_flags.items()}

      try:
        cat_re = re.compile(str(cat_pat)) if cat_pat else None
        cat_not_re = re.compile(str(cat_not_pat)) if cat_not_pat else None
        title_re = re.compile(str(title_pat)) if title_pat else None
      except re.error as exc:
        raise ValueError(f"Rule {rid!r} invalid regex: {exc}") from exc

      rules.append(
        PreprocessorRule(
          rule_id=rid,
          category_regex=cat_re,
          category_not_regex=cat_not_re,
          title_regex=title_re,
          if_no_preferences=bool(raw_rule.get("if_no_preferences", False)),
          drop=drop_flag,
          stop=stop_flag,
          strip=strip_mode,
          tech_tag=tech_tag,
          subdivision_country=sub_cc,
          flags=flags,
          preferences=tuple(hints),
          max_matches=max_matches,
        )
      )
    return tuple(rules)

  def reset_diagnostics(self) -> None:
    """Clear per-rule hit counts and matched samples before a fresh pass."""
    self._hit_counts.clear()
    self._matched_samples.clear()

  def build_diagnostics(self, source: str = "preprocess") -> SideDiagnostics:
    """Summarize zero-hit and explicit `max_matches` rule diagnostics."""
    warnings: list[RuleDiagnostic] = []
    hit_map = {
      rule.rule_id: self._hit_counts[rule.rule_id] for rule in self._rules
    }
    for rule in self._rules:
      cnt = hit_map[rule.rule_id]
      if self._track_zero_hit and cnt == 0:
        warnings.append(
          RuleDiagnostic(
            source=source,
            rule_id=rule.rule_id,
            kind="zero_hit",
            count=0,
            limit=rule.max_matches,
            message=f"{source} rule {rule.rule_id!r} matched 0 items",
          )
        )
      elif rule.max_matches is not None and cnt > rule.max_matches:
        samples = tuple(self._matched_samples.get(rule.rule_id, ())[:5])
        warnings.append(
          RuleDiagnostic(
            source=source,
            rule_id=rule.rule_id,
            kind="over_match",
            count=cnt,
            limit=rule.max_matches,
            sample_matches=samples,
            message=(
              f"{source} rule {rule.rule_id!r} matched {cnt} items "
              f"(max_matches={rule.max_matches})"
            ),
          )
        )
    return SideDiagnostics(warnings=tuple(warnings), rule_hit_counts=hit_map)

  def _record_hit(
    self, rule_id: str, category_name: str, stream_name: str
  ) -> None:
    self._hit_counts[rule_id] += 1
    samples = self._matched_samples[rule_id]
    if len(samples) < 5:
      samples.append(f"{category_name}::{stream_name}")

  def parse(self, category_name: str, stream_name: str) -> ParsedStream:
    """Evaluate all directives top-down over `(category_name, stream_name)`."""
    work = stream_name.strip()
    groups: list[tuple[BindingHint, ...]] = []
    pref_rule_id: str | None = None
    matched_rules: list[str] = []
    deferred_strips: list[re.Pattern[str]] = []
    loc_hints: list[str] = []
    sub_hint: str | None = None
    timeshift: str | None = None
    dir_tags: list[str] = []
    tech_tags: list[str] = []
    flags: dict[str, bool] = {"ota_affiliates": True}

    for rule in self._rules:
      if rule.if_no_preferences and groups:
        continue
      if rule.category_regex and not rule.category_regex.search(category_name):
        continue
      if rule.category_not_regex and rule.category_not_regex.search(
        category_name
      ):
        continue
      matched_title = None
      if rule.title_regex is not None:
        matched_title = rule.title_regex.search(work)
        if not matched_title:
          continue

      self._record_hit(rule.rule_id, category_name, stream_name)
      matched_rules.append(rule.rule_id)
      if rule.drop:
        return ParsedStream(
          category_name=category_name,
          stream_name=stream_name,
          is_separator=(rule.rule_id == "drop_separators"),
          dropped=True,
          rule_id=rule.rule_id,
          matched_rules=tuple(matched_rules),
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
        )

      if matched_title is not None and rule.title_regex is not None:
        for mm in rule.title_regex.finditer(work):
          gd = mm.groupdict()
          state_val = gd.get("state")
          city_val = gd.get("city")
          if state_val and rule.subdivision_country:
            try:
              sub_hint = self._tax.resolve_subdivision(
                state_val, country=rule.subdivision_country
              )
            except ValueError:
              loc_hints.append(state_val.strip())
          if city_val:
            loc_hints.append(city_val.strip())
          ts_val = gd.get("timeshift")
          if ts_val and timeshift is None:
            timeshift = ts_val
          d_val = gd.get("direction") or gd.get("direction2")
          if d_val:
            d_norm = d_val.capitalize()
            if d_norm not in dir_tags:
              dir_tags.append(d_norm)
          if rule.tech_tag is True:
            tok = mm.group(0).strip()
            if tok:
              tech_tags.append(tok)

        if isinstance(rule.tech_tag, str):
          tech_tags.append(rule.tech_tag)

        if rule.strip == "always":
          work = rule.title_regex.sub(" ", work)
          work = re.sub(r"\(\s*\)|\[\s*\]", " ", work)
          work = " ".join(work.split()).strip()
        elif rule.strip == "optional":
          deferred_strips.append(rule.title_regex)

      if rule.flags:
        flags.update(rule.flags)
      if rule.preferences:
        groups.append(rule.preferences)
        if pref_rule_id is None:
          pref_rule_id = rule.rule_id
      if rule.stop:
        break

    work = re.sub(r"\(\s*\)|\[\s*\]", " ", work)
    work = " ".join(work.split()).strip()

    fallback_titles: list[str] = []
    for d_re in deferred_strips:
      cand = d_re.sub(" ", work)
      cand = re.sub(r"\(\s*\)|\[\s*\]", " ", cand)
      cand = " ".join(cand.split()).strip()
      if cand and cand != work and cand not in fallback_titles:
        fallback_titles.append(cand)

    prefs = compile_preference_groups(groups, self._tax)
    p0 = groups[0][0] if groups and groups[0] else BindingHint()

    return ParsedStream(
      category_name=category_name,
      stream_name=stream_name,
      is_separator=False,
      dropped=False,
      rule_id=pref_rule_id,
      matched_rules=tuple(matched_rules),
      raw_title=work,
      fallback_titles=tuple(fallback_titles),
      preferences=prefs,
      primary_country=p0.country,
      primary_region=p0.region,
      primary_has_lang=(p0.lang is not None),
      ota_affiliates=flags.get("ota_affiliates", True),
      location_hints=tuple(loc_hints),
      subdivision_hint=sub_hint,
      timeshift=timeshift,
      direction_tags=tuple(dir_tags),
      tech_tags=tuple(tech_tags),
    )


def build_default_preprocessor(tax: IptvOrgTaxonomy) -> PlaylistPreprocessor:
  """Construct built-in preprocessor when `preprocess_file` is None."""
  raw_rules: list[dict[str, Any]] = [
    {
      "id": "drop_separators",
      "title_regex": r"^(?:#{2,}|={2,}|-{3,}|\*{3,})",
      "drop": True,
    },
    {
      "id": "ca_fr_prefix",
      "title_regex": r"(?i)^CA[\s-]+FR:\s*",
      "strip": "always",
      "preferences": [
        {"country": "CA", "lang": "fra"},
        {"country": "FR", "lang": "fra"},
        {"lang": "fra"},
        {"country": "CA", "lang": "eng"},
      ],
    },
    {
      "id": "ca_en_prefix",
      "title_regex": r"(?i)^CA[\s-]+EN:\s*",
      "strip": "always",
      "preferences": [
        {"country": "CA", "lang": "eng"},
        {"country": "US", "lang": "eng"},
        {"country": "CA", "lang": "fra"},
      ],
    },
    {
      "id": "ca_prefix",
      "title_regex": r"(?i)^CA:\s*",
      "strip": "always",
      "if_no_preferences": True,
      "preferences": [
        {"country": "CA"},
        {"country": "US"},
      ],
    },
    {
      "id": "us_prefix",
      "title_regex": r"(?i)^US:\s*",
      "strip": "always",
      "if_no_preferences": True,
      "preferences": [
        {"country": "US"},
        {"country": "CA"},
      ],
    },
    {
      "id": "uk_prefix",
      "title_regex": r"(?i)^(?:UK|GB):\s*",
      "strip": "always",
      "if_no_preferences": True,
      "preferences": [
        {"country": "UK"},
      ],
    },
    {
      "id": "fr_prefix",
      "title_regex": r"(?i)^FR:\s*",
      "strip": "always",
      "if_no_preferences": True,
      "preferences": [
        {"country": "FR", "lang": "fra"},
        {"country": "CA", "lang": "fra"},
      ],
    },
    {
      "id": "cat_ca_fr",
      "category_regex": r"(?i)\b(?:CANADA\s+FR|CA[\s_-]*FR|FRANCOPHONE)\b",
      "if_no_preferences": True,
      "preferences": [
        {"country": "CA", "lang": "fra"},
        {"country": "FR", "lang": "fra"},
        {"country": "CA"},
      ],
    },
    {
      "id": "cat_ca",
      "category_regex": r"(?i)\b(?:CA|CAN|CANADA)\b",
      "if_no_preferences": True,
      "preferences": [
        {"country": "CA"},
        {"country": "US"},
      ],
    },
    {
      "id": "cat_us",
      "category_regex": r"(?i)\b(?:US|USA|UNITED\s+STATES)\b",
      "if_no_preferences": True,
      "preferences": [
        {"country": "US"},
        {"country": "CA"},
      ],
    },
    {
      "id": "cat_uk",
      "category_regex": r"(?i)\b(?:UK|GB|UNITED\s+KINGDOM)\b",
      "if_no_preferences": True,
      "preferences": [
        {"country": "UK"},
      ],
    },
    {
      "id": "cat_fr",
      "category_regex": r"(?i)\b(?:FR|FRANCE|FRENCH)\b",
      "if_no_preferences": True,
      "preferences": [
        {"country": "FR", "lang": "fra"},
        {"country": "CA", "lang": "fra"},
      ],
    },
    {
      "id": "default_noram",
      "if_no_preferences": True,
      "preferences": [
        {"country": "CA"},
        {"country": "US"},
        {"region": "NORAM"},
      ],
    },
    {
      "id": "clean_leading_colon_typos",
      "title_regex": r"^[:\s]+",
      "strip": "always",
    },
    {
      "id": "tech_unicode_badges",
      "title_regex": r"[\u00b2\u00b3\u00b9\u02b0-\u02ff\u1d00-\u1dbf\u2070-\u209f\u2c7d\u25c9]+",
      "strip": "always",
      "tech_tag": True,
    },
    {
      "id": "tech_bracket_source_tags",
      "title_regex": (
        r"\((?:FHD|UHD|4K|HD|SD|RAW|VIP|BACKUP|BKUP|PRIME|PC|GT)\)"
        r"|\[(?:FHD|UHD|4K|HD|SD|RAW|VIP|BACKUP|BKUP)\]"
      ),
      "strip": "always",
      "tech_tag": True,
    },
    {
      "id": "tech_word_quality_tokens",
      "title_regex": (
        r"(?i)\b(?:3840P|2160P|1080P|720P|480P|FHD|UHD|4K|HEVC|H\.?265"
        r"|60FPS|50FPS|30FPS|SD/HD|HD/SD|HD|SD|RAW|VIP|BACKUP|BKUP)\b"
      ),
      "strip": "always",
      "tech_tag": True,
    },
    {
      "id": "extract_timeshift",
      "title_regex": r"(?<!\S)(?P<timeshift>\+\d{1,2})(?=\s|$)",
      "strip": "never",
    },
    {
      "id": "extract_direction",
      "title_regex": (
        r"(?i)(?:\((?P<direction>East|West|Central|Mountain|Pacific)\)"
        r"|\b(?P<direction2>East|West|Central|Mountain|Pacific)\b)"
      ),
      "strip": "never",
    },
    {
      "id": "inline_espanol",
      "title_regex": r"(?i)\bESPA[NÑ]OL\b",
      "strip": "never",
      "preferences": [{"lang": "spa"}],
    },
  ]
  return PlaylistPreprocessor.from_rules(
    "builtin_default", raw_rules, tax, track_zero_hit=False
  )

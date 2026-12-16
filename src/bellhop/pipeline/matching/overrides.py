"""Declarative YAML-backed Band 0 manual overrides & Option B diagnostics."""

from __future__ import annotations

import collections
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bellhop.pipeline.matching._rules import (
  compile_optional_regex,
  load_yaml_mapping,
  parse_max_matches,
  validate_rule_mapping,
)
from bellhop.pipeline.matching.models import (
  BindingHint,
  ChannelInfo,
  FeedInfo,
  MatchQuery,
  MatchResult,
  RuleDiagnostic,
  SideDiagnostics,
)

_VALID_OVERRIDE_TOP_KEYS = frozenset(
  {"version", "playlist", "source", "overrides"}
)
_VALID_OVERRIDE_RULE_KEYS = frozenset(
  {
    "id",
    "source_id",
    "group_regex",
    "title_regex",
    "channel",
    "drop",
    "fallback",
    "note",
    "max_matches",
  }
)


@dataclass(frozen=True, slots=True)
class OverrideRule:
  """Compiled Band 0 per-playlist or per-station override rule."""

  rule_id: str
  source_id: str | None
  group_regex: re.Pattern[str] | None
  title_regex: re.Pattern[str] | None
  channel_id: str | None
  feed_id: str | None
  drop: bool
  fallback: bool = False
  max_matches: int | None = None


def _resolve_override_target(
  rid: str,
  chan_raw: str,
  channels: dict[str, ChannelInfo],
  feeds_by_key: dict[tuple[str, str], FeedInfo],
) -> tuple[str, str | None]:
  target = chan_raw.strip()
  if "@" in target:
    cid_part, fid_part = target.split("@", 1)
    cid = cid_part.strip()
    fid: str | None = fid_part.strip()
    if not cid or not fid:
      raise ValueError(f"Override {rid!r} invalid canonical target {target!r}")
  else:
    cid = target
    fid = None

  ch = channels.get(cid)
  if ch is None:
    raise ValueError(f"Override {rid!r} references unknown channel_id {cid!r}")
  if ch.closed is not None:
    if ch.replaced_by:
      raise ValueError(
        f"Override {rid!r} targets closed channel {cid!r}; "
        f"use replacement {ch.replaced_by!r} instead"
      )
    raise ValueError(
      f"Override {rid!r} targets permanently closed channel {cid!r}; "
      "use `drop: true` instead"
    )
  if fid is not None and (cid, fid) not in feeds_by_key:
    raise ValueError(
      f"Override {rid!r} references unknown feed {fid!r} on {cid!r}"
    )
  return cid, fid


def _parse_override_rule(
  entry: dict[str, Any],
  idx: int,
  seen_ids: set[str],
  seen_source_ids: set[str],
  channels: dict[str, ChannelInfo],
  feeds_by_key: dict[tuple[str, str], FeedInfo],
) -> OverrideRule:
  rid = validate_rule_mapping(
    entry,
    idx,
    seen_ids,
    valid_keys=_VALID_OVERRIDE_RULE_KEYS,
    label="Override entry",
    dup_label="override `id`",
  )

  sid_raw = entry.get("source_id")
  sid_val: str | None = None
  if sid_raw is not None:
    if not isinstance(sid_raw, str) or not sid_raw.strip():
      raise ValueError(
        f"Override {rid!r} `source_id` must be a non-empty string"
      )
    sid_val = sid_raw.strip()

  g_re = compile_optional_regex(
    entry.get("group_regex"),
    field="group_regex",
    rid=rid,
    label="Override",
    flags=re.IGNORECASE,
    non_empty_str=True,
  )
  t_re = compile_optional_regex(
    entry.get("title_regex"),
    field="title_regex",
    rid=rid,
    label="Override",
    flags=re.IGNORECASE,
    non_empty_str=True,
  )
  if sid_val is None and t_re is None:
    raise ValueError(
      f"Override {rid!r} must specify `source_id` or `title_regex`"
    )
  if sid_val is not None and g_re is None and t_re is None:
    if sid_val in seen_source_ids:
      raise ValueError(f"Duplicate bare `source_id` {sid_val!r} (rule {rid!r})")
    seen_source_ids.add(sid_val)

  drop_raw = entry.get("drop", False)
  if not isinstance(drop_raw, bool):
    raise ValueError(f"Override {rid!r} `drop` must be a boolean")
  fallback_raw = entry.get("fallback", False)
  if not isinstance(fallback_raw, bool):
    raise ValueError(f"Override {rid!r} `fallback` must be a boolean")
  if drop_raw and fallback_raw:
    raise ValueError(
      f"Override {rid!r} cannot combine `drop: true` with `fallback: true`"
    )
  chan_raw = entry.get("channel")
  if chan_raw is not None and not isinstance(chan_raw, str):
    raise ValueError(f"Override {rid!r} `channel` must be a string")
  has_chan = chan_raw is not None and bool(chan_raw.strip())
  if has_chan == drop_raw:
    raise ValueError(
      f"Override {rid!r} must set exactly one of `channel` or `drop: true`"
    )

  max_matches = parse_max_matches(
    entry.get("max_matches"), rid, label="Override"
  )

  cid: str | None = None
  fid: str | None = None
  if has_chan:
    assert chan_raw is not None
    cid, fid = _resolve_override_target(rid, chan_raw, channels, feeds_by_key)

  return OverrideRule(
    rule_id=rid,
    source_id=sid_val,
    group_regex=g_re,
    title_regex=t_re,
    channel_id=cid,
    feed_id=fid,
    drop=drop_raw,
    fallback=fallback_raw,
    max_matches=max_matches,
  )


class PlaylistOverrides:
  """Declarative YAML-backed Band 0 overrides loaded from a separate file."""

  def __init__(
    self,
    *,
    raw_rules: list[dict[str, Any]],
    channels: dict[str, ChannelInfo],
    feeds_by_key: dict[tuple[str, str], FeedInfo],
  ) -> None:
    seen_ids: set[str] = set()
    seen_source_ids: set[str] = set()
    self.rules: tuple[OverrideRule, ...] = tuple(
      _parse_override_rule(
        entry, idx, seen_ids, seen_source_ids, channels, feeds_by_key
      )
      for idx, entry in enumerate(raw_rules)
    )
    self.hit_counts: collections.Counter[str] = collections.Counter()
    self.matched_keys: dict[str, list[str]] = collections.defaultdict(list)
    self.matched_key_sets: dict[str, set[str]] = collections.defaultdict(set)

  @classmethod
  def _load_raw_rules(cls, overrides_path: Path) -> list[dict[str, Any]]:
    raw_doc = load_yaml_mapping(
      overrides_path, valid_top_keys=_VALID_OVERRIDE_TOP_KEYS
    )
    raw_rules = raw_doc.get("overrides", [])
    if not isinstance(raw_rules, list):
      raise ValueError(f"`overrides` in {overrides_path} must be a list")
    return raw_rules

  @classmethod
  def from_file(
    cls,
    overrides_path: Path,
    channels: dict[str, ChannelInfo],
    feeds_by_key: dict[tuple[str, str], FeedInfo],
  ) -> PlaylistOverrides:
    """Load and validate an override YAML file against `channels` & `feeds`."""
    return cls(
      raw_rules=cls._load_raw_rules(overrides_path),
      channels=channels,
      feeds_by_key=feeds_by_key,
    )

  @classmethod
  def from_files(
    cls,
    paths: Sequence[Path],
    channels: dict[str, ChannelInfo],
    feeds_by_key: dict[tuple[str, str], FeedInfo],
  ) -> PlaylistOverrides | None:
    """Load and merge multiple override YAML files with per-file validation."""
    if not paths:
      return None
    if len(paths) == 1:
      return cls.from_file(paths[0], channels, feeds_by_key)
    merged_rules: list[dict[str, Any]] = []
    for p in paths:
      raw_rules = cls._load_raw_rules(p)
      cls(raw_rules=raw_rules, channels=channels, feeds_by_key=feeds_by_key)
      merged_rules.extend(raw_rules)
    return cls(
      raw_rules=merged_rules,
      channels=channels,
      feeds_by_key=feeds_by_key,
    )

  @classmethod
  def from_rules(
    cls,
    raw_rules: list[dict[str, Any]],
    channels: dict[str, ChannelInfo],
    feeds_by_key: dict[tuple[str, str], FeedInfo],
  ) -> PlaylistOverrides:
    """Construct overrides directly from raw rule mappings."""
    return cls(
      raw_rules=raw_rules,
      channels=channels,
      feeds_by_key=feeds_by_key,
    )

  def reset_diagnostics(self) -> None:
    """Clear per-rule match tracking before a fresh side pass."""
    self.hit_counts.clear()
    self.matched_keys.clear()
    self.matched_key_sets.clear()

  def build_diagnostics(
    self, source: str, *, is_sd: bool = False
  ) -> SideDiagnostics:
    """Evaluate Option B zero-hit and over-match rules across tracked hits."""
    warnings: list[RuleDiagnostic] = []
    hit_map = {r.rule_id: self.hit_counts[r.rule_id] for r in self.rules}
    for rule in self.rules:
      cnt = hit_map[rule.rule_id]
      if cnt == 0:
        warnings.append(
          RuleDiagnostic(
            source=source,
            rule_id=rule.rule_id,
            kind="zero_hit",
            count=0,
            limit=rule.max_matches,
            message=f"{source} override {rule.rule_id!r} matched 0 items",
          )
        )
        continue

      distinct_keys = self.matched_keys.get(rule.rule_id, ())
      distinct_count = len(distinct_keys)
      effective_limit: int | None = rule.max_matches
      if (
        effective_limit is None
        and not rule.drop
        and (not is_sd or rule.source_id is None)
      ):
        effective_limit = 1

      if effective_limit is not None and distinct_count > effective_limit:
        samples = tuple(distinct_keys[:5])
        warnings.append(
          RuleDiagnostic(
            source=source,
            rule_id=rule.rule_id,
            kind="over_match",
            count=distinct_count,
            limit=effective_limit,
            sample_matches=samples,
            message=(
              f"{source} override {rule.rule_id!r} matched {distinct_count} "
              f"distinct targets (limit={effective_limit}): "
              f"{', '.join(samples)}"
            ),
          )
        )
    return SideDiagnostics(warnings=tuple(warnings), rule_hit_counts=hit_map)

  def match(
    self,
    parsed: MatchQuery,
    pick_feed: Callable[[str, BindingHint, MatchQuery], str | None],
    *,
    source_id_only: bool = False,
  ) -> MatchResult | None:
    """Evaluate ordered overrides first-match-wins against `parsed`."""
    for rule in self.rules:
      if source_id_only and rule.source_id is None:
        continue
      if rule.source_id is not None and parsed.source_id != rule.source_id:
        continue
      if rule.group_regex is not None and not rule.group_regex.search(
        parsed.category_name
      ):
        continue
      if (
        rule.title_regex is not None
        and rule.title_regex.fullmatch(parsed.raw_title) is None
      ):
        continue

      self.hit_counts[rule.rule_id] += 1
      # Provider side deduplicates by case-folded cleaned title; SD side tracks
      # distinct stationIDs (or cleaned titles when source_id is absent).
      raw_key = (
        parsed.source_id
        if parsed.source_id is not None
        else (parsed.raw_title or parsed.stream_name).casefold()
      )
      if raw_key not in self.matched_key_sets[rule.rule_id]:
        self.matched_key_sets[rule.rule_id].add(raw_key)
        self.matched_keys[rule.rule_id].append(
          parsed.source_id or parsed.raw_title or parsed.stream_name
        )

      if rule.drop:
        return MatchResult(
          status="unmatched",
          band="Override",
          step=f"override_drop:{rule.rule_id}",
        )
      assert rule.channel_id is not None
      tier = parsed.preferences[0] if parsed.preferences else BindingHint()
      fid = (
        rule.feed_id
        if rule.feed_id is not None
        else pick_feed(rule.channel_id, tier, parsed)
      )
      return MatchResult(
        status="matched",
        channel_id=rule.channel_id,
        feed_id=fid,
        band="Override",
        step=f"override:{rule.rule_id}",
        is_fallback=rule.fallback,
      )
    return None

"""Two-sided `iptv-org` channel matcher, side caches, and SD lineup importer."""

from __future__ import annotations

from bellhop.pipeline.matching.engine import ThreeBandMatcher, feed_res_stem
from bellhop.pipeline.matching.languages import (
  LanguageStripProfile,
  LanguageStripRegistry,
  compute_languages_digest,
  default_languages_data_dir,
)
from bellhop.pipeline.matching.lineup_importer import (
  SdLineupImporter,
  infer_direction_from_stations,
  select_station_logo,
)
from bellhop.pipeline.matching.models import (
  MATCHER_ALGO_VERSION,
  BindingHint,
  ChannelInfo,
  ChannelStatusGroup,
  CityInfo,
  FeedInfo,
  LogoInfo,
  MatcherStrictError,
  MatchQuery,
  MatchResult,
  ParsedStream,
  RuleDiagnostic,
  SideDiagnostics,
  callsign_keys,
  compact_norm,
  exact_norm,
  folded_norm,
)
from bellhop.pipeline.matching.overrides import OverrideRule, PlaylistOverrides
from bellhop.pipeline.matching.preprocessor import (
  PlaylistPreprocessor,
  PreprocessorRule,
  build_default_preprocessor,
)
from bellhop.pipeline.matching.side_caches import (
  SideACacheDocument,
  SideACacheEntry,
  SideBCacheDocument,
  SideBCacheEntry,
  compute_file_sha256,
  load_side_a_cache,
  load_side_b_cache,
  run_side_a_cached,
  run_side_b_cached,
  save_side_a_cache,
  save_side_b_cache,
)
from bellhop.pipeline.matching.taxonomy import IptvOrgTaxonomy
from bellhop.pipeline.matching.two_sided import (
  apply_lineup_filters,
  compute_projection_digest,
  extract_quality_tier,
  join_two_sided_candidates,
  project_raw_sd_lineup,
)

__all__ = [
  "MATCHER_ALGO_VERSION",
  "BindingHint",
  "ChannelInfo",
  "ChannelStatusGroup",
  "CityInfo",
  "FeedInfo",
  "IptvOrgTaxonomy",
  "LanguageStripProfile",
  "LanguageStripRegistry",
  "LogoInfo",
  "MatchQuery",
  "MatchResult",
  "MatcherStrictError",
  "OverrideRule",
  "ParsedStream",
  "PlaylistOverrides",
  "PlaylistPreprocessor",
  "PreprocessorRule",
  "RuleDiagnostic",
  "SdLineupImporter",
  "SideACacheDocument",
  "SideACacheEntry",
  "SideBCacheDocument",
  "SideBCacheEntry",
  "SideDiagnostics",
  "ThreeBandMatcher",
  "apply_lineup_filters",
  "build_default_preprocessor",
  "callsign_keys",
  "compact_norm",
  "compute_file_sha256",
  "compute_languages_digest",
  "compute_projection_digest",
  "default_languages_data_dir",
  "exact_norm",
  "extract_quality_tier",
  "feed_res_stem",
  "folded_norm",
  "infer_direction_from_stations",
  "join_two_sided_candidates",
  "load_side_a_cache",
  "load_side_b_cache",
  "project_raw_sd_lineup",
  "run_side_a_cached",
  "run_side_b_cached",
  "save_side_a_cache",
  "save_side_b_cache",
  "select_station_logo",
]

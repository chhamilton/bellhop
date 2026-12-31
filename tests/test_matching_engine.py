"""Unit tests for the two-sided `iptv-org` matcher core modules."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from bellhop.logos import (
  collect_station_logo_candidates,
  pick_fallback_logo_url,
)
from bellhop.pipeline.matching.engine import ThreeBandMatcher
from bellhop.pipeline.matching.languages import (
  LanguageStripRegistry,
  compute_languages_digest,
  default_languages_data_dir,
)
from bellhop.pipeline.matching.lineup_importer import SdLineupImporter
from bellhop.pipeline.matching.models import (
  BindingHint,
  ChannelStatusGroup,
  LogoInfo,
  MatchQuery,
  compile_preference_groups,
  folded_norm,
  merge_hints,
)
from bellhop.pipeline.matching.overrides import PlaylistOverrides
from bellhop.pipeline.matching.preprocessor import (
  PlaylistPreprocessor,
  build_default_preprocessor,
)
from bellhop.pipeline.matching.side_caches import _resolve_entry_match
from bellhop.pipeline.matching.taxonomy import IptvOrgTaxonomy
from tests.conftest import (
  MINI_IPTV_ORG_CITIES,
  MINI_IPTV_ORG_COUNTRIES,
  MINI_IPTV_ORG_LANGUAGES,
  MINI_IPTV_ORG_REGIONS,
  MINI_IPTV_ORG_SUBDIVISIONS,
  make_test_matcher,
)


def _mini_taxonomy() -> IptvOrgTaxonomy:
  return IptvOrgTaxonomy.from_payloads(
    countries=MINI_IPTV_ORG_COUNTRIES,
    regions=MINI_IPTV_ORG_REGIONS,
    subdivisions=MINI_IPTV_ORG_SUBDIVISIONS,
    cities=MINI_IPTV_ORG_CITIES,
    languages=MINI_IPTV_ORG_LANGUAGES,
  )


def test_iptv_org_taxonomy_and_binding_hints() -> None:
  """Verify taxonomy lookups, hint merging, and conjunctive compilation."""
  tax = _mini_taxonomy()
  assert tax.resolve_country("ca") == "CA"
  assert tax.resolve_country("canada") == "CA"
  with pytest.raises(ValueError, match="Unknown iptv-org country"):
    tax.resolve_country("ZZZ")

  assert tax.resolve_region("noram") == "NORAM"
  assert tax.resolve_region("Northern America") == "NAM"
  with pytest.raises(ValueError, match="Unknown iptv-org region"):
    tax.resolve_region("NOPE")

  assert tax.resolve_subdivision("CA-QC") == "CA-QC"
  assert tax.resolve_subdivision("Quebec", country="CA") == "CA-QC"
  with pytest.raises(ValueError, match="Unknown iptv-org subdivision"):
    tax.resolve_subdivision("Nowhere", country="CA")

  assert tax.resolve_lang("en") == "eng"
  assert tax.resolve_lang("fra") == "fra"
  assert tax.resolve_lang("Spanish") == "spa"
  with pytest.raises(ValueError, match="Unknown iptv-org language"):
    tax.resolve_lang("klingon")

  mtl_cities = tax.find_cities("Montreal", countries={"CA"})
  assert len(mtl_cities) == 1 and mtl_cities[0].code == "Q340"
  assert tax.find_cities("") == []
  nyc_cities = tax.find_cities("New York City", subdivision="US-NY")
  assert len(nyc_cities) == 1 and nyc_cities[0].code == "Q60"

  empty_h = BindingHint()
  assert empty_h.is_empty() is True
  ca_fr = BindingHint(country="CA", lang="fra")
  assert ca_fr.is_empty() is False
  assert ca_fr.geo_key() == ("CA", None, None)

  # Compatible merge combines non-conflicting dimensions; conflicts return None
  merged = merge_hints(BindingHint(country="CA"), BindingHint(lang="fra"), tax)
  assert merged == BindingHint(country="CA", lang="fra")
  assert (
    merge_hints(BindingHint(country="CA"), BindingHint(country="US"), tax)
    is None
  )
  assert (
    merge_hints(BindingHint(region="NAM"), BindingHint(region="LATAM"), tax)
    is None
  )
  assert (
    merge_hints(
      BindingHint(subdivision="CA-QC"), BindingHint(subdivision="CA-ON"), tax
    )
    is None
  )
  assert (
    merge_hints(BindingHint(lang="eng"), BindingHint(lang="fra"), tax) is None
  )
  assert (
    merge_hints(BindingHint(fast=True), BindingHint(fast=False), tax) is None
  )
  # Cross-geo consistency rejects FR inside NAM and US + CA-QC
  assert (
    merge_hints(BindingHint(country="FR"), BindingHint(region="NAM"), tax)
    is None
  )
  assert (
    merge_hints(
      BindingHint(country="US"), BindingHint(subdivision="CA-QC"), tax
    )
    is None
  )

  # `compile_preference_groups` places conjunctive intersections first
  assert compile_preference_groups([], tax) == (BindingHint(),)
  single = compile_preference_groups(
    [(BindingHint(country="CA"), BindingHint(country="CA"))], tax
  )
  assert single == (BindingHint(country="CA"),)

  compiled = compile_preference_groups(
    [
      (BindingHint(country="CA"), BindingHint(country="US")),
      (BindingHint(lang="fra"),),
    ],
    tax,
  )
  assert compiled[:2] == (
    BindingHint(country="CA", lang="fra"),
    BindingHint(country="US", lang="fra"),
  )
  assert BindingHint(country="CA") in compiled
  assert BindingHint(lang="fra") in compiled


def test_language_strip_registry_and_digest(tmp_path: Path) -> None:
  """Load eng/fra/spa YAML strip profiles and validate digest & errors."""
  tax = _mini_taxonomy()
  reg = LanguageStripRegistry.from_dir(default_languages_data_dir(), tax)
  assert {"eng", "fra", "spa"} <= set(reg.profiles)

  eng_variants = {
    v for _, v in reg.profiles["eng"].strip_variants("The History Channel")
  }
  assert "History" in eng_variants
  assert "History Channel" in eng_variants

  fra_variants = {
    v for _, v in reg.profiles["fra"].strip_variants("L'Équipe TV")
  }
  assert "Équipe TV" in fra_variants
  assert "Équipe" in fra_variants

  spa_variants = {
    v for _, v in reg.profiles["spa"].strip_variants("El Canal 24 Horas")
  }
  assert "24 Horas" in spa_variants

  q_eng = reg.profiles["eng"].query_stripped_variants(
    "The History Channel", "trail_media"
  )
  assert "history channel" in q_eng and "the history" in q_eng

  with pytest.raises(FileNotFoundError):
    LanguageStripRegistry.from_dir(tmp_path / "missing_langs", tax)

  empty_dir = tmp_path / "empty_langs"
  empty_dir.mkdir()
  with pytest.raises(FileNotFoundError):
    LanguageStripRegistry.from_dir(empty_dir, tax)

  bad_dir = tmp_path / "bad_langs"
  bad_dir.mkdir()
  bad_yaml = bad_dir / "xxx.yaml"
  bad_yaml.write_text(
    """\
version: 1
language: eng
default_countries:
  - CA
""",
    encoding="utf-8",
  )
  with pytest.raises(ValueError, match="must match filename stem"):
    LanguageStripRegistry.from_dir(bad_dir, tax)
  bad_yaml.unlink()
  (bad_dir / "eng.yaml").write_text(
    """\
version: 1
language: eng
default_countries:
  - ZZZ
""",
    encoding="utf-8",
  )
  with pytest.raises(ValueError, match="Unknown iptv-org country"):
    LanguageStripRegistry.from_dir(bad_dir, tax)

  custom_dir = tmp_path / "custom_langs"
  custom_dir.mkdir()
  cfg_path = custom_dir / "eng.yaml"
  cfg_path.write_text(
    """\
version: 1
language: eng
name: English
default_countries: [CA, US]
default_regions: [NORAM]
leading_articles: ["the"]
leading_media_nouns: []
trailing_media_nouns: ["TV"]
""",
    encoding="utf-8",
  )
  d1 = compute_languages_digest(custom_dir)
  cfg_path.write_text(
    cfg_path.read_text(encoding="utf-8").replace('["TV"]', '["TV", "HD"]'),
    encoding="utf-8",
  )
  d2 = compute_languages_digest(custom_dir)
  assert d1 != d2
  assert compute_languages_digest(tmp_path / "does_not_exist") == "missing"


def test_playlist_preprocessor_rules_and_zero_hit_diagnostics(
  tmp_path: Path,
) -> None:
  """Verify declarative preprocessor YAML loading, execution, & diagnostics."""
  tax = _mini_taxonomy()
  prep_path = tmp_path / "preprocess.yaml"
  prep_path.write_text(
    """\
name: test_provider
version: 2
rules:
  - id: drop_headers
    title_regex: "^###.*###$"
    drop: true
  - id: drop_separators
    title_regex: "^---+$"
    drop: true
  - id: qc_prefix
    category_regex: "Quebec"
    title_regex: "^QC:\\\\s*"
    strip: always
    subdivision_country: CA
    preferences:
      - country: CA
        subdivision: CA-QC
        lang: fra
  - id: fhd_badge
    title_regex: "(?i)\\\\bFHD\\\\b"
    strip: always
    tech_tag: FHD
  - id: limited_rule
    category_regex: "Sports"
    max_matches: 1
    if_no_preferences: true
    preferences:
      - country: CA
  - id: never_seen_rule
    category_regex: "DOES_NOT_EXIST"
    preferences:
      - country: US
""",
    encoding="utf-8",
  )
  prep = PlaylistPreprocessor.from_file(prep_path, tax)
  prep.reset_diagnostics()

  sep = prep.parse("CA", "------")
  assert sep.dropped is True and sep.is_separator is True
  hdr = prep.parse("CA", "### HEADER ###")
  assert hdr.dropped is True and hdr.is_separator is False

  qc = prep.parse("Quebec Local", "QC: Canal Savoir FHD")
  assert qc.dropped is False
  assert qc.raw_title == "Canal Savoir"
  assert qc.tech_tags == ("FHD",)
  assert qc.primary_country == "CA"

  # Hit `limited_rule` twice -> emits `over_match` diagnostic (max_matches=1)
  prep.parse("Sports", "RDS")
  prep.parse("Sports", "TSN1")
  diags = prep.build_diagnostics("provider_preprocess")
  by_rule = {(d.rule_id, d.kind): d for d in diags.warnings}
  assert ("never_seen_rule", "zero_hit") in by_rule
  assert ("limited_rule", "over_match") in by_rule
  assert by_rule[("limited_rule", "over_match")].count == 2
  assert by_rule[("limited_rule", "over_match")].limit == 1

  # Built-in default preprocessor disables `zero_hit` tracking
  builtin = build_default_preprocessor(tax)
  builtin.reset_diagnostics()
  parsed_rds = builtin.parse("CA", "CA FR: RDS FHD")
  assert parsed_rds.raw_title == "RDS"
  assert "FHD" in parsed_rds.tech_tags
  assert builtin.build_diagnostics("builtin").warnings == ()

  # Schema validation errors
  bad_prep = tmp_path / "bad_prep.yaml"
  bad_prep.write_text(
    "name: bad\nunknown_top: 1\nrules: []\n", encoding="utf-8"
  )
  with pytest.raises(ValueError, match="Unknown top-level keys"):
    PlaylistPreprocessor.from_file(bad_prep, tax)

  with pytest.raises(ValueError, match="Duplicate preprocessor rule id"):
    PlaylistPreprocessor.from_rules(
      "dup",
      [
        {"id": "r1", "title_regex": "a"},
        {"id": "r1", "title_regex": "b"},
      ],
      tax,
    )

  with pytest.raises(ValueError, match="invalid strip mode"):
    PlaylistPreprocessor.from_rules(
      "bad_strip", [{"id": "r1", "strip": "maybe"}], tax
    )


def test_playlist_overrides_and_option_b_diagnostics(tmp_path: Path) -> None:
  """Verify Band 0 YAML overrides and Option B zero-hit/over-match rules."""
  matcher = make_test_matcher(
    raw_channels=[
      {
        "id": "RDS.ca",
        "name": "RDS",
        "country": "CA",
        "categories": ["sports"],
      },
      {
        "id": "TSN1.ca",
        "name": "TSN1",
        "country": "CA",
        "categories": ["sports"],
      },
      {
        "id": "OldCh.ca",
        "name": "Old Ch",
        "country": "CA",
        "closed": "2020-01-01",
        "replaced_by": "RDS.ca",
      },
      {
        "id": "DeadCh.ca",
        "name": "Dead Ch",
        "country": "CA",
        "closed": "2021-01-01",
      },
    ],
    raw_feeds=[
      {
        "channel": "RDS.ca",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "broadcast_area": ["c/CA"],
        "languages": ["fra"],
      },
      {
        "channel": "TSN1.ca",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "broadcast_area": ["c/CA"],
        "languages": ["eng"],
      },
    ],
  )
  prep = build_default_preprocessor(matcher.taxonomy)

  ov_path = tmp_path / "overrides.yaml"
  ov_path.write_text(
    """\
version: 1
playlist: test_prov
overrides:
  - id: r_exact_rds
    title_regex: "RDS.*"
    channel: "RDS.ca@Main"
  - id: r_multi_tsn
    title_regex: "TSN.*"
    channel: "TSN1.ca"
    max_matches: 2
  - id: r_drop_barker
    title_regex: "Barker.*"
    drop: true
  - id: r_unused
    title_regex: "UnmatchedTitle"
    channel: "RDS.ca"
""",
    encoding="utf-8",
  )
  ov = PlaylistOverrides.from_file(
    ov_path, matcher.channels, matcher.feeds_by_key
  )
  ov.reset_diagnostics()

  # Hitting `r_exact_rds` with 2 distinct titles triggers default over_match
  r1 = matcher.match(prep.parse("CA", "CA FR: RDS"), overrides=ov)
  r2 = matcher.match(prep.parse("CA", "CA FR: RDS Alt"), overrides=ov)
  assert r1.status == "matched" and r1.channel_id == "RDS.ca"
  assert r2.status == "matched" and r2.channel_id == "RDS.ca"

  # `r_multi_tsn` allows 2 distinct titles (`max_matches: 2`), `r_drop_barker`
  # is exempt even with 2 distinct titles because `drop: true`.
  matcher.match(prep.parse("CA", "CA EN: TSN One"), overrides=ov)
  matcher.match(prep.parse("CA", "CA EN: TSN Alt"), overrides=ov)
  d1 = matcher.match(prep.parse("CA", "Barker 1"), overrides=ov)
  d2 = matcher.match(prep.parse("CA", "Barker 2"), overrides=ov)
  assert d1.status == "unmatched" and d1.step == "override_drop:r_drop_barker"
  assert d2.status == "unmatched"

  diags = ov.build_diagnostics("provider_override", is_sd=False)
  diag_pairs = {(w.rule_id, w.kind) for w in diags.warnings}
  assert ("r_exact_rds", "over_match") in diag_pairs
  assert ("r_unused", "zero_hit") in diag_pairs
  assert ("r_multi_tsn", "over_match") not in diag_pairs
  assert ("r_drop_barker", "over_match") not in diag_pairs

  # SD mode: bare `source_id` override exempt from default over_match even on
  # multiple hits, while regex rule without `source_id` checks limit=1!
  sd_ov = PlaylistOverrides.from_rules(
    [
      {"id": "sd_sid", "source_id": "10108", "channel": "RDS.ca"},
      {"id": "sd_regex", "title_regex": "TSN.*", "channel": "TSN1.ca"},
    ],
    matcher.channels,
    matcher.feeds_by_key,
  )
  sd_ov.reset_diagnostics()
  imp = SdLineupImporter("CAN-0000001-X", matcher.taxonomy)
  assert (
    matcher.match(
      imp.parse({"stationID": "10108", "name": "RDS"}), overrides=sd_ov
    ).channel_id
    == "RDS.ca"
  )
  assert (
    matcher.match(
      imp.parse({"stationID": "10108", "name": "RDS HD"}), overrides=sd_ov
    ).channel_id
    == "RDS.ca"
  )
  matcher.match(
    imp.parse({"stationID": "201", "name": "TSN East"}), overrides=sd_ov
  )
  matcher.match(
    imp.parse({"stationID": "202", "name": "TSN West"}), overrides=sd_ov
  )
  sd_diags = sd_ov.build_diagnostics("sd_override", is_sd=True)
  sd_pairs = {(w.rule_id, w.kind) for w in sd_diags.warnings}
  assert ("sd_sid", "over_match") not in sd_pairs
  assert ("sd_regex", "over_match") in sd_pairs

  # Validation error cases on invalid override configs
  with pytest.raises(ValueError, match="unknown channel_id"):
    PlaylistOverrides.from_rules(
      [{"id": "bad", "title_regex": "x", "channel": "NoSuch.ca"}],
      matcher.channels,
      matcher.feeds_by_key,
    )
  with pytest.raises(ValueError, match="use replacement"):
    PlaylistOverrides.from_rules(
      [{"id": "bad_rep", "title_regex": "x", "channel": "OldCh.ca"}],
      matcher.channels,
      matcher.feeds_by_key,
    )
  with pytest.raises(ValueError, match="use `drop: true`"):
    PlaylistOverrides.from_rules(
      [{"id": "bad_dead", "title_regex": "x", "channel": "DeadCh.ca"}],
      matcher.channels,
      matcher.feeds_by_key,
    )
  with pytest.raises(ValueError, match="unknown feed"):
    PlaylistOverrides.from_rules(
      [{"id": "bad_feed", "title_regex": "x", "channel": "RDS.ca@NoFeed"}],
      matcher.channels,
      matcher.feeds_by_key,
    )
  with pytest.raises(ValueError, match="must be a boolean"):
    PlaylistOverrides.from_rules(
      [
        {
          "id": "bad_fb_type",
          "title_regex": "x",
          "channel": "RDS.ca",
          "fallback": "yes",
        }
      ],
      matcher.channels,
      matcher.feeds_by_key,
    )
  with pytest.raises(ValueError, match="cannot combine `drop: true`"):
    PlaylistOverrides.from_rules(
      [
        {
          "id": "bad_drop_fb",
          "title_regex": "x",
          "drop": True,
          "fallback": True,
        }
      ],
      matcher.channels,
      matcher.feeds_by_key,
    )

  # Fallback flag defaults to False and propagates on matched rules
  fb_ov = PlaylistOverrides.from_rules(
    [
      {"id": "norm_rds", "title_regex": "RDS", "channel": "RDS.ca"},
      {
        "id": "swap_tsn",
        "title_regex": "TSN\\s+One",
        "channel": "TSN1.ca",
        "fallback": True,
      },
    ],
    matcher.channels,
    matcher.feeds_by_key,
  )
  assert fb_ov.rules[0].fallback is False
  assert fb_ov.rules[1].fallback is True
  r_norm = matcher.match(prep.parse("CA", "CA FR: RDS"), overrides=fb_ov)
  r_swap = matcher.match(prep.parse("CA", "CA EN: TSN One"), overrides=fb_ov)
  assert r_norm.is_fallback is False
  assert r_swap.channel_id == "TSN1.ca" and r_swap.is_fallback is True


def test_three_band_matcher_sd_importer_and_logo_ranking() -> None:
  """Cover Bands 1-3, OTA callsign/subdiv, feed compat, and logo ranking."""
  matcher = make_test_matcher(
    raw_channels=[
      {
        "id": "GolfChannel.us",
        "name": "Golf",
        "country": "US",
        "categories": ["sports"],
      },
      {
        "id": "NBC.us",
        "name": "NBC",
        "country": "US",
        "categories": ["general"],
      },
      {
        "id": "CTV.ca",
        "name": "CTV",
        "country": "CA",
        "categories": ["general"],
      },
    ],
    raw_feeds=[
      {
        "channel": "GolfChannel.us",
        "id": "East",
        "name": "East",
        "is_main": True,
        "broadcast_area": ["c/US"],
        "languages": ["eng"],
      },
      {
        "channel": "GolfChannel.us",
        "id": "West",
        "name": "West",
        "is_main": False,
        "broadcast_area": ["c/US"],
        "languages": ["eng"],
      },
      {
        "channel": "GolfChannel.us",
        "id": "MontrealLocal",
        "name": "Montreal Local",
        "is_main": False,
        "broadcast_area": ["ct/Q340"],
        "languages": ["eng"],
      },
      {
        "channel": "NBC.us",
        "id": "WPTZDT1",
        "name": "WPTZ",
        "is_main": False,
        "broadcast_area": ["c/US"],
        "languages": ["eng"],
      },
      {
        "channel": "CTV.ca",
        "id": "CFCF",
        "name": "CTV Montreal",
        "is_main": False,
        "broadcast_area": ["s/CA-QC"],
        "languages": ["eng"],
      },
    ],
  )
  prep = build_default_preprocessor(matcher.taxonomy)

  # Band 1 + Band 3 language stripping
  assert matcher.match(prep.parse("US", "US: Golf")).band == "Band1"
  b3 = matcher.match(prep.parse("US", "US: The Golf Channel"))
  assert b3.status == "matched"
  assert b3.channel_id == "GolfChannel.us"
  assert b3.band == "Band3"

  # Feed compatibility checks
  assert matcher.feeds_compatible("GolfChannel.us", "East", "EastHD") is True
  assert matcher.feeds_compatible("GolfChannel.us", None, "West") is False
  assert (
    matcher.feeds_compatible("GolfChannel.us", None, "MontrealLocal") is False
  )
  assert matcher.feeds_compatible("GolfChannel.us", "East", "West") is False

  # Band 2 OTA affiliate callsign & subdivision matching + missing feed check
  imp_us = SdLineupImporter("USA-NY10001-X", matcher.taxonomy)
  q_wptz = imp_us.parse(
    {
      "stationID": "101",
      "name": "NBC 5",
      "callsign": "WPTZDT",
      "affiliate": "NBC",
      "broadcaster": {"city": "Plattsburgh", "state": "NY", "country": "USA"},
      "broadcastLanguage": ["en"],
    }
  )
  assert q_wptz.ota_affiliates is True
  assert q_wptz.subdivision_hint == "US-NY"
  r_nbc = matcher.match(q_wptz)
  assert r_nbc.status == "matched" and r_nbc.channel_id == "NBC.us"

  q_miss = imp_us.parse(
    {
      "stationID": "102",
      "name": "NBC Local",
      "callsign": "KXYZ",
      "affiliate": "NBC",
      "broadcaster": {"city": "Nowhere", "state": "NY", "country": "USA"},
      "broadcastLanguage": ["en"],
    }
  )
  assert matcher.match(q_miss).status == "missing_affiliate_feed"

  imp_ca = SdLineupImporter("CAN-0000001-X", matcher.taxonomy)
  q_ctv = imp_ca.parse(
    {
      "stationID": "103",
      "name": "CTV Local",
      "callsign": "CXYZ",
      "affiliate": "CTV",
      "broadcaster": {"city": "Montréal", "state": "QC", "country": "CAN"},
      "broadcastLanguage": ["en"],
    }
  )
  r_ctv = matcher.match(q_ctv)
  assert r_ctv.status == "matched"
  assert (r_ctv.channel_id, r_ctv.feed_id) == ("CTV.ca", "CFCF")

  # Direction parsing on cable query
  q_dir = imp_ca.parse(
    {
      "stationID": "104",
      "name": "Golf West HD",
      "callsign": "GOLFW",
      "broadcastLanguage": ["en"],
    }
  )
  assert "West" in q_dir.direction_tags and "HD" in q_dir.tech_tags

  # Logo ranking: strict tier (`sd > iptv_org > upstream`), PNG > SVG,
  # non-monochrome > monochrome, feed exactness, bounded area.
  logos: list[Any] = [
    LogoInfo(
      channel="GolfChannel.us",
      feed="East",
      in_use=True,
      tags=(),
      width=512,
      height=512,
      fmt="SVG",
      url="https://cdn.example/golf.svg",
    ),
    LogoInfo(
      channel="GolfChannel.us",
      feed="East",
      in_use=True,
      tags=("white",),
      width=512,
      height=512,
      fmt="PNG",
      url="https://cdn.example/golf-white.png",
    ),
    LogoInfo(
      channel="GolfChannel.us",
      feed=None,
      in_use=True,
      tags=(),
      width=512,
      height=512,
      fmt="PNG",
      url="https://cdn.example/golf-generic.png",
    ),
    LogoInfo(
      channel="GolfChannel.us",
      feed="East",
      in_use=True,
      tags=(),
      width=512,
      height=512,
      fmt="PNG",
      url="https://cdn.example/golf-color.png",
    ),
  ]
  assert (
    pick_fallback_logo_url(collect_station_logo_candidates(None, logos, "East"))
    == "https://cdn.example/golf-color.png"
  )
  # When `feed_id=None`, feedless logos are preferred; SD Gracenote strictly
  # outranks `iptv_org` regardless of area or `feed_exact`.
  matcher.logos_by_ch["GolfChannel.us"] = list(logos)
  assert [
    lg.url for lg in matcher.logos_for_channel("GolfChannel.us", None)
  ] == ["https://cdn.example/golf-generic.png"]
  sd_station = {
    "stationLogo": [
      {
        "URL": "https://sd.example/golf-sd.png",
        "width": 360,
        "height": 270,
        "category": "Dark",
      }
    ]
  }
  assert (
    pick_fallback_logo_url(
      collect_station_logo_candidates(sd_station, logos, "East")
    )
    == "https://sd.example/golf-sd.png"
  )
  assert (
    pick_fallback_logo_url(
      collect_station_logo_candidates(sd_station, logos, None)
    )
    == "https://sd.example/golf-sd.png"
  )


def _ch_payload(
  cid: str,
  name: str,
  country: str,
  *,
  alt_names: list[str] | None = None,
  network: str | None = None,
  closed: str | None = None,
  replaced_by: str | None = None,
) -> dict[str, Any]:
  return {
    "id": cid,
    "name": name,
    "alt_names": alt_names or [],
    "network": network,
    "country": country,
    "is_nsfw": False,
    "closed": closed,
    "replaced_by": replaced_by,
  }


def _fd_payload(
  cid: str,
  fid: str,
  name: str,
  languages: list[str],
  broadcast_area: list[str],
  *,
  is_main: bool = True,
) -> dict[str, Any]:
  return {
    "channel": cid,
    "id": fid,
    "name": name,
    "is_main": is_main,
    "broadcast_area": broadcast_area,
    "languages": languages,
  }


def _make_matcher_ext(
  raw_channels: list[dict[str, Any]],
  raw_feeds: list[dict[str, Any]],
  raw_channel_locales: list[dict[str, Any]] | None = None,
) -> ThreeBandMatcher:
  extra_countries = [
    {"code": "GR", "name": "Greece", "languages": ["ell"]},
    {"code": "KR", "name": "South Korea", "languages": ["kor"]},
    {"code": "CN", "name": "China", "languages": ["zho"]},
    {"code": "HK", "name": "Hong Kong", "languages": ["yue"]},
    {"code": "BR", "name": "Brazil", "languages": ["por"]},
    {"code": "TN", "name": "Tunisia", "languages": ["ara", "fra"]},
    {"code": "IL", "name": "Israel", "languages": ["heb", "eng", "fra"]},
    {"code": "CI", "name": "Ivory Coast", "languages": ["fra"]},
  ]
  extra_regions = [
    {"code": "AFR", "name": "Africa", "countries": ["CI", "TN"]},
  ]
  extra_langs = [
    {"code": "ell", "name": "Greek"},
    {"code": "kor", "name": "Korean"},
    {"code": "zho", "name": "Chinese"},
    {"code": "yue", "name": "Cantonese"},
    {"code": "por", "name": "Portuguese"},
    {"code": "pan", "name": "Punjabi"},
    {"code": "hin", "name": "Hindi"},
    {"code": "vie", "name": "Vietnamese"},
    {"code": "tgl", "name": "Tagalog"},
    {"code": "heb", "name": "Hebrew"},
  ]
  tax = IptvOrgTaxonomy.from_payloads(
    countries=[*MINI_IPTV_ORG_COUNTRIES, *extra_countries],
    regions=[*MINI_IPTV_ORG_REGIONS, *extra_regions],
    subdivisions=list(MINI_IPTV_ORG_SUBDIVISIONS),
    cities=list(MINI_IPTV_ORG_CITIES),
    languages=[*MINI_IPTV_ORG_LANGUAGES, *extra_langs],
  )
  lang_reg = LanguageStripRegistry.from_dir(default_languages_data_dir(), tax)
  return ThreeBandMatcher.from_payloads(
    tax=tax,
    lang_registry=lang_reg,
    raw_channels=raw_channels,
    raw_feeds=raw_feeds,
    raw_channel_locales=raw_channel_locales,
  )


def test_global_unambiguous_band1_and_guards() -> None:
  """Verify P1.2 global unambiguous lookup and all safety guardrails."""
  channels = [
    _ch_payload(
      "MezzoLive.fr", "Mezzo Live", "FR", alt_names=["Mezzo Live HD"]
    ),
    _ch_payload("4E.gr", "4E", "GR"),
    _ch_payload("TSNFake.gr", "TSN", "GR"),
    _ch_payload("ShortFast.fr", "FAST Box", "FR"),
    _ch_payload("CanalOnce.mx", "Canal Once", "MX"),
    _ch_payload("ONCE.kr", "Once", "KR"),
    _ch_payload("Pershyi.ua", "Pershyi", "UA", alt_names=["First"]),
    _ch_payload("CinemaOne.ph", "Cinema One", "PH"),
    _ch_payload("CinemaOneGlobal.ph", "Cinema One Global", "PH"),
    _ch_payload("MuseumTV.fr", "Museum TV", "FR"),
    _ch_payload("ShortClosed.gr", "4Z", "GR"),
    _ch_payload("ShortClosedOld.gr", "4Z", "GR", closed="2023-01-01"),
  ]
  feeds = [
    _fd_payload("MezzoLive.fr", "SD", "SD", ["eng", "fra"], ["c/FR"]),
    _fd_payload("4E.gr", "SD", "SD", ["ell"], ["c/GR"]),
    _fd_payload("TSNFake.gr", "SD", "SD", ["ell"], ["c/GR"]),
    _fd_payload("ShortFast.fr", "FAST", "FAST", ["fra"], ["c/FR"]),
    _fd_payload("CanalOnce.mx", "HD", "HD", ["spa"], ["c/MX"]),
    _fd_payload("ONCE.kr", "SD", "SD", ["kor"], ["c/KR"]),
    _fd_payload("Pershyi.ua", "SD", "SD", ["ukr"], ["c/UA"]),
    _fd_payload("CinemaOne.ph", "SD", "SD", ["tgl", "eng"], ["c/PH"]),
    _fd_payload("CinemaOneGlobal.ph", "SD", "SD", ["tgl", "eng"], ["c/PH"]),
    _fd_payload("MuseumTV.fr", "SD", "SD", ["fra"], ["c/FR"]),
    _fd_payload("ShortClosed.gr", "SD", "SD", ["ell"], ["c/GR"]),
  ]
  matcher = _make_matcher_ext(channels, feeds)
  imp = SdLineupImporter("CAN-1000000-X", matcher.taxonomy)

  # Global unambiguous lg=["en"] matches MezzoLive.fr and 2-char 4E.
  r_mezzo = matcher.match(
    imp.parse(
      {
        "stationID": "94045",
        "name": "Mezzo Live HD",
        "callsign": "MEZLVHD",
        "broadcastLanguage": ["en"],
      }
    )
  )
  assert r_mezzo.status == "matched"
  assert r_mezzo.channel_id == "MezzoLive.fr"

  r_4e = matcher.match(
    imp.parse(
      {
        "stationID": "90425",
        "name": "4E",
        "callsign": "4EGR",
        "broadcastLanguage": ["en"],
      }
    )
  )
  assert r_4e.status == "matched"
  assert r_4e.channel_id == "4E.gr"

  # 3-letter non-digit query ("TSN") is rejected by P1.2.
  r_tsn = matcher.match(
    imp.parse(
      {
        "stationID": "99901",
        "name": "TSN",
        "callsign": "TSN",
        "broadcastLanguage": ["en"],
      }
    )
  )
  assert r_tsn.status == "unmatched"

  # Short query ("4Z", len <= 3) with a CLOSED collision in L0/L1 abstains.
  r_4z = matcher.match(
    imp.parse(
      {
        "stationID": "99902",
        "name": "4Z",
        "callsign": "4ZGR",
        "broadcastLanguage": ["en"],
      }
    )
  )
  assert r_4z.status == "unmatched"

  # FAST-only target is excluded by global fast=False.
  r_fast = matcher.match(
    imp.parse(
      {
        "stationID": "99903",
        "name": "FAST Box",
        "callsign": "FASTBOX",
        "broadcastLanguage": ["en"],
      }
    )
  )
  assert r_fast.status == "unmatched"

  # Non-eng `Once` resolves after Band 3 to CanalOnce.mx (not ONCE.kr).
  r_once = matcher.match(
    imp.parse(
      {
        "stationID": "36139",
        "name": "Once",
        "callsign": "CANAL11",
        "broadcastLanguage": ["es"],
        "broadcaster": {"country": "MEX"},
      }
    )
  )
  assert r_once.status == "matched"
  assert r_once.channel_id == "CanalOnce.mx"

  # Without CanalOnce.mx in DB, `Once` (lang="spa") never binds ONCE.kr (kor).
  matcher_no_mx = _make_matcher_ext(
    [c for c in channels if c["id"] != "CanalOnce.mx"],
    [f for f in feeds if f["channel"] != "CanalOnce.mx"],
  )
  r_once_no_mx = matcher_no_mx.match(
    imp.parse(
      {
        "stationID": "36139",
        "name": "Once",
        "callsign": "CANAL11",
        "broadcastLanguage": ["es"],
        "broadcaster": {"country": "MEX"},
      }
    )
  )
  assert r_once_no_mx.status == "unmatched"

  # Single-word fallback `"First"` from `"First National"` is rejected.
  r_first = matcher.match(
    imp.parse(
      {
        "stationID": "89495",
        "name": "First National",
        "callsign": "1NAT",
        "broadcastLanguage": ["en"],
      }
    )
  )
  assert r_first.status == "unmatched"

  # Overseas-edition ambiguity guard: "Cinema One" abstains when
  # "Cinema One Global" exists outside pref_countries.
  r_cin = matcher.match(
    imp.parse(
      {
        "stationID": "46736",
        "name": "Cinema One",
        "callsign": "CINEONE",
        "broadcastLanguage": ["en"],
        "broadcaster": {"country": "USA"},
      }
    )
  )
  assert r_cin.status == "unmatched"

  # Non-compact protection: "MuseumTV" does not bind "Museum TV" globally.
  r_mus = matcher.match(
    imp.parse(
      {
        "stationID": "115163",
        "name": "MuseumTV",
        "callsign": "MUSEUM",
        "broadcastLanguage": ["en"],
      }
    )
  )
  assert r_mus.status == "unmatched"

  # allow_global_unambiguous=False (Side B default) skips global lookup.
  q_side_b = MatchQuery(
    category_name="CA| MUSIC",
    stream_name="Mezzo Live",
    raw_title="Mezzo Live",
    preferences=(BindingHint(country="CA", lang="eng", fast=False),),
    primary_country="CA",
    primary_has_lang=True,
    allow_global_unambiguous=False,
  )
  assert matcher.match(q_side_b).status == "unmatched"


def test_ota_3letter_us_cab_dt_tv_and_plus_brand_guards() -> None:
  """Verify P2.3–P2.5 OTA callsign handling and `+` streaming guard."""
  channels = [
    _ch_payload("CBS.us", "CBS", "US"),
    _ch_payload("ABC.us", "ABC", "US"),
    _ch_payload("TVA.ca", "TVA", "CA"),
    _ch_payload("CIITDT.ca", "CIIT-DT", "CA"),
    _ch_payload("WOTFTV261.us", "WOTF-TV 26.1", "US", alt_names=["WAPA-TV"]),
    _ch_payload("KeyFake.us", "KEY", "US"),
  ]
  feeds = [
    _fd_payload("CBS.us", "WWJTV", "WWJ-TV", ["eng"], ["c/US"]),
    _fd_payload("CBS.us", "WCBS", "WCBS-TV", ["eng"], ["c/US"], is_main=False),
    _fd_payload("ABC.us", "WXYZTV", "WXYZ-TV", ["eng"], ["c/US"]),
    _fd_payload("ABC.us", "WABC", "WABC-TV", ["eng"], ["c/US"], is_main=False),
    _fd_payload("TVA.ca", "CFERDT", "CFER-DT", ["fra"], ["c/CA"]),
    _fd_payload(
      "TVA.ca", "CFTMDT", "CFTM-DT", ["fra"], ["c/CA"], is_main=False
    ),
    _fd_payload("CIITDT.ca", "HD", "HD", ["eng"], ["c/CA"]),
    _fd_payload("WOTFTV261.us", "HD", "HD", ["eng"], ["c/US"]),
    _fd_payload("KeyFake.us", "SD", "SD", ["eng"], ["c/US"]),
  ]
  matcher = _make_matcher_ext(channels, feeds)
  imp = SdLineupImporter("CAN-1000000-X", matcher.taxonomy)

  # P2.3: 3-letter US callsign with DT suffix resolves WWJ-DT -> CBS.us@WWJTV.
  r_wwj = matcher.match(
    imp.parse(
      {
        "stationID": "20376",
        "name": "WWJ-DT",
        "callsign": "WWJDT",
        "affiliate": "CBS",
        "broadcastLanguage": ["en"],
        "broadcaster": {"city": "Southfield", "state": "MI", "country": "USA"},
      }
    )
  )
  assert r_wwj.status == "matched"
  assert (r_wwj.channel_id, r_wwj.feed_id) == ("CBS.us", "WWJTV")

  # P2.3 guard: bare 3-letter words do not emit OTA hints without city/aff.
  for cs in ("KEY", "WIN", "KFC"):
    q_word = imp.parse(
      {
        "stationID": f"900_{cs}",
        "name": f"{cs} Lifestyle",
        "callsign": cs,
        "broadcastLanguage": ["en"],
      }
    )
    assert q_word.ota_affiliates is False
    assert q_word.callsign_hints == ()

  # P2.4: CAB suffix resolves WXYZCAB -> WXYZTV and CFERCAB -> CFERDT.
  r_wxyz = matcher.match(
    imp.parse(
      {
        "stationID": "77560",
        "name": "WXYZ CABLE (HD)",
        "callsign": "WXYZCAB",
        "affiliate": "ABC",
        "broadcastLanguage": ["en"],
        "broadcaster": {"city": "Southfield", "state": "MI", "country": "USA"},
      }
    )
  )
  assert (r_wxyz.channel_id, r_wxyz.feed_id) == ("ABC.us", "WXYZTV")

  r_cfer = matcher.match(
    imp.parse(
      {
        "stationID": "75013",
        "name": "CFER Cable Feed",
        "callsign": "CFERCAB",
        "affiliate": "TVA",
        "broadcastLanguage": ["fr-CA"],
      }
    )
  )
  assert (r_cfer.channel_id, r_cfer.feed_id) == ("TVA.ca", "CFERDT")

  # P2.5: standalone bare callsign CIIT probes primary CIIT-DT -> CIITDT.ca.
  r_ciit = matcher.match(
    imp.parse(
      {
        "stationID": "17344",
        "name": "CIIT",
        "callsign": "CIIT",
        "broadcastLanguage": ["en"],
        "broadcaster": {"city": "Winnipeg", "state": "MB", "country": "CAN"},
      }
    )
  )
  assert (r_ciit.channel_id, r_ciit.feed_id) == ("CIITDT.ca", "HD")

  # Streaming brand `+` guard: "WAPA+" never probes WAPA-tv alt name.
  q_wapa = MatchQuery(
    category_name="US| AT&T",
    stream_name="AT&T: WAPA+",
    raw_title="WAPA+",
    preferences=(BindingHint(country="US", lang="eng", fast=False),),
    primary_country="US",
    primary_has_lang=True,
    ota_affiliates=True,
    allow_global_unambiguous=False,
  )
  assert matcher.match(q_wapa).status == "unmatched"


def test_lineup_importer_tz_4k_glued_res_and_lang_mods() -> None:
  """Verify P3.6–P3.8 normalization, feed picking, and fallback preservation."""
  channels = [
    _ch_payload("Sportsnet.ca", "Sportsnet", "CA"),
    _ch_payload("StingrayNaturescape.ca", "Stingray Naturescape", "CA"),
    _ch_payload("StingrayFestival4K.ca", "Stingray Festival 4K", "CA"),
    _ch_payload(
      "SuperEcran2.ca", "Super Ecran 2", "CA", alt_names=["Super Écran 2"]
    ),
    _ch_payload("DorcelTVCanada.ca", "Dorcel TV Canada", "CA"),
    _ch_payload("Cinemax.us", "Cinemax", "US"),
    _ch_payload("LasEstrellas.mx", "Las Estrellas", "MX"),
  ]
  feeds = [
    _fd_payload("Sportsnet.ca", "East", "East", ["eng"], ["c/CA"]),
    _fd_payload(
      "Sportsnet.ca", "West", "West", ["eng"], ["c/CA"], is_main=False
    ),
    _fd_payload("Sportsnet.ca", "4K", "4K", ["eng"], ["c/CA"], is_main=False),
    _fd_payload("StingrayNaturescape.ca", "SD", "SD", ["fra", "eng"], ["c/CA"]),
    _fd_payload("StingrayFestival4K.ca", "4K", "4K", ["eng"], ["c/CA"]),
    _fd_payload("SuperEcran2.ca", "SD", "SD", ["fra"], ["c/CA"]),
    _fd_payload("DorcelTVCanada.ca", "SD", "SD", ["eng", "fra"], ["c/CA"]),
    _fd_payload("Cinemax.us", "HDEast", "HD East", ["eng", "spa"], ["c/US"]),
    _fd_payload("LasEstrellas.mx", "SD", "SD", ["spa"], ["c/MX"]),
  ]
  matcher = _make_matcher_ext(channels, feeds)
  imp = SdLineupImporter("CAN-1000000-X", matcher.taxonomy)

  # P3.6: MST TZ abbrev -> Mountain -> West fallback.
  r_snw = matcher.match(
    imp.parse(
      {
        "stationID": "18800",
        "name": "Sportsnet MST",
        "callsign": "SNW",
        "broadcastLanguage": ["en"],
      }
    )
  )
  assert (r_snw.channel_id, r_snw.feed_id) == ("Sportsnet.ca", "West")

  # P3.6: paren whitespace cleanup `(French HD)` -> `(French)` + AST strip.
  q_amb = imp.parse(
    {
      "stationID": "91003",
      "name": "Stingray Ambiance AST (French HD)",
      "callsign": "STGAMB",
      "broadcastLanguage": ["fr-CA"],
    }
  )
  assert q_amb.raw_title == "Stingray Ambiance AST (French)"
  assert "Atlantic" in q_amb.direction_tags
  assert "Stingray Ambiance" in q_amb.fallback_titles

  # P3.7: 4K brand preserved first; simulcasts fall back to stripped + 4K feed.
  r_fest = matcher.match(
    imp.parse(
      {
        "stationID": "106794",
        "name": "Stingray Festival 4K",
        "callsign": "FEST4K",
        "broadcastLanguage": ["en"],
      }
    )
  )
  assert (r_fest.channel_id, r_fest.feed_id) == ("StingrayFestival4K.ca", "4K")

  q_sn4k = imp.parse(
    {
      "stationID": "99910",
      "name": "Sportsnet 4K",
      "callsign": "SN4K",
      "broadcastLanguage": ["en"],
    }
  )
  assert q_sn4k.raw_title == "Sportsnet 4K"
  assert "Sportsnet" in q_sn4k.fallback_titles
  assert q_sn4k.tech_tags == ("4K",)
  r_sn4k = matcher.match(q_sn4k)
  assert r_sn4k.channel_id == "Sportsnet.ca"

  # P3.8: glued HD2 extracts HD and normalizes raw_title -> "Super Écran 2".
  q_ecr = imp.parse(
    {
      "stationID": "69287",
      "name": "Super Écran HD2",
      "callsign": "ECRNHD2",
      "broadcastLanguage": ["fr-CA"],
    }
  )
  assert q_ecr.raw_title == "Super Écran 2"
  assert q_ecr.tech_tags == ("HD",)
  assert matcher.match(q_ecr).channel_id == "SuperEcran2.ca"

  # P3.8: pre-paren language modifier ("FRENCH (CANADA)") hits DorcelTVCanada,
  # while trailing "Spanish" in "Cinemax Spanish HD" never strips to Cinemax.us.
  r_dorcel = matcher.match(
    imp.parse(
      {
        "stationID": "80771",
        "name": "DORCEL TV HD FRENCH (CANADA)",
        "callsign": "DRCLFHD",
        "broadcastLanguage": ["fr-CA"],
      }
    )
  )
  assert r_dorcel.channel_id == "DorcelTVCanada.ca"

  q_cmax = imp.parse(
    {
      "stationID": "59965",
      "name": "Cinemax Spanish HD",
      "callsign": "CMAXHD",
      "broadcastLanguage": ["en", "es"],
    }
  )
  assert "Cinemax" not in q_cmax.fallback_titles
  assert matcher.match(q_cmax).status == "unmatched"

  # Overseas safety: International / Internacional never stripped in fallbacks.
  r_est = matcher.match(
    imp.parse(
      {
        "stationID": "106484",
        "name": "Las Estrellas Internacional",
        "callsign": "ESTRECA",
        "broadcastLanguage": ["es"],
        "broadcaster": {"country": "MEX"},
      }
    )
  )
  assert r_est.status == "unmatched"


def test_conjunction_amp_plus_equivalence() -> None:
  """Verify P4.9 `&` <-> ` + ` equivalence without altering `+` or `+1`."""
  channels = [
    _ch_payload("SaltPlusLightTelevision.ca", "Salt + Light Television", "CA"),
    _ch_payload("DisneyPlus.us", "Disney+", "US"),
  ]
  feeds = [
    _fd_payload("SaltPlusLightTelevision.ca", "SD", "SD", ["eng"], ["c/CA"]),
    _fd_payload("DisneyPlus.us", "SD", "SD", ["eng"], ["c/US"]),
  ]
  matcher = _make_matcher_ext(channels, feeds)
  imp = SdLineupImporter("CAN-1000000-X", matcher.taxonomy)

  r_sl = matcher.match(
    imp.parse(
      {
        "stationID": "104191",
        "name": "Salt & Light Television HD",
        "callsign": "SLTV",
        "broadcastLanguage": ["en"],
      }
    )
  )
  assert r_sl.channel_id == "SaltPlusLightTelevision.ca"

  assert folded_norm("Disney+") == "disney plus"
  assert folded_norm("Channel +1") == "channel +1"
  assert matcher._conjunction_alt_title("Disney+") is None
  assert matcher._conjunction_alt_title("Channel + 1") is None


def test_band3_latin_fallback_and_single_pass_guards() -> None:
  """Verify P4.10 ASCII-Latin fallback plus single-pass and 1-word guards."""
  channels = [
    _ch_payload("ATNAasthaTV.ca", "ATN Aastha TV", "CA"),
    _ch_payload("ATNPunjabi.ca", "ATN Punjabi", "CA"),
    _ch_payload("SaigonTV.us", "Saigon TV", "US"),
    _ch_payload("HunanTV.cn", "Hunan TV", "CN"),
    _ch_payload("HOY78.hk", "HOY 78", "HK"),
    _ch_payload(
      "iCABLENews.hk",
      "i-CABLE News Channel",
      "HK",
      closed="2023-06-01",
      replaced_by="HOY78.hk",
    ),
  ]
  feeds = [
    _fd_payload("ATNAasthaTV.ca", "SD", "SD", ["hin"], ["c/CA"]),
    _fd_payload("ATNPunjabi.ca", "SD", "SD", ["pan"], ["c/CA"]),
    _fd_payload("SaigonTV.us", "SD", "SD", ["vie"], ["c/US"]),
    _fd_payload("HunanTV.cn", "SD", "SD", ["zho"], ["c/CN"]),
    _fd_payload("HOY78.hk", "SD", "SD", ["yue"], ["c/HK"]),
    _fd_payload("iCABLENews.hk", "SD", "SD", ["yue"], ["c/HK"]),
  ]
  matcher = _make_matcher_ext(channels, feeds)
  imp = SdLineupImporter("CAN-1000000-X", matcher.taxonomy)

  r_aastha = matcher.match(
    imp.parse(
      {
        "stationID": "86766",
        "name": "ATN Aastha",
        "callsign": "ATNAASTHA",
        "broadcastLanguage": ["hi"],
        "broadcaster": {"country": "CAN"},
      }
    )
  )
  assert r_aastha.channel_id == "ATNAasthaTV.ca"

  r_punj = matcher.match(
    imp.parse(
      {
        "stationID": "86301",
        "name": "ATN Punjabi TV",
        "callsign": "ATNPUNJ",
        "broadcastLanguage": ["pa"],
        "broadcaster": {"country": "CAN"},
      }
    )
  )
  assert r_punj.channel_id == "ATNPunjabi.ca"

  r_hk = matcher.match(
    imp.parse(
      {
        "stationID": "78910",
        "name": "i-CABLE News",
        "callsign": "ICABLEN",
        "broadcastLanguage": ["yue"],
        "broadcaster": {"country": "HKG"},
      }
    )
  )
  assert r_hk.channel_id == "HOY78.hk"

  # Single-pass guard: "Saigon Broadcasting Network" (2 trailing nouns) must
  # not double-strip to "Saigon" and falsely bind SaigonTV.us.
  r_saigon = matcher.match(
    imp.parse(
      {
        "stationID": "30324",
        "name": "Saigon Broadcasting Network",
        "callsign": "SBN",
        "broadcastLanguage": ["vi"],
        "broadcaster": {"country": "USA"},
      }
    )
  )
  assert r_saigon.status == "unmatched"

  # Single-word fallback guard on Latin fallback: "Hunan Canada" -> "Hunan"
  # must not strip in symmetric Band 3 to collide with domestic HunanTV.cn.
  r_hunan = matcher.match(
    imp.parse(
      {
        "stationID": "95643",
        "name": "Hunan Canada",
        "callsign": "HUNANC",
        "broadcastLanguage": ["zh"],
        "broadcaster": {"country": "CHN"},
      }
    )
  )
  assert r_hunan.status == "unmatched"


def test_channel_locales_native_lookup_and_collision_precedence() -> None:
  """Verify localized names index at alt tier without mutating ChannelInfo."""
  channels = [
    _ch_payload("Cinemax.us", "Cinemax", "US"),
    _ch_payload("CinemaxLatino.us", "Cinemax Latino", "US"),
    _ch_payload("TeletoonFrench.ca", "Teletoon French", "CA"),
    _ch_payload(
      "CartoonNetwork.ca", "Cartoon Network", "CA", alt_names=["Teletoon"]
    ),
    _ch_payload("ElWatania1.tn", "El Watania 1", "TN"),
    _ch_payload("SeriesPlus.ca", "Series Plus", "CA"),
  ]
  feeds = [
    _fd_payload("Cinemax.us", "East", "East", ["eng"], ["c/US"]),
    _fd_payload("CinemaxLatino.us", "SD", "SD", ["spa"], ["c/US"]),
    _fd_payload("TeletoonFrench.ca", "SD", "SD", ["fra"], ["c/CA"]),
    _fd_payload("CartoonNetwork.ca", "East", "East", ["eng"], ["c/CA"]),
    _fd_payload("ElWatania1.tn", "SD", "SD", ["ara"], ["c/TN"]),
    _fd_payload("SeriesPlus.ca", "East", "East", ["fra"], ["c/CA"]),
    _fd_payload(
      "SeriesPlus.ca", "West", "West", ["fra"], ["c/CA"], is_main=False
    ),
  ]
  locales = [
    {
      "channel": "CinemaxLatino.us",
      "locale": "es",
      "name": "Cinemáx",
      "alt_names": ["Cine Max ES"],
    },
    {
      "channel": "TeletoonFrench.ca",
      "locale": "fr",
      "name": "Télétoon French",
      "alt_names": ["Télétoon"],
    },
    {
      "channel": "ElWatania1.tn",
      "locale": "fr",
      "name": "Télévision Tunisienne 1",
      "alt_names": [],
    },
    {
      "channel": "SeriesPlus.ca",
      "locale": "fr",
      "name": "Séries Plus TV",
      "alt_names": ["Zapping Plus Télé"],
    },
    {
      "channel": "MissingChannel.us",
      "locale": "es",
      "name": "Ignored Orphan",
      "alt_names": [],
    },
  ]
  matcher = _make_matcher_ext(channels, feeds, raw_channel_locales=locales)

  # Original ChannelInfo.alt_names stays pure; ChannelLocaleInfo preserved.
  assert matcher.channels["CinemaxLatino.us"].alt_names == ()
  assert matcher.channels["TeletoonFrench.ca"].alt_names == ()
  assert len(matcher.channel_locales["CinemaxLatino.us"]) == 1
  assert matcher.channel_locales["CinemaxLatino.us"][0].locale == "es"
  assert "MissingChannel.us" not in matcher.channel_locales

  # Primary English name wins over folded localized primary name.
  r_cmax_en = matcher.match(
    MatchQuery(
      category_name="US",
      stream_name="Cinemax",
      raw_title="Cinemax",
      preferences=(BindingHint(country="US", lang="eng"),),
      primary_country="US",
      primary_has_lang=True,
    )
  )
  assert (r_cmax_en.channel_id, r_cmax_en.step) == (
    "Cinemax.us",
    "L0_exact_primary_active",
  )

  # Exact accented localized primary name matches at L1_exact_alt.
  r_cmax_es = matcher.match(
    MatchQuery(
      category_name="US",
      stream_name="Cinemáx",
      raw_title="Cinemáx",
      preferences=(
        BindingHint(country="US", lang="eng"),
        BindingHint(country="US", lang="spa"),
      ),
      primary_country="US",
      primary_has_lang=True,
    )
  )
  assert (r_cmax_es.channel_id, r_cmax_es.step) == (
    "CinemaxLatino.us",
    "L1_exact_alt_active",
  )

  # Compact localized alt name matches at L3_compact_alt.
  r_cmax_cp = matcher.match(
    MatchQuery(
      category_name="US",
      stream_name="CineMaxES",
      raw_title="CineMaxES",
      preferences=(BindingHint(country="US", lang="spa"),),
      primary_country="US",
      primary_has_lang=True,
    )
  )
  assert (r_cmax_cp.channel_id, r_cmax_cp.step) == (
    "CinemaxLatino.us",
    "L3_compact_alt_active",
  )

  # Accented Télétoon vs ASCII Teletoon disambiguation.
  r_toon_fr = matcher.match(
    MatchQuery(
      category_name="CA FR",
      stream_name="Télétoon",
      raw_title="Télétoon",
      preferences=(BindingHint(country="CA", lang="fra"),),
      primary_country="CA",
      primary_has_lang=True,
    )
  )
  assert r_toon_fr.channel_id == "TeletoonFrench.ca"

  r_toon_en = matcher.match(
    MatchQuery(
      category_name="CA EN",
      stream_name="Teletoon",
      raw_title="Teletoon",
      preferences=(BindingHint(country="CA", lang="eng"),),
      primary_country="CA",
      primary_has_lang=True,
    )
  )
  assert r_toon_en.channel_id == "CartoonNetwork.ca"

  # Cross-locale exonym matches regardless of feed broadcast language.
  r_tn = matcher.match(
    MatchQuery(
      category_name="FR",
      stream_name="Télévision Tunisienne 1",
      raw_title="Télévision Tunisienne 1",
      preferences=(BindingHint(country="TN"),),
      primary_country="TN",
    )
  )
  assert r_tn.channel_id == "ElWatania1.tn"

  # Band 2 <channel> <feed> combined index uses localized names.
  r_b2 = matcher.match(
    MatchQuery(
      category_name="CA FR",
      stream_name="Séries Plus TV West",
      raw_title="Séries Plus TV West",
      preferences=(BindingHint(country="CA", lang="fra"),),
      primary_country="CA",
      primary_has_lang=True,
    )
  )
  assert (r_b2.channel_id, r_b2.feed_id, r_b2.band) == (
    "SeriesPlus.ca",
    "West",
    "Band2",
  )

  # Symmetric Band 3 strips trailing media nouns off localized names.
  r_sym = matcher.match(
    MatchQuery(
      category_name="CA FR",
      stream_name="Zapping Plus",
      raw_title="Zapping Plus",
      preferences=(BindingHint(country="CA", lang="fra"),),
      primary_country="CA",
      primary_has_lang=True,
    )
  )
  assert (r_sym.channel_id, r_sym.band, r_sym.step) == (
    "SeriesPlus.ca",
    "Band3",
    "B3_sym_fra_trail_media_active",
  )


def test_band3_lang_qualified_parent_brand_and_guards() -> None:
  """Verify Band 3 language-qualified parent-brand resolution and guards."""
  channels = [
    _ch_payload("EuronewsEnglish.fr", "Euronews English", "FR"),
    _ch_payload("EuronewsFrench.fr", "Euronews French", "FR"),
    _ch_payload("CGTNFrench.cn", "CGTN French", "CN"),
    _ch_payload("AfricanewsFrench.fr", "Africanews French", "FR"),
    _ch_payload("i24NEWSFrench.il", "i24NEWS French", "IL"),
    _ch_payload("GhostNetSpanish.us", "GhostNet Spanish", "US"),
    _ch_payload("LegacyNews.fr", "Legacy News", "FR", closed="2024-01-01"),
    _ch_payload("LegacyNewsFrench.fr", "Legacy News French", "FR"),
    _ch_payload("DupBrandOne.us", "Dup Brand English", "US"),
    _ch_payload("DupBrandTwo.us", "Dup Brand English", "US"),
    _ch_payload("TVEnglish.fr", "TV English", "FR"),
    _ch_payload(
      "AltOnly.fr", "Other Brand", "FR", alt_names=["AltOnly French"]
    ),
    _ch_payload("DoubleLang.fr", "Sample English English", "FR"),
  ]
  feeds = [
    _fd_payload("EuronewsEnglish.fr", "HD", "HD", ["eng"], ["r/NORAM"]),
    _fd_payload("EuronewsFrench.fr", "HD", "HD", ["fra"], ["c/FR"]),
    _fd_payload("CGTNFrench.cn", "SD", "SD", ["fra"], ["c/FR"]),
    _fd_payload("AfricanewsFrench.fr", "SD", "SD", ["fra"], ["r/AFR"]),
    _fd_payload("i24NEWSFrench.il", "SD", "SD", ["fra"], ["c/IL"]),
    _fd_payload("GhostNetSpanish.us", "SD", "SD", ["spa"], ["c/US"]),
    _fd_payload("LegacyNews.fr", "SD", "SD", ["fra"], ["c/FR"]),
    _fd_payload("LegacyNewsFrench.fr", "SD", "SD", ["fra"], ["c/FR"]),
    _fd_payload("DupBrandOne.us", "SD", "SD", ["eng"], ["c/US"]),
    _fd_payload("DupBrandTwo.us", "SD", "SD", ["eng"], ["c/US"]),
    _fd_payload("TVEnglish.fr", "SD", "SD", ["eng"], ["c/FR"]),
    _fd_payload("AltOnly.fr", "SD", "SD", ["fra"], ["c/FR"]),
    _fd_payload("DoubleLang.fr", "SD", "SD", ["eng"], ["c/FR"]),
  ]
  matcher = _make_matcher_ext(channels, feeds)

  # Direct tier match (FR + eng / CA+FR + fra / global fra fallback)
  r_en = matcher.match(
    MatchQuery(
      category_name="FR",
      stream_name="Euronews",
      raw_title="Euronews",
      preferences=(BindingHint(country="FR", lang="eng"),),
      primary_country="FR",
      primary_has_lang=True,
    )
  )
  assert (r_en.channel_id, r_en.band, r_en.step) == (
    "EuronewsEnglish.fr",
    "Band3",
    "B3_lang_qual:L2_folded_primary_active",
  )

  r_fr = matcher.match(
    MatchQuery(
      category_name="CA FR",
      stream_name="euronews",
      raw_title="euronews",
      preferences=(
        BindingHint(country="CA", lang="fra"),
        BindingHint(country="FR", lang="fra"),
      ),
      primary_country="CA",
      primary_has_lang=True,
    )
  )
  assert (r_fr.channel_id, r_fr.feed_id) == ("EuronewsFrench.fr", "HD")

  r_cgtn = matcher.match(
    MatchQuery(
      category_name="CA FR",
      stream_name="CGTN",
      raw_title="CGTN",
      preferences=(
        BindingHint(country="CA", lang="fra"),
        BindingHint(lang="fra"),
      ),
      primary_country="CA",
      primary_has_lang=True,
    )
  )
  assert r_cgtn.channel_id == "CGTNFrench.cn"

  # Compact multi-word match ("Africa News" -> AfricanewsFrench.fr)
  r_af = matcher.match(
    MatchQuery(
      category_name="AF",
      stream_name="AFRICA NEWS",
      raw_title="AFRICA NEWS",
      preferences=(BindingHint(region="AFR", lang="fra"),),
      primary_region="AFR",
      primary_has_lang=True,
    )
  )
  assert (r_af.channel_id, r_af.step) == (
    "AfricanewsFrench.fr",
    "B3_lang_qual:L3_compact_primary_active",
  )

  r_i24 = matcher.match(
    MatchQuery(
      category_name="FR",
      stream_name="I24 NEWS",
      raw_title="I24 NEWS",
      preferences=(BindingHint(lang="fra"),),
      primary_has_lang=True,
    )
  )
  assert r_i24.channel_id == "i24NEWSFrench.il"

  # Regional broadcast_area fallback (US+eng -> EuronewsEnglish.fr via r/NORAM)
  r_reg = matcher.match(
    MatchQuery(
      category_name="US",
      stream_name="US: EURONEWS",
      raw_title="EURONEWS",
      preferences=(
        BindingHint(country="US", lang="eng"),
        BindingHint(country="US", lang="spa"),
      ),
      primary_country="US",
      primary_has_lang=True,
    )
  )
  assert (r_reg.channel_id, r_reg.step) == (
    "EuronewsEnglish.fr",
    "B3_lang_qual:reg_ba:L2_folded_primary_active",
  )

  # Bilingual p0_lang guard: English query never probes Spanish sibling.
  r_guard_lang = matcher.match(
    MatchQuery(
      category_name="US",
      stream_name="GhostNet",
      raw_title="GhostNet",
      preferences=(
        BindingHint(country="US", lang="eng"),
        BindingHint(country="US", lang="spa"),
      ),
      primary_country="US",
      primary_has_lang=True,
    )
  )
  assert r_guard_lang.status == "unmatched"

  # Closed bare channel guard: Band 1 short-circuits on the closed record
  # instead of falling through to the active language sibling.
  r_closed = matcher.match(
    MatchQuery(
      category_name="FR",
      stream_name="Legacy News",
      raw_title="Legacy News",
      preferences=(BindingHint(country="FR", lang="fra"),),
      primary_country="FR",
      primary_has_lang=True,
    )
  )
  assert (r_closed.channel_id, r_closed.band, r_closed.step) == (
    "LegacyNews.fr",
    "Band1",
    "L0_exact_primary_closed",
  )
  assert _resolve_entry_match(matcher, r_closed, dropped=False) == (
    "unmatched",
    None,
    None,
  )

  # Ambiguity guard: two matching primary names stay unmatched.
  r_amb = matcher.match(
    MatchQuery(
      category_name="US",
      stream_name="Dup Brand",
      raw_title="Dup Brand",
      preferences=(BindingHint(country="US", lang="eng"),),
      primary_country="US",
      primary_has_lang=True,
    )
  )
  assert r_amb.status == "unmatched"

  # Short-title (< 3 chars), already-suffixed, and primary-only guards.
  assert (
    matcher.match(
      MatchQuery(
        category_name="FR",
        stream_name="TV",
        raw_title="TV",
        preferences=(BindingHint(country="FR", lang="eng"),),
        primary_country="FR",
        primary_has_lang=True,
      )
    ).status
    == "unmatched"
  )
  assert (
    matcher.match(
      MatchQuery(
        category_name="FR",
        stream_name="Sample English",
        raw_title="Sample English",
        preferences=(BindingHint(country="FR", lang="eng"),),
        primary_country="FR",
        primary_has_lang=True,
      )
    ).status
    == "unmatched"
  )
  assert (
    matcher.match(
      MatchQuery(
        category_name="FR",
        stream_name="AltOnly",
        raw_title="AltOnly",
        preferences=(BindingHint(country="FR", lang="fra"),),
        primary_country="FR",
        primary_has_lang=True,
      )
    ).status
    == "unmatched"
  )


def test_home_country_fallback_precedence() -> None:
  """Verify home-country fallback matches win over neighbor alt names."""
  channels = [
    _ch_payload("CMT.ca", "CMT", "CA"),
    _ch_payload("CMT.us", "CMT", "US", alt_names=["Country Music Television"]),
  ]
  feeds = [
    _fd_payload("CMT.ca", "SD", "SD", ["eng"], ["c/CA"]),
    _fd_payload("CMT.us", "SD", "SD", ["eng"], ["c/US"]),
  ]
  matcher = _make_matcher_ext(channels, feeds)
  res = matcher.match(
    MatchQuery(
      category_name="CA",
      stream_name="Country Music Television (CMT)",
      raw_title="Country Music Television (CMT)",
      fallback_titles=("Country Music Television", "CMT"),
      preferences=(
        BindingHint(country="CA", lang="eng"),
        BindingHint(country="US", lang="eng"),
      ),
      primary_country="CA",
      primary_has_lang=True,
    )
  )
  assert (res.channel_id, res.feed_id, res.band, res.step) == (
    "CMT.ca",
    "SD",
    "Band1",
    "opt_strip:L0_exact_primary_active",
  )


def test_channel_locales_strip_dedup_closed_and_replaced_without_date() -> None:
  """Verify locale-specific stripping, dedup, closed guard, and rebrands."""
  channels = [
    _ch_payload("Aurora.us", "Aurora Main", "US", alt_names=["aurora hd"]),
    _ch_payload(
      "LegacyLoc.fr",
      "Legacy Loc",
      "FR",
      closed="2024-06-01",
      replaced_by="ModernLoc.fr",
    ),
    _ch_payload("ModernLoc.fr", "Modern Loc", "FR"),
    _ch_payload(
      "DeadLoc.es",
      "Dead Loc",
      "ES",
      closed="2024-01-01",
    ),
    _ch_payload(
      "NoDateOld.in",
      "No Date Old",
      "IN",
      closed=None,
      replaced_by="Successor.in",
    ),
    _ch_payload("Successor.in", "Successor TV", "IN"),
  ]
  feeds = [
    _fd_payload("Aurora.us", "SD", "SD", ["eng"], ["c/US", "c/MX"]),
    _fd_payload("LegacyLoc.fr", "SD", "SD", ["fra"], ["c/FR"]),
    _fd_payload("ModernLoc.fr", "SD", "SD", ["fra"], ["c/FR"]),
    _fd_payload("DeadLoc.es", "SD", "SD", ["spa"], ["c/ES"]),
    _fd_payload("NoDateOld.in", "SD", "SD", ["eng"], ["c/IN"]),
    _fd_payload("Successor.in", "SD", "SD", ["eng"], ["c/IN"]),
  ]
  locales = [
    {
      "channel": "Aurora.us",
      "locale": "es",
      "name": "Aurora Cadena",
      "alt_names": ["AURORA HD", "Aurora Main"],
    },
    {
      "channel": "LegacyLoc.fr",
      "locale": "fr",
      "name": "Ancienne Chaîne",
      "alt_names": [],
    },
    {
      "channel": "DeadLoc.es",
      "locale": "es",
      "name": "Cerrado Cadena",
      "alt_names": [],
    },
  ]
  matcher = _make_matcher_ext(channels, feeds, raw_channel_locales=locales)

  # Locale-specific Spanish strip profile indexes English-feed channel name.
  r_sym = matcher.match(
    MatchQuery(
      category_name="MX",
      stream_name="Aurora",
      raw_title="Aurora",
      preferences=(BindingHint(country="MX"),),
      primary_country="MX",
    )
  )
  assert (r_sym.channel_id, r_sym.band, r_sym.step) == (
    "Aurora.us",
    "Band3",
    "B3_sym_spa_trail_media_active",
  )
  assert (
    matcher._sym_idx[(ChannelStatusGroup.ACTIVE, "eng", "trail_media")].get(
      "aurora"
    )
    is None
  )

  # Case-insensitive dedup keeps localized duplicate out of Band 3/Band 1 dupes.
  sym_hits = matcher._sym_idx[(ChannelStatusGroup.ACTIVE, "spa", "trail_media")]
  assert "Aurora.us" in sym_hits.get("aurora", set())
  assert matcher._idx[(ChannelStatusGroup.ACTIVE, "L1_exact_alt")].get(
    "aurora hd", set()
  ) == {"Aurora.us"}
  assert (
    "aurora main"
    not in matcher._idx[(ChannelStatusGroup.ACTIVE, "L1_exact_alt")]
  )

  # REPLACED channel localized name resolves forward to active replacement.
  r_rep = matcher.match(
    MatchQuery(
      category_name="FR",
      stream_name="Ancienne Chaîne",
      raw_title="Ancienne Chaîne",
      preferences=(BindingHint(country="FR", lang="fra"),),
      primary_country="FR",
      primary_has_lang=True,
    )
  )
  assert (r_rep.channel_id, r_rep.band, r_rep.step) == (
    "ModernLoc.fr",
    "Band1",
    "L1_exact_alt_replaced",
  )

  # CLOSED (non-replaced) localized name short-circuits in Band 1 and stays
  # out of Band 3 symmetric index.
  r_closed_exact = matcher.match(
    MatchQuery(
      category_name="ES",
      stream_name="Cerrado Cadena",
      raw_title="Cerrado Cadena",
      preferences=(BindingHint(country="ES", lang="spa"),),
      primary_country="ES",
      primary_has_lang=True,
    )
  )
  assert (
    r_closed_exact.channel_id,
    r_closed_exact.band,
    r_closed_exact.step,
  ) == (
    "DeadLoc.es",
    "Band1",
    "L1_exact_alt_closed",
  )
  r_closed_sym = matcher.match(
    MatchQuery(
      category_name="ES",
      stream_name="Cerrado",
      raw_title="Cerrado",
      preferences=(BindingHint(country="ES", lang="spa"),),
      primary_country="ES",
      primary_has_lang=True,
    )
  )
  assert r_closed_sym.status == "unmatched"

  # replaced_by without closed date still resolves forward canonically.
  assert matcher.resolve_canonical("NoDateOld.in") == "Successor.in"
  r_nodate = matcher.match(
    MatchQuery(
      category_name="IN",
      stream_name="No Date Old",
      raw_title="No Date Old",
      preferences=(BindingHint(country="IN", lang="eng"),),
      primary_country="IN",
      primary_has_lang=True,
    )
  )
  assert (r_nodate.channel_id, r_nodate.band, r_nodate.step) == (
    "Successor.in",
    "Band1",
    "L0_exact_primary_replaced",
  )


def test_band3_lang_qualified_ordering_fast_fallback_and_aliases() -> None:
  """Verify tier ordering, non-FAST global guard, fallback guards, aliases."""
  channels = [
    _ch_payload("NovaFrenchGlobal.cn", "Nova French", "CN"),
    _ch_payload("NovaFrenchCA.ca", "Nova French", "CA"),
    _ch_payload("StreamOnlyFast.fr", "StreamOnly French", "FR"),
    _ch_payload("AlphaPrimeFrench.ca", "Alpha Prime French", "CA"),
    _ch_payload("ShortFrench.ca", "AB French", "CA"),
    _ch_payload("OneFrench.ca", "OneWord French", "CA"),
    _ch_payload("AlphaPunjabi.ca", "Alpha Punjabi", "CA"),
  ]
  feeds = [
    _fd_payload("NovaFrenchGlobal.cn", "SD", "SD", ["fra"], ["c/CN"]),
    _fd_payload("NovaFrenchCA.ca", "SD", "SD", ["fra"], ["c/CA"]),
    _fd_payload("StreamOnlyFast.fr", "FAST", "FAST", ["fra"], ["c/FR"]),
    _fd_payload("AlphaPrimeFrench.ca", "SD", "SD", ["fra"], ["c/CA"]),
    _fd_payload("ShortFrench.ca", "SD", "SD", ["fra"], ["c/CA"]),
    _fd_payload("OneFrench.ca", "SD", "SD", ["fra"], ["c/CA"]),
    _fd_payload("AlphaPunjabi.ca", "SD", "SD", ["pan"], ["c/CA"]),
  ]
  matcher = _make_matcher_ext(channels, feeds)

  # Geo-scoped tier wins even when countryless global tier appears earlier.
  r_geo = matcher.match(
    MatchQuery(
      category_name="CA FR",
      stream_name="Nova",
      raw_title="Nova",
      preferences=(
        BindingHint(lang="fra"),
        BindingHint(country="CA", lang="fra"),
      ),
      primary_country="CA",
      primary_has_lang=True,
    )
  )
  assert (r_geo.channel_id, r_geo.band, r_geo.step) == (
    "NovaFrenchCA.ca",
    "Band3",
    "B3_lang_qual:L2_folded_primary_active",
  )

  # Countryless global tier enforces fast=False when BindingHint.fast is None.
  r_fast_blocked = matcher.match(
    MatchQuery(
      category_name="CA FR",
      stream_name="StreamOnly",
      raw_title="StreamOnly",
      preferences=(
        BindingHint(country="CA", lang="fra"),
        BindingHint(lang="fra"),
      ),
      primary_country="CA",
      primary_has_lang=True,
    )
  )
  assert r_fast_blocked.status == "unmatched"

  # Fallback title guards reject len < 4 and single-word titles, accept >= 2
  # words with len >= 4.
  r_fb_skip = matcher.match(
    MatchQuery(
      category_name="CA FR",
      stream_name="Unknown Prefix",
      raw_title="Unknown Prefix",
      fallback_titles=("AB", "OneWord"),
      preferences=(BindingHint(country="CA", lang="fra"),),
      primary_country="CA",
      primary_has_lang=True,
    )
  )
  assert r_fb_skip.status == "unmatched"

  r_fb_ok = matcher.match(
    MatchQuery(
      category_name="CA FR",
      stream_name="Unknown Prefix",
      raw_title="Unknown Prefix",
      fallback_titles=("AB", "OneWord", "Alpha Prime"),
      preferences=(BindingHint(country="CA", lang="fra"),),
      primary_country="CA",
      primary_has_lang=True,
    )
  )
  assert (r_fb_ok.channel_id, r_fb_ok.band, r_fb_ok.step) == (
    "AlphaPrimeFrench.ca",
    "Band3",
    "opt_strip:B3_lang_qual:L2_folded_primary_active",
  )

  # _LANG_DISPLAY_ALIASES resolves pan -> Punjabi even when taxonomy uses
  # upstream's "Panjabi" spelling.
  tax_pan = IptvOrgTaxonomy.from_payloads(
    countries=[*MINI_IPTV_ORG_COUNTRIES],
    regions=list(MINI_IPTV_ORG_REGIONS),
    subdivisions=list(MINI_IPTV_ORG_SUBDIVISIONS),
    cities=list(MINI_IPTV_ORG_CITIES),
    languages=[
      *MINI_IPTV_ORG_LANGUAGES,
      {"code": "pan", "name": "Panjabi"},
    ],
  )
  lang_reg_pan = LanguageStripRegistry.from_dir(
    default_languages_data_dir(), tax_pan
  )
  matcher_pan = ThreeBandMatcher.from_payloads(
    tax=tax_pan,
    lang_registry=lang_reg_pan,
    raw_channels=[_ch_payload("AlphaPunjabi.ca", "Alpha Punjabi", "CA")],
    raw_feeds=[_fd_payload("AlphaPunjabi.ca", "SD", "SD", ["pan"], ["c/CA"])],
  )
  r_pan = matcher_pan.match(
    MatchQuery(
      category_name="CA PA",
      stream_name="Alpha",
      raw_title="Alpha",
      preferences=(BindingHint(country="CA", lang="pan"),),
      primary_country="CA",
      primary_has_lang=True,
    )
  )
  assert (r_pan.channel_id, r_pan.band, r_pan.step) == (
    "AlphaPunjabi.ca",
    "Band3",
    "B3_lang_qual:L2_folded_primary_active",
  )

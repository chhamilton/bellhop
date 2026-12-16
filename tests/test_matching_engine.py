"""Unit tests for the two-sided `iptv-org` matcher core modules."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from bellhop.logos import (
  collect_station_logo_candidates,
  pick_fallback_logo_url,
)
from bellhop.pipeline.matching.languages import (
  LanguageStripRegistry,
  compute_languages_digest,
  default_languages_data_dir,
)
from bellhop.pipeline.matching.lineup_importer import SdLineupImporter
from bellhop.pipeline.matching.models import (
  BindingHint,
  LogoInfo,
  compile_preference_groups,
  merge_hints,
)
from bellhop.pipeline.matching.overrides import PlaylistOverrides
from bellhop.pipeline.matching.preprocessor import (
  PlaylistPreprocessor,
  build_default_preprocessor,
)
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

"""Integration tests for two-sided caching, URL invalidation, & strict mode."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import aiohttp
import pytest

from bellhop.cli import main as cli_main
from bellhop.config import load_config
from bellhop.pipeline.iptv_org import IptvOrgStore
from bellhop.pipeline.matching import JOIN_ALGO_VERSION
from bellhop.pipeline.matching.models import MatcherStrictError
from bellhop.pipeline.models import ProbeResult
from bellhop.pipeline.runner import PipelineRunner, PipelineRunOptions
from bellhop.pipeline.validator import StreamValidator
from bellhop.xtream.client import XtreamStream
from tests.conftest import (
  TEST_PASSWORD_HASH,
  make_mini_iptv_org_dir,
  make_mock_sd_lineup_payload,
  write_mock_sd_snapshot,
)


class _RecordingStubValidator(StreamValidator):
  """Deterministic hermetic validator recording probe invocations."""

  def __init__(self, *args: Any, **kwargs: Any) -> None:
    super().__init__(*args, **kwargs)
    self.probed_stream_ids: list[int] = []

  async def probe_stream(
    self,
    stream: XtreamStream,
    client: aiohttp.ClientSession,
    *,
    allow_audio_only: bool = False,
  ) -> ProbeResult:
    _ = client, allow_audio_only
    self.probed_stream_ids.append(stream.stream_id)
    pr = ProbeResult(
      stream_id=stream.stream_id,
      url=stream.direct_source
      or f"http://panel.example/live/u/p/{stream.stream_id}.ts",
      ok=True,
      width=1920,
      height=1080,
      audio_languages=["fr", "en"],
    )
    self._probe_cache[stream.stream_id] = pr
    return pr


def _write_creds(path: Path) -> None:
  path.write_text(
    f"""\
accounts:
  admin:
    email: "admin@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    xtream_username: "xtuser01"
    xtream_password: "xtpass01"
    upstream_username: "up_user"
    upstream_password: "up_password"
    pipeline: true
""",
    encoding="utf-8",
  )


def _write_seed(path: Path, streams: list[dict[str, Any]]) -> None:
  path.write_text(json.dumps(streams, indent=2), encoding="utf-8")


@pytest.mark.asyncio
async def test_two_sided_cache_hits_fast_paths_and_url_probe_invalidation(
  tmp_path: Path,
) -> None:
  """Verify independent Side A/B caches, fast paths, and URL invalidation."""
  iptv_store = IptvOrgStore(make_mini_iptv_org_dir(tmp_path / "iptv_org"))
  creds_path = tmp_path / "credentials.yaml"
  _write_creds(creds_path)

  state_dir = tmp_path / "state"
  cache_dir = tmp_path / "cache"
  seed_path = tmp_path / "seed_streams.json"
  cfg_path = tmp_path / "config.yaml"

  write_mock_sd_snapshot(
    state_dir,
    make_mock_sd_lineup_payload(
      lineup_id="CAN-0000001-X",
      stations=[
        {
          "stationID": "10108",
          "name": "RDS",
          "callsign": "RDS",
          "affiliate": "RDS",
          "broadcastLanguage": ["fr"],
        },
        {
          "stationID": "10401",
          "name": "TSN1 HD",
          "callsign": "TSN1HD",
          "affiliate": "TSN",
          "broadcastLanguage": ["en"],
          "isHD": True,
        },
      ],
      channel_map=[
        {"stationID": "10108", "channel": "108"},
        {"stationID": "10108", "channel": "1108"},
        {"stationID": "10401", "channel": "1401"},
      ],
    ),
  )
  base_streams = [
    {
      "stream_id": 410108,
      "name": "CA FR: RDS FHD",
      "category_name": "CA FR",
      "direct_source": "http://cdn.example/live/v1/410108.ts",
    },
    {
      "stream_id": 410401,
      "name": "CA EN: TSN 1 FHD",
      "category_name": "CA EN",
      "direct_source": "http://cdn.example/live/v1/410401.ts",
    },
  ]
  _write_seed(seed_path, base_streams)

  def _write_cfg(*, excluded_yaml: str = "[]") -> None:
    cfg_path.write_text(
      f"""\
credentials_file: "{creds_path}"
paths:
  state_dir: "{state_dir}"
  cache_dir: "{cache_dir}"
  seed_json: "{seed_path}"
  report_path: "{tmp_path / "output" / "report.json"}"
  xtream_output_dir: "{tmp_path / "output" / "xtream"}"
upstream_xtream:
  server_url: "http://panel.example"
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
    excluded_channels: {excluded_yaml}
  validation:
    enabled: true
    only_changed: true
    use_ffprobe: false
  logos:
    enabled: false
  epg:
    verify: false
""",
      encoding="utf-8",
    )

  _write_cfg()

  # Run 1: full initial Side A + Side B + Join + Validation
  cfg1 = load_config(cfg_path)
  val1 = _RecordingStubValidator(cfg1)
  res1 = await PipelineRunner(
    cfg1, validator=val1, iptv_org_store=iptv_store
  ).run()
  assert res1.mapping_doc is not None
  s1 = res1.mapping_doc.last_summary
  assert (s1.side_a_cache_hit, s1.side_b_cache_hit, s1.fast_path) == (
    False,
    False,
    "full",
  )
  assert sorted(val1.probed_stream_ids) == [410108, 410401]
  assert (state_dir / "match_lineup_cache.json").is_file()
  assert (state_dir / "match_provider_cache.json").is_file()
  assert (state_dir / "stream_probes.json").is_file()

  # Run 2: completely unchanged -> both Side A & Side B hit cache, `unchanged`
  val2 = _RecordingStubValidator(cfg1)
  res2 = await PipelineRunner(
    cfg1, validator=val2, iptv_org_store=iptv_store
  ).run()
  assert res2.mapping_doc is not None
  s2 = res2.mapping_doc.last_summary
  assert (s2.side_a_cache_hit, s2.side_b_cache_hit, s2.fast_path) == (
    True,
    True,
    "unchanged",
  )
  assert val2.probed_stream_ids == []

  # Run 3: URL-only change (identical titles & IDs, changed `direct_source`
  # for 410108) -> both Side A & Side B stay cached, `url_only`, probe for
  # 410108 is evicted and re-probed while 410401 stays cached!
  updated_url_streams = [
    {
      **base_streams[0],
      "direct_source": "http://cdn.example/live/v2/410108.ts",
    },
    base_streams[1],
  ]
  _write_seed(seed_path, updated_url_streams)
  val3 = _RecordingStubValidator(cfg1)
  res3 = await PipelineRunner(
    cfg1, validator=val3, iptv_org_store=iptv_store
  ).run(PipelineRunOptions(force_refresh={"catalog"}))
  assert res3.mapping_doc is not None
  s3 = res3.mapping_doc.last_summary
  assert (s3.side_a_cache_hit, s3.side_b_cache_hit, s3.fast_path) == (
    True,
    True,
    "url_only",
  )
  assert s3.url_invalidated_streams == 1
  assert val3.probed_stream_ids == [410108]
  probes_doc = json.loads(
    (state_dir / "stream_probes.json").read_text(encoding="utf-8")
  )
  assert "v2/410108.ts" in probes_doc["probes"]["410108"]["url"]

  # Run 4: provider catalog adds a new stream title -> Side A hits cache,
  # Side B misses and recomputes!
  _write_seed(
    seed_path,
    [
      *updated_url_streams,
      {
        "stream_id": 410500,
        "name": "US: CNN FHD",
        "category_name": "US",
        "direct_source": "http://cdn.example/live/v1/410500.ts",
      },
    ],
  )
  val4 = _RecordingStubValidator(cfg1)
  res4 = await PipelineRunner(
    cfg1, validator=val4, iptv_org_store=iptv_store
  ).run(PipelineRunOptions(force_refresh={"catalog"}))
  assert res4.mapping_doc is not None
  s4 = res4.mapping_doc.last_summary
  assert (s4.side_a_cache_hit, s4.side_b_cache_hit, s4.fast_path) == (
    True,
    False,
    "full",
  )

  # Run 5: SD lineup adds station 10500 (CNN) while catalog is unchanged ->
  # Side A misses, Side B stays cached!
  write_mock_sd_snapshot(
    state_dir,
    make_mock_sd_lineup_payload(
      lineup_id="CAN-0000001-X",
      stations=[
        {
          "stationID": "10108",
          "name": "RDS",
          "callsign": "RDS",
          "affiliate": "RDS",
          "broadcastLanguage": ["fr"],
        },
        {
          "stationID": "10401",
          "name": "TSN1 HD",
          "callsign": "TSN1HD",
          "affiliate": "TSN",
          "broadcastLanguage": ["en"],
          "isHD": True,
        },
        {
          "stationID": "10500",
          "name": "CNN",
          "callsign": "CNN",
          "broadcastLanguage": ["en"],
        },
      ],
      channel_map=[
        {"stationID": "10108", "channel": "108"},
        {"stationID": "10108", "channel": "1108"},
        {"stationID": "10401", "channel": "1401"},
        {"stationID": "10500", "channel": "1500"},
      ],
    ),
  )
  val5 = _RecordingStubValidator(cfg1)
  res5 = await PipelineRunner(
    cfg1, validator=val5, iptv_org_store=iptv_store
  ).run()
  assert res5.mapping_doc is not None
  s5 = res5.mapping_doc.last_summary
  assert (s5.side_a_cache_hit, s5.side_b_cache_hit, s5.fast_path) == (
    False,
    True,
    "full",
  )
  assert val5.probed_stream_ids == [410500]

  # Run 6: config changes `excluded_channels` with both Side A & B unchanged ->
  # triggers `join_only` fast path without recomputing Side A or Side B!
  _write_cfg(excluded_yaml="[1500]")
  cfg6 = load_config(cfg_path)
  val6 = _RecordingStubValidator(cfg6)
  res6 = await PipelineRunner(
    cfg6, validator=val6, iptv_org_store=iptv_store
  ).run()
  assert res6.mapping_doc is not None
  s6 = res6.mapping_doc.last_summary
  assert (s6.side_a_cache_hit, s6.side_b_cache_hit, s6.fast_path) == (
    True,
    True,
    "join_only",
  )
  assert "10500" not in res6.mapping_doc.channels


@pytest.mark.asyncio
async def test_same_dial_simulcast_and_cross_dial_mirror_dedup(
  tmp_path: Path,
) -> None:
  """Verify same-dial SD/HD collapse, 4K isolation, & cross-dial EPG dedup."""
  iptv_store = IptvOrgStore(make_mini_iptv_org_dir(tmp_path / "iptv_dupes"))
  creds_path = tmp_path / "credentials.yaml"
  _write_creds(creds_path)

  state_dir = tmp_path / "state"
  write_mock_sd_snapshot(
    state_dir,
    make_mock_sd_lineup_payload(
      lineup_id="CAN-0000001-X",
      stations=[
        {
          "stationID": "10102S",
          "name": "CBC Montreal",
          "callsign": "CBMT",
          "affiliate": "CBC",
          "broadcastLanguage": ["en"],
          "isHD": False,
        },
        {
          "stationID": "10102",
          "name": "CBC Montreal HD",
          "callsign": "CBMTH",
          "affiliate": "CBC",
          "broadcastLanguage": ["en"],
          "isHD": True,
        },
        {
          "stationID": "10401S",
          "name": "TSN1",
          "callsign": "TSN1",
          "affiliate": "TSN",
          "broadcastLanguage": ["en"],
          "isHD": False,
        },
        {
          "stationID": "10401",
          "name": "TSN1 HD",
          "callsign": "TSN1HD",
          "affiliate": "TSN",
          "broadcastLanguage": ["en"],
          "isHD": True,
        },
        {
          "stationID": "10401U",
          "name": "TSN1 4K",
          "callsign": "TSN14K",
          "affiliate": "TSN",
          "broadcastLanguage": ["en"],
          "isHD": True,
        },
      ],
      channel_map=[
        {"stationID": "10102S", "channel": "102"},
        {"stationID": "10102", "channel": "1102"},
        {"stationID": "10401S", "channel": "1401"},
        {"stationID": "10401", "channel": "1401"},
        {"stationID": "10401U", "channel": "1398"},
      ],
    ),
  )
  seed_path = tmp_path / "seed.json"
  _write_seed(
    seed_path,
    [
      {
        "stream_id": 102,
        "name": "CA EN: CBC MONTREAL FHD",
        "category_name": "CA",
      },
      {
        "stream_id": 401,
        "name": "CA EN: TSN 1 FHD",
        "category_name": "CA",
        "epg_channel_id": "TSN1.ca",
      },
      {"stream_id": 402, "name": "CA EN: TSN 1 4K", "category_name": "CA"},
    ],
  )
  cfg_path = tmp_path / "config.yaml"
  xt_dir = tmp_path / "output" / "xt_semantic"
  cfg_path.write_text(
    f"""\
credentials_file: "{creds_path}"
paths:
  state_dir: "{state_dir}"
  cache_dir: "{tmp_path / "cache"}"
  seed_json: "{seed_path}"
  report_path: "{tmp_path / "output" / "report_sem.json"}"
  xtream_output_dir: "{xt_dir}"
upstream_xtream:
  server_url: "http://panel.example"
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
  validation:
    enabled: false
  logos:
    enabled: false
  epg:
    verify: false
""",
    encoding="utf-8",
  )
  cfg = load_config(cfg_path)
  res = await PipelineRunner(cfg, iptv_org_store=iptv_store).run(
    PipelineRunOptions(skip_phases=["validate"])
  )
  assert res.xtream_result is not None
  streams = json.loads(
    (xt_dir / "get_live_streams.json").read_text(encoding="utf-8")
  )
  assert [int(s["num"]) for s in streams] == [102, 1102, 1398, 1401]
  by_num = {int(s["num"]): s for s in streams}

  # Same-dial 1401 collapses SD+HD onto HD 10401 (with 4K #402 outranking FHD
  # #401 once native_epg bonus is removed); 4K 1398 strictly requires #402 and
  # stays distinct.
  assert by_num[1401]["guide"]["gracenote_station_id"] == "10401"
  assert by_num[1401]["guide"]["upstream_stream_id"] == 402
  assert by_num[1398]["guide"]["upstream_stream_id"] == 402
  assert by_num[1398]["guide"]["is_duplicate"] is False
  assert by_num[1398]["guide"]["canonical_chno"] == 1398
  assert by_num[1398]["epg_channel_id"] != by_num[1401]["epg_channel_id"]

  # Cross-dial 102 + 1102 both appear under "All" (id 1), with 102 marked
  # duplicate, coalesced EPG onto canonical 1102, and unique dial stream_ids.
  assert by_num[102]["stream_id"] == 102
  assert by_num[1102]["stream_id"] == 1102
  assert by_num[102]["guide"]["upstream_stream_id"] == 102
  assert by_num[1102]["guide"]["upstream_stream_id"] == 102
  assert by_num[102]["guide"]["is_duplicate"] is True
  assert by_num[102]["guide"]["canonical_chno"] == 1102
  assert by_num[102]["category_ids"] == [1]
  assert by_num[1102]["guide"]["is_duplicate"] is False
  assert len(by_num[1102]["category_ids"]) == 2
  assert by_num[102]["epg_channel_id"] == by_num[1102]["epg_channel_id"]
  assert (
    by_num[102]["guide"]["channel_id"] == by_num[1102]["guide"]["channel_id"]
  )


def test_lenient_vs_strict_mode_config_and_option_b_cached_failures(
  tmp_path: Path,
) -> None:
  """Verify config-only `strict` warns vs fails (incl. Side A/B cache hits)."""
  iptv_dir = make_mini_iptv_org_dir(tmp_path / "iptv_strict")
  iptv_store = IptvOrgStore(iptv_dir)
  creds_path = tmp_path / "credentials.yaml"
  _write_creds(creds_path)

  state_dir = tmp_path / "state"
  write_mock_sd_snapshot(
    state_dir,
    make_mock_sd_lineup_payload(
      lineup_id="CAN-0000001-X",
      stations=[
        {
          "stationID": "10108",
          "name": "RDS",
          "callsign": "RDS",
          "affiliate": "RDS",
          "broadcastLanguage": ["fr"],
        },
        {
          "stationID": "10401",
          "name": "TSN1 HD",
          "callsign": "TSN1HD",
          "affiliate": "TSN",
          "broadcastLanguage": ["en"],
          "isHD": True,
        },
      ],
      channel_map=[
        {"stationID": "10108", "channel": "1108"},
        {"stationID": "10401", "channel": "1401"},
      ],
    ),
  )
  seed_path = tmp_path / "seed.json"
  _write_seed(
    seed_path,
    [
      {"stream_id": 410108, "name": "CA FR: RDS FHD", "category_name": "CA"},
      {"stream_id": 410401, "name": "CA EN: TSN 1 FHD", "category_name": "CA"},
    ],
  )
  prov_ov = tmp_path / "prov_overrides.yaml"
  prov_ov.write_text(
    """\
version: 1
playlist: test
overrides:
  - id: zero_hit_prov
    title_regex: "NoStreamMatchesThis.*"
    channel: "RDS.ca"
""",
    encoding="utf-8",
  )
  sd_ov = tmp_path / "sd_overrides.yaml"
  sd_ov.write_text(
    """\
version: 1
overrides:
  - id: over_match_sd_regex
    title_regex: "(?:RDS|TSN1)"
    channel: "TSN1.ca"
""",
    encoding="utf-8",
  )

  cfg_path = tmp_path / "config.yaml"

  def _write_mode_cfg(
    *, strict: bool, include_unknown: bool, use_sd_ov: bool = True
  ) -> None:
    unknown_line = "    numbering_mode: both\n" if include_unknown else ""
    sd_ov_line = (
      f'overrides_file: "{sd_ov}"' if use_sd_ov else "overrides_file: null"
    )
    cfg_path.write_text(
      f"""\
credentials_file: "{creds_path}"
strict: {str(strict).lower()}
paths:
  state_dir: "{state_dir}"
  cache_dir: "{tmp_path / "cache"}"
  seed_json: "{seed_path}"
  report_path: "{tmp_path / "output" / "report.json"}"
  xtream_output_dir: "{tmp_path / "output" / "xtream"}"
upstream_xtream:
  server_url: "http://panel.example"
  overrides_file: "{prov_ov}"
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
{unknown_line}    schedules_direct:
      {sd_ov_line}
  validation:
    enabled: false
  logos:
    enabled: false
  epg:
    verify: false
""",
      encoding="utf-8",
    )

  # 1. Lenient (`strict: false`): unknown key warns and Option B diagnostics
  #    populate `result.config_warnings` and `result.rule_diagnostics`!
  _write_mode_cfg(strict=False, include_unknown=True)
  lenient_cfg = load_config(cfg_path)
  res_lenient = asyncio.run(
    PipelineRunner(lenient_cfg, iptv_org_store=iptv_store).run(
      PipelineRunOptions(skip_phases=["validate"])
    )
  )
  assert any("numbering_mode" in w for w in res_lenient.config_warnings)
  kinds = {(d.rule_id, d.kind) for d in res_lenient.rule_diagnostics}
  assert ("zero_hit_prov", "zero_hit") in kinds
  assert ("over_match_sd_regex", "over_match") in kinds

  # 2. Strict unknown config option raises on load
  _write_mode_cfg(strict=True, include_unknown=True)
  with pytest.raises(ValueError, match="numbering_mode"):
    load_config(cfg_path)

  # 3. Strict (`strict: true`) with cached Side A & Side B still raises
  #    `MatcherStrictError` from persisted diagnostics AND `cli_main` returns 1!
  _write_mode_cfg(strict=True, include_unknown=False)
  strict_cfg = load_config(cfg_path)
  with pytest.raises(MatcherStrictError) as exc_info:
    asyncio.run(
      PipelineRunner(strict_cfg, iptv_org_store=iptv_store).run(
        PipelineRunOptions(skip_phases=["validate"])
      )
    )
  strict_pairs = {(d.rule_id, d.kind) for d in exc_info.value.diagnostics}
  assert ("zero_hit_prov", "zero_hit") in strict_pairs
  assert ("over_match_sd_regex", "over_match") in strict_pairs

  rc = cli_main(["run", "-c", str(cfg_path), "--skip", "validate", "--quiet"])
  assert rc == 1


@pytest.mark.asyncio
async def test_join_algo_version_invalidates_stale_mapping_fast_path(
  tmp_path: Path,
) -> None:
  """Verify legacy `join_algo_version=0` bypasses fast path then recovers."""
  iptv_store = IptvOrgStore(make_mini_iptv_org_dir(tmp_path / "iptv_algo"))
  creds_path = tmp_path / "credentials.yaml"
  _write_creds(creds_path)

  state_dir = tmp_path / "state"
  write_mock_sd_snapshot(
    state_dir,
    make_mock_sd_lineup_payload(
      lineup_id="CAN-0000001-X",
      stations=[
        {
          "stationID": "10108",
          "name": "RDS",
          "callsign": "RDS",
          "affiliate": "RDS",
          "broadcastLanguage": ["fr"],
        }
      ],
      channel_map=[{"stationID": "10108", "channel": "1108"}],
    ),
  )
  seed_path = tmp_path / "seed.json"
  _write_seed(
    seed_path,
    [{"stream_id": 410108, "name": "CA FR: RDS FHD", "category_name": "CA"}],
  )
  cfg_path = tmp_path / "config.yaml"
  cfg_path.write_text(
    f"""\
credentials_file: "{creds_path}"
paths:
  state_dir: "{state_dir}"
  cache_dir: "{tmp_path / "cache"}"
  seed_json: "{seed_path}"
  report_path: "{tmp_path / "output" / "report.json"}"
  xtream_output_dir: "{tmp_path / "output" / "xtream"}"
upstream_xtream:
  server_url: "http://panel.example"
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
  validation:
    enabled: false
  logos:
    enabled: false
  epg:
    verify: false
""",
    encoding="utf-8",
  )
  cfg = load_config(cfg_path)
  res1 = await PipelineRunner(cfg, iptv_org_store=iptv_store).run(
    PipelineRunOptions(skip_phases=["validate"])
  )
  assert res1.mapping_doc is not None
  assert res1.mapping_doc.last_summary.join_algo_version == JOIN_ALGO_VERSION

  # Simulate stale persisted channel_mapping.json lacking join_algo_version.
  mapping_path = state_dir / "channel_mapping.json"
  raw = json.loads(mapping_path.read_text(encoding="utf-8"))
  raw["last_summary"]["join_algo_version"] = 0
  mapping_path.write_text(json.dumps(raw), encoding="utf-8")

  res2 = await PipelineRunner(cfg, iptv_org_store=iptv_store).run(
    PipelineRunOptions(skip_phases=["validate"])
  )
  assert res2.mapping_doc is not None
  assert res2.mapping_doc.last_summary.fast_path == "join_only"
  assert res2.mapping_doc.last_summary.join_algo_version == JOIN_ALGO_VERSION

  res3 = await PipelineRunner(cfg, iptv_org_store=iptv_store).run(
    PipelineRunOptions(skip_phases=["validate"])
  )
  assert res3.mapping_doc is not None
  assert res3.mapping_doc.last_summary.fast_path == "unchanged"

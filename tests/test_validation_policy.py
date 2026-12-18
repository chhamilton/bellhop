"""Tests for simplified 4-key validation config, 1/N policy, & flat engine."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import aiohttp
import pytest
from aiohttp import web

import bellhop.pipeline.validator as validator_mod
from bellhop.common.schedule import (
  ScheduleWindow,
  compute_schedule_window,
  compute_stream_fingerprint,
  compute_url_fingerprint,
  parse_iso_timestamp,
  select_due_revalidation_ids,
)
from bellhop.common.tuner_usage import TunerUsageTracker, UpstreamTunerInfo
from bellhop.config import (
  AppConfig,
  LineupConfig,
  StateConfig,
  ValidationAgePolicy,
  ValidationConfig,
  XtreamConfig,
  load_config,
)
from bellhop.pipeline.iptv_org import IptvOrgStore
from bellhop.pipeline.lineup_loader import CableLineup
from bellhop.pipeline.mapping_state import (
  CandidateRecord,
  ChannelMappingSlot,
  MappingDocument,
  build_validation_plan,
  load_mapping_document,
  load_stream_probe_cache,
  reconcile_two_sided_mapping,
  validate_mapping_candidates,
)
from bellhop.pipeline.matching import (
  SideACacheDocument,
  SideACacheEntry,
  SideBCacheDocument,
  SideBCacheEntry,
  ThreeBandMatcher,
)
from bellhop.pipeline.models import (
  LineupChannel,
  ProbeResult,
  XtreamAccountInfo,
  XtreamStream,
)
from bellhop.pipeline.runner import PipelineRunner, PipelineRunOptions
from bellhop.pipeline.validator import StreamValidator
from bellhop.xtream import XtreamCatalog
from tests.conftest import (
  TEST_PASSWORD_HASH,
  make_mini_iptv_org_dir,
  make_mock_sd_lineup_payload,
  make_test_account,
  write_mock_sd_snapshot,
)
from tests.http_mock import MockHttpServer

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_ts_bytes(packets: int = 40) -> bytes:
  return (bytes([0x47, 0x40, 0x00, 0x10]) + b"\xaa" * 184) * packets


def _write_dummy_creds(path: Path) -> None:
  path.write_text(
    f"""\
accounts:
  admin:
    email: "admin@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    xtream_username: "xtuser01"
    xtream_password: "xtpass01"
    upstream_username: "up_user"
    upstream_password: "up_secret"
    pipeline: true
""",
    encoding="utf-8",
  )


def _write_cfg_with_validation(
  tmp_path: Path,
  *,
  creds_path: Path,
  validation_yaml: str,
  strict: bool = False,
) -> Path:
  cfg_path = tmp_path / "config.yaml"
  cfg_path.write_text(
    f"""\
credentials_file: "{creds_path}"
strict: {str(strict).lower()}
upstream_xtream:
  server_url: "http://provider.example:8080"
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
  validation:
{validation_yaml}
""",
    encoding="utf-8",
  )
  return cfg_path


def test_validation_config_defaults_templates_and_strict_diagnostics(
  tmp_path: Path,
  caplog: pytest.LogCaptureFixture,
) -> None:
  """Verify 4-key defaults, templates, null/.inf handling, & strict errors."""
  default_cfg = ValidationConfig()
  assert default_cfg.enabled is True
  assert default_cfg.max_tuner_count == 1
  assert default_cfg.unchanged == ValidationAgePolicy(18.0, 42.0)
  assert default_cfg.failed == ValidationAgePolicy(1.0, 22.0)

  creds_path = tmp_path / "credentials.yaml"
  _write_dummy_creds(creds_path)

  # Both checked-in config templates load cleanly with `enabled: true`.
  for idx, tpl in enumerate(
    (
      REPO_ROOT / "config.example.yaml",
      REPO_ROOT / "docker" / "config.docker.yaml",
    )
  ):
    raw = tpl.read_text(encoding="utf-8")
    raw = raw.replace(
      'credentials_file: "credentials.yaml"',
      f'credentials_file: "{creds_path}"',
    ).replace(
      'credentials_file: "/config/credentials.yaml"',
      f'credentials_file: "{creds_path}"',
    )
    tpl_copy = tmp_path / f"tpl_{idx}.yaml"
    tpl_copy.write_text(raw, encoding="utf-8")
    loaded_tpl = load_config(tpl_copy)
    assert loaded_tpl.validation.enabled is True
    assert loaded_tpl.validation.max_tuner_count == 1
    assert loaded_tpl.validation.unchanged == ValidationAgePolicy(18.0, 42.0)
    assert loaded_tpl.validation.failed == ValidationAgePolicy(1.0, 22.0)

  # YAML null and .inf normalize max_age_hours to None (never revalidate).
  inf_cfg_path = _write_cfg_with_validation(
    tmp_path,
    creds_path=creds_path,
    validation_yaml="""\
    enabled: true
    max_tuner_count: 2
    unchanged:
      min_age_hours: 6.0
      max_age_hours: null
    failed:
      min_age_hours: 0.5
      max_age_hours: .inf""",
  )
  inf_cfg = load_config(inf_cfg_path)
  assert inf_cfg.validation.max_tuner_count == 2
  assert inf_cfg.validation.unchanged == ValidationAgePolicy(6.0, None)
  assert inf_cfg.validation.failed == ValidationAgePolicy(0.5, None)

  # Removed legacy keys log warnings in non-strict mode and fail under strict.
  removed_keys = [
    ("only_changed", "true"),
    ("concurrency", "2"),
    ("ignore_account_limit", "true"),
    ("max_candidates_per_channel", "3"),
    ("inter_probe_delay_sec", "0.25"),
    ("http_timeout_sec", "5.0"),
    ("min_bytes_to_read", "4096"),
    ("use_ffprobe", "false"),
    ("ffprobe_timeout_sec", "10.0"),
    ("detect_black_screen", "false"),
    ("black_sample_sec", "1.0"),
    ("check_audio_language", "false"),
  ]
  for key, val in removed_keys:
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="bellhop.config"):
      warn_cfg = load_config(
        _write_cfg_with_validation(
          tmp_path,
          creds_path=creds_path,
          validation_yaml=f"    {key}: {val}",
          strict=False,
        )
      )
    assert warn_cfg.validation.enabled is True
    assert any(f"validation.{key}" in rec.message for rec in caplog.records)

    with pytest.raises(ValueError, match=f"validation\\.{key}"):
      load_config(
        _write_cfg_with_validation(
          tmp_path,
          creds_path=creds_path,
          validation_yaml=f"    {key}: {val}",
          strict=True,
        )
      )

  # Invalid bounds, bools, types, and null/inf min_age_hours are rejected.
  bad_blocks = [
    "    max_tuner_count: 0",
    "    max_tuner_count: true",
    "    unchanged: 12",
    "    failed: [1, 2]",
    "    unchanged:\n      min_age_hours: null\n      max_age_hours: 10",
    "    unchanged:\n      min_age_hours: .inf\n      max_age_hours: .inf",
    "    unchanged:\n      min_age_hours: -1\n      max_age_hours: 10",
    "    unchanged:\n      min_age_hours: true\n      max_age_hours: 10",
    "    failed:\n      min_age_hours: 1\n      max_age_hours: -5",
    "    failed:\n      min_age_hours: 1\n      max_age_hours: false",
    "    unchanged:\n      min_age_hours: 20\n      max_age_hours: 10",
  ]
  for block in bad_blocks:
    with pytest.raises(ValueError):
      load_config(
        _write_cfg_with_validation(
          tmp_path, creds_path=creds_path, validation_yaml=block
        )
      )


def test_fingerprints_and_iso_timestamp_parsing() -> None:
  """Verify deterministic stream fingerprints and ISO-8601 parsing."""
  assert compute_url_fingerprint("") == ""
  assert compute_url_fingerprint("   ") == ""
  ufp = compute_url_fingerprint("http://example.com:8080/live/u/p/100.ts")
  assert len(ufp) == 16
  assert (
    compute_url_fingerprint("  http://example.com:8080/live/u/p/100.ts ") == ufp
  )

  sfp1 = compute_stream_fingerprint("CA", "CA: CBC HD", ufp)
  sfp2 = compute_stream_fingerprint(" CA ", " CA: CBC HD ", ufp)
  assert len(sfp1) == 16
  assert sfp1 == sfp2
  assert compute_stream_fingerprint("US", "CA: CBC HD", ufp) != sfp1
  assert compute_stream_fingerprint("CA", "CA: CBC SD", ufp) != sfp1
  assert (
    compute_stream_fingerprint("CA", "CA: CBC HD", compute_url_fingerprint("x"))
    != sfp1
  )

  expected = datetime(2026, 6, 1, 4, 0, 0, tzinfo=timezone.utc).timestamp()
  assert parse_iso_timestamp("2026-06-01T04:00:00Z") == expected
  assert parse_iso_timestamp("2026-06-01T00:00:00-04:00") == expected
  assert parse_iso_timestamp("2026-06-01T04:00:00") == expected
  for invalid in (None, 123, "", "   ", "not-a-timestamp"):
    assert parse_iso_timestamp(invalid) is None


def _win(dt_utc: datetime, tz_name: str = "UTC") -> ScheduleWindow:
  return compute_schedule_window(
    "04:00", tz_name=tz_name, now=dt_utc.timestamp()
  )


def test_steady_state_18_42_simulation_1300_streams() -> None:
  """Verify 18h/42h (N=2) stabilizes at 650 streams/night with 0 same-day."""
  streams = list(range(1, 1301))
  day0 = datetime(2026, 6, 1, 4, 0, 1, tzinfo=timezone.utc)

  # Day 0: empty history -> all 1300 are new_or_changed; timestamps empty.
  o0, p0 = select_due_revalidation_ids(
    {},
    min_age_hours=18.0,
    max_age_hours=42.0,
    now=day0.timestamp(),
    schedule_window=_win(day0),
  )
  assert (o0, p0) == (set(), set())
  ts_map: dict[int, float] = {sid: day0.timestamp() for sid in streams}

  # Day 1 04:00:01 -> exact ceil(1300/2) = 650 paced; overdue = 0.
  day1 = day0 + timedelta(days=1)
  o1, p1 = select_due_revalidation_ids(
    ts_map,
    min_age_hours=18.0,
    max_age_hours=42.0,
    now=day1.timestamp(),
    schedule_window=_win(day1),
  )
  assert len(o1) == 0
  assert len(p1) == 650
  assert p1 == set(range(1, 651))
  for sid in p1:
    ts_map[sid] = day1.timestamp()

  # Same-day reruns (05:30 and 12:00): cycle quota met, no stream >= 42h.
  for hrs in (1.5, 8.0):
    same_day = day1 + timedelta(hours=hrs)
    os, ps = select_due_revalidation_ids(
      ts_map,
      min_age_hours=18.0,
      max_age_hours=42.0,
      now=same_day.timestamp(),
      schedule_window=_win(same_day),
    )
    assert (os, ps) == (set(), set())

  # Day 2 04:00:01 -> streams 651..1300 are 48h old (>=42h): exact 650 overdue.
  day2 = day0 + timedelta(days=2)
  o2, p2 = select_due_revalidation_ids(
    ts_map,
    min_age_hours=18.0,
    max_age_hours=42.0,
    now=day2.timestamp(),
    schedule_window=_win(day2),
  )
  assert o2 == set(range(651, 1301))
  assert len(p2) == 0
  for sid in o2:
    ts_map[sid] = day2.timestamp()

  # Day 3 04:00:01 -> streams 1..650 are 48h old: exact 650 overdue.
  day3 = day0 + timedelta(days=3)
  o3, p3 = select_due_revalidation_ids(
    ts_map,
    min_age_hours=18.0,
    max_age_hours=42.0,
    now=day3.timestamp(),
    schedule_window=_win(day3),
  )
  assert o3 == set(range(1, 651))
  assert len(p3) == 0


def test_steady_state_n10_pacing_preemption_resume_and_rebalance() -> None:
  """Verify 6h/240h (N=10) 50/night steady state, resume, & expansion."""
  base = datetime(2026, 6, 1, 4, 0, 1, tzinfo=timezone.utc)
  ts_map: dict[int, float] = {sid: base.timestamp() for sid in range(1, 501)}

  # Days 1..12: exact 50/night every night; same-day rerun = 0.
  for day in range(1, 13):
    dt = base + timedelta(days=day)
    ov, pa = select_due_revalidation_ids(
      ts_map,
      min_age_hours=6.0,
      max_age_hours=240.0,
      now=dt.timestamp(),
      schedule_window=_win(dt),
    )
    due = ov | pa
    assert len(due) == 50
    for sid in due:
      ts_map[sid] = dt.timestamp()

    later = dt + timedelta(hours=8)
    ov_l, pa_l = select_due_revalidation_ids(
      ts_map,
      min_age_hours=6.0,
      max_age_hours=240.0,
      now=later.timestamp(),
      schedule_window=_win(later),
    )
    assert (ov_l, pa_l) == (set(), set())

  # Day 13: preempted after 25/50 -> same-day resume completes remaining 25.
  day13 = base + timedelta(days=13)
  ov13, pa13 = select_due_revalidation_ids(
    ts_map,
    min_age_hours=6.0,
    max_age_hours=240.0,
    now=day13.timestamp(),
    schedule_window=_win(day13),
  )
  due13 = sorted(ov13 | pa13)
  assert len(due13) == 50
  for sid in due13[:25]:
    ts_map[sid] = day13.timestamp()

  resume13 = day13 + timedelta(hours=3)
  ov_r, pa_r = select_due_revalidation_ids(
    ts_map,
    min_age_hours=6.0,
    max_age_hours=240.0,
    now=resume13.timestamp(),
    schedule_window=_win(resume13),
  )
  assert ov_r | pa_r == set(due13[25:])
  for sid in due13[25:]:
    ts_map[sid] = resume13.timestamp()

  # Add 100 new streams on Day 13 resume -> target rises from 50 to 60 cleanly.
  for sid in range(501, 601):
    ts_map[sid] = resume13.timestamp()
  day14 = base + timedelta(days=14)
  ov14, pa14 = select_due_revalidation_ids(
    ts_map,
    min_age_hours=6.0,
    max_age_hours=240.0,
    now=day14.timestamp(),
    schedule_window=_win(day14),
  )
  assert len(ov14) == 50
  assert len(pa14) == 10
  assert len(ov14 | pa14) == 60


def test_failed_policy_edge_cases_and_dst_transitions() -> None:
  """Verify failed 1h/6h sequence, null/zero bounds, unscheduled, & DST."""
  t0 = datetime(2026, 6, 1, 4, 0, 1, tzinfo=timezone.utc)
  ts_map = {10: t0.timestamp()}

  # 04:30 (<1h) -> blocked.
  t_30m = t0 + timedelta(minutes=30)
  assert select_due_revalidation_ids(
    ts_map,
    min_age_hours=1.0,
    max_age_hours=6.0,
    now=t_30m.timestamp(),
    schedule_window=_win(t_30m),
  ) == (set(), set())

  # 07:00 (3h) -> already probed in cycle (`already_probed == 1`), not overdue.
  t_3h = t0 + timedelta(hours=3)
  assert select_due_revalidation_ids(
    ts_map,
    min_age_hours=1.0,
    max_age_hours=6.0,
    now=t_3h.timestamp(),
    schedule_window=_win(t_3h),
  ) == (set(), set())

  # 11:00 (7h) -> >= max_age 6h -> overdue!
  t_7h = t0 + timedelta(hours=7)
  assert select_due_revalidation_ids(
    ts_map,
    min_age_hours=1.0,
    max_age_hours=6.0,
    now=t_7h.timestamp(),
    schedule_window=_win(t_7h),
  ) == ({10}, set())
  ts_map[10] = t_7h.timestamp()

  # 11:20 (20m later) -> min_age blocks retry.
  t_7h20m = t_7h + timedelta(minutes=20)
  assert select_due_revalidation_ids(
    ts_map,
    min_age_hours=1.0,
    max_age_hours=6.0,
    now=t_7h20m.timestamp(),
    schedule_window=_win(t_7h20m),
  ) == (set(), set())

  # Next day 04:00:01 (17h old) -> retried as overdue.
  t_next = t0 + timedelta(days=1)
  assert select_due_revalidation_ids(
    ts_map,
    min_age_hours=1.0,
    max_age_hours=6.0,
    now=t_next.timestamp(),
    schedule_window=_win(t_next),
  ) == ({10}, set())

  # Daily 1h/22h default keeps same-day failed probes idle until next run.
  daily_map = {10: t0.timestamp()}
  for hours_later in (7, 18):
    t_mid = t0 + timedelta(hours=hours_later)
    assert select_due_revalidation_ids(
      daily_map,
      min_age_hours=1.0,
      max_age_hours=22.0,
      now=t_mid.timestamp(),
      schedule_window=_win(t_mid),
    ) == (set(), set())
  assert select_due_revalidation_ids(
    daily_map,
    min_age_hours=1.0,
    max_age_hours=22.0,
    now=t_next.timestamp(),
    schedule_window=_win(t_next),
  ) == ({10}, set())

  # max_age_hours=None disables revalidation; min=0/max=0 selects all eligible.
  assert select_due_revalidation_ids(
    ts_map,
    min_age_hours=0.0,
    max_age_hours=None,
    now=t_next.timestamp(),
    schedule_window=_win(t_next),
  ) == (set(), set())
  assert select_due_revalidation_ids(
    {1: t0.timestamp(), 2: t_next.timestamp()},
    min_age_hours=0.0,
    max_age_hours=0.0,
    now=t_next.timestamp(),
  ) == ({1, 2}, set())

  # Unscheduled rolling fallback (schedule_window=None) paces 5/10 per cycle.
  rolling = {sid: t0.timestamp() for sid in range(1, 11)}
  ov_u, pa_u = select_due_revalidation_ids(
    rolling,
    min_age_hours=18.0,
    max_age_hours=42.0,
    now=(t0 + timedelta(hours=24)).timestamp(),
    schedule_window=None,
  )
  assert ov_u == set()
  assert pa_u == {1, 2, 3, 4, 5}

  # DST spring-forward (23h cycle: Mar 7 04:00 EST -> Mar 8 04:00 EDT).
  tz_ny = ZoneInfo("America/New_York")
  spring_prev = datetime(2026, 3, 7, 4, 0, 1, tzinfo=tz_ny).astimezone(
    timezone.utc
  )
  spring_day = datetime(2026, 3, 8, 4, 0, 1, tzinfo=tz_ny).astimezone(
    timezone.utc
  )
  assert (spring_day - spring_prev).total_seconds() == 23 * 3600
  dst_map = {sid: spring_prev.timestamp() for sid in range(1, 101)}
  ov_sp, pa_sp = select_due_revalidation_ids(
    dst_map,
    min_age_hours=18.0,
    max_age_hours=42.0,
    now=spring_day.timestamp(),
    schedule_window=_win(spring_day, "America/New_York"),
  )
  assert len(ov_sp) == 0 and len(pa_sp) == 50

  # DST fall-back (25h cycle: 2026-10-31 04:00 EDT -> 2026-11-01 04:00 EST).
  fall_prev = datetime(2026, 10, 31, 4, 0, 1, tzinfo=tz_ny).astimezone(
    timezone.utc
  )
  fall_day = datetime(2026, 11, 1, 4, 0, 1, tzinfo=tz_ny).astimezone(
    timezone.utc
  )
  assert (fall_day - fall_prev).total_seconds() == 25 * 3600
  fall_map = {sid: fall_prev.timestamp() for sid in range(1, 101)}
  ov_fa, pa_fa = select_due_revalidation_ids(
    fall_map,
    min_age_hours=18.0,
    max_age_hours=42.0,
    now=fall_day.timestamp(),
    schedule_window=_win(fall_day, "America/New_York"),
  )
  assert len(ov_fa) == 0 and len(pa_fa) == 50


@pytest.mark.asyncio
async def test_uncapped_candidates_probe_all_8_and_promote_best(
  tmp_path: Path,
) -> None:
  """Verify >3 candidates stay uncapped & #8 measured 1080p60 beats #1."""
  ts_bytes = _make_ts_bytes()
  bin_dir = tmp_path / "bin"
  bin_dir.mkdir(parents=True, exist_ok=True)
  ffprobe_script = bin_dir / "fake_ffprobe"
  ffprobe_script.write_text(
    f"""#!{sys.executable}
import json
import sys

url = sys.argv[-1]
if "/908." in url:
  streams = [{{"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080, "avg_frame_rate": "60000/1001"}}, {{"codec_type": "audio", "codec_name": "aac", "tags": {{"language": "eng"}}}}]
else:
  streams = [{{"codec_type": "video", "codec_name": "h264", "width": 1280, "height": 720, "avg_frame_rate": "30/1"}}, {{"codec_type": "audio", "codec_name": "aac", "tags": {{"language": "eng"}}}}]
print(json.dumps({{"streams": streams}}))
""",
    encoding="utf-8",
  )
  ffprobe_script.chmod(0o755)

  probed_paths: list[str] = []

  def stream_handler(request: web.Request) -> web.Response:
    probed_paths.append(request.path)
    return web.Response(
      status=200, headers={"Content-Type": "video/mp2t"}, body=ts_bytes
    )

  iptv_dir = make_mini_iptv_org_dir(
    tmp_path / "iptv",
    extra_channels=[{"id": "EightChan.ca", "name": "Eight", "country": "CA"}],
    extra_feeds=[
      {
        "channel": "EightChan.ca",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "languages": ["eng"],
      }
    ],
  )
  matcher = ThreeBandMatcher.from_store(IptvOrgStore(iptv_dir))

  streams = [
    XtreamStream(
      stream_id=900 + idx,
      name=f"CA EN: EIGHT {'FHD' if idx == 1 else f'FEED {idx} HD'}",
      category_name="CA",
    )
    for idx in range(1, 9)
  ]
  ch = LineupChannel(
    chno=101,
    channel_id="st_eight",
    gracenote_station_id="st_eight",
    name="Eight HD",
    group="Entertainment",
    language="en",
    is_hd=True,
  )
  lineup = CableLineup(
    lineup_id="CAN-0000001-X",
    provider="Test",
    market="MTL",
    postal_prefix="H3B",
    channels=[ch],
  )
  cfg = AppConfig(
    project_root=tmp_path,
    accounts=(make_test_account(upstream_username="u", upstream_password="s"),),
    xtream=XtreamConfig(server_url="http://panel.example:8080"),
    lineup=LineupConfig(lineup_id="CAN-0000001-X"),
    state=StateConfig(
      state_dir=Path("state"),
      mapping_path=Path("state/channel_mapping.json"),
    ),
    validation=ValidationConfig(),
  )
  catalog = XtreamCatalog(
    account=XtreamAccountInfo(username="u", status="Active", max_connections=1),
    categories={"1": "CA"},
    streams=streams,
  )
  side_a = SideACacheDocument(
    fingerprint="sa-8",
    iptv_org_revision=matcher.revision,
    languages_digest="l1",
    overrides_digest="none",
    entries={
      "st_eight": SideACacheEntry(
        station_id="st_eight",
        status="matched",
        channel_id="EightChan.ca",
        feed_id="Main",
      )
    },
  )
  side_b = SideBCacheDocument(
    fingerprint="sb-8",
    iptv_org_revision=matcher.revision,
    languages_digest="l1",
    preprocess_digest="none",
    overrides_digest="none",
    entries={
      ("CA", s.name): SideBCacheEntry(
        category_name="CA",
        stream_name=s.name,
        status="matched",
        channel_id="EightChan.ca",
        feed_id="Main",
        tech_tags=("FHD",) if i == 0 else ("HD",),
      )
      for i, s in enumerate(streams)
    },
  )

  doc = reconcile_two_sided_mapping(
    None, lineup, catalog, cfg, side_a=side_a, side_b=side_b, matcher=matcher
  )
  slot = doc.channels["st_eight"]
  assert len(slot.candidates) == 8
  assert slot.preferred_stream_id == 901

  async with MockHttpServer(stream_handler) as mock:
    validator = StreamValidator(
      cfg,
      catalog.account,
      session_factory=mock.session_factory,
      inter_probe_delay_sec=0.0,
      min_bytes_to_read=2048,
      use_ffprobe=True,
      detect_black_screen=False,
      check_audio_language=True,
    )
    validator.ffprobe_path = str(ffprobe_script)
    probed = await validate_mapping_candidates(
      doc, lineup, cfg, catalog.account, validator=validator
    )

  assert probed == 8
  assert len(probed_paths) == 8
  assert doc.channels["st_eight"].preferred_stream_id == 908
  assert doc.channels["st_eight"].preferred_source == "validated"
  assert doc.channels["st_eight"].candidates[0].stream_id == 908
  assert all(
    c.stream_fingerprint() for c in doc.channels["st_eight"].candidates
  )


def test_build_validation_plan_upstream_fingerprint_and_legacy_probes(
  tmp_path: Path,
) -> None:
  """Verify category/name/URL changes & empty legacy fingerprints schedule."""
  cfg = AppConfig(
    project_root=tmp_path,
    accounts=(make_test_account(upstream_username="u", upstream_password="s"),),
    xtream=XtreamConfig(server_url="http://panel.example:8080"),
    lineup=LineupConfig(lineup_id="CAN-0000001-X"),
    validation=ValidationConfig(
      unchanged=ValidationAgePolicy(18.0, None),
      failed=ValidationAgePolicy(1.0, None),
    ),
  )
  now_ts = datetime(2026, 6, 1, 4, 0, 1, tzinfo=timezone.utc).timestamp()
  fresh_iso = datetime.fromtimestamp(now_ts - 60.0, tz=timezone.utc).isoformat()

  ufp = compute_url_fingerprint("http://panel.example:8080/live/u/s/1.ts")
  c1 = CandidateRecord(
    stream_id=1,
    name="CA: FRESH",
    category_name="CA",
    url_fingerprint=ufp,
    validation_status="valid",
  )
  c2 = CandidateRecord(
    stream_id=2,
    name="CA: LEGACY",
    category_name="CA",
    url_fingerprint=compute_url_fingerprint(
      "http://panel.example:8080/live/u/s/2.ts"
    ),
    validation_status="valid",
  )
  c3 = CandidateRecord(
    stream_id=3,
    name="CA: RENAMED",
    category_name="CA",
    url_fingerprint=compute_url_fingerprint(
      "http://panel.example:8080/live/u/s/3.ts"
    ),
    validation_status="valid",
  )
  c4 = CandidateRecord(
    stream_id=4,
    name="CA: RECATEG",
    category_name="VIP",
    url_fingerprint=compute_url_fingerprint(
      "http://panel.example:8080/live/u/s/4.ts"
    ),
    validation_status="valid",
  )
  c5 = CandidateRecord(
    stream_id=5,
    name="CA: REURL",
    category_name="CA",
    url_fingerprint=compute_url_fingerprint("http://cdn.new/live/5.ts"),
    validation_status="valid",
  )
  doc = MappingDocument(
    lineup_id="CAN-0000001-X",
    channels={
      "ch1": ChannelMappingSlot(
        chno=1, channel_id="ch1", name="One", candidates=[c1, c2, c3, c4, c5]
      )
    },
  )
  shared = {
    1: ProbeResult(
      stream_id=1,
      url="",
      ok=True,
      checked_at=fresh_iso,
      stream_fingerprint=c1.stream_fingerprint(),
    ),
    2: ProbeResult(
      stream_id=2,
      url="",
      ok=True,
      checked_at=fresh_iso,
      stream_fingerprint="",  # Legacy probe without fingerprint
    ),
    3: ProbeResult(
      stream_id=3,
      url="",
      ok=True,
      checked_at=fresh_iso,
      stream_fingerprint=compute_stream_fingerprint(
        "CA", "CA: OLD NAME", c3.url_fingerprint
      ),
    ),
    4: ProbeResult(
      stream_id=4,
      url="",
      ok=True,
      checked_at=fresh_iso,
      stream_fingerprint=compute_stream_fingerprint(
        "CA", "CA: RECATEG", c4.url_fingerprint
      ),
    ),
    5: ProbeResult(
      stream_id=5,
      url="",
      ok=True,
      checked_at=fresh_iso,
      stream_fingerprint=compute_stream_fingerprint(
        "CA", "CA: REURL", compute_url_fingerprint("http://cdn.old/live/5.ts")
      ),
    ),
  }

  plan = build_validation_plan(doc, shared, cfg, now=now_ts)
  assert plan.new_or_changed_sids == {2, 3, 4, 5}
  assert plan.due_sids == {2, 3, 4, 5}
  assert 1 not in plan.due_sids
  task_fps = {t.stream.stream_id: t.stream_fingerprint for t in plan.tasks}
  assert task_fps[2] == c2.stream_fingerprint()


@pytest.mark.asyncio
async def test_zero_tuner_rebind_uses_sync_fast_path_without_preflight(
  tmp_path: Path,
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  """Verify matching-side rebind updates slot with 0 preflight/stream hits."""
  monkeypatch.setattr(validator_mod, "DEFAULT_USE_FFPROBE", False)
  monkeypatch.setattr(validator_mod, "DEFAULT_INTER_PROBE_DELAY_SEC", 0.0)
  monkeypatch.setattr(validator_mod, "DEFAULT_MIN_BYTES_TO_READ", 2048)

  ts_bytes = _make_ts_bytes(30)
  api_actions: list[str] = []
  stream_hits: list[int] = []

  async def handle_api(request: web.Request) -> web.Response:
    action = request.query.get("action", "")
    api_actions.append(action or "user_info")
    if not action:
      return web.json_response(
        {
          "user_info": {
            "username": "up_user",
            "status": "Active",
            "auth": 1,
            "active_cons": "0",
            "max_connections": "1",
          },
          "server_info": {"server_protocol": "http"},
        }
      )
    if action == "get_live_categories":
      return web.json_response([{"category_id": "1", "category_name": "CA"}])
    return web.json_response(
      [
        {
          "stream_id": 501,
          "name": "CA: STATION ALPHA",
          "category_id": "1",
          "epg_channel_id": "",
        }
      ]
    )

  async def handle_stream(request: web.Request) -> web.Response:
    sid = int(request.match_info["sid"].split(".")[0])
    stream_hits.append(sid)
    return web.Response(
      status=200, headers={"Content-Type": "video/mp2t"}, body=ts_bytes
    )

  app = web.Application()
  app.router.add_get("/player_api.php", handle_api)
  app.router.add_get("/live/{u}/{p}/{sid}", handle_stream)
  runner_web = web.AppRunner(app)
  await runner_web.setup()
  site = web.TCPSite(runner_web, "127.0.0.1", 0)
  await site.start()

  try:
    port = int(runner_web.addresses[0][1])
    write_mock_sd_snapshot(
      tmp_path / "state",
      make_mock_sd_lineup_payload(
        lineup_id="CAN-0000001-X",
        stations=[
          {
            "stationID": "101",
            "name": "ICI Radio-Canada Télé (Montréal)",
            "callsign": "CBFTDT",
            "affiliate": "SRC",
            "broadcastLanguage": ["fr"],
          },
          {
            "stationID": "102",
            "name": "CTV Montreal",
            "callsign": "CFCFDT",
            "affiliate": "CTV",
            "broadcastLanguage": ["en"],
          },
        ],
        channel_map=[
          {"stationID": "101", "channel": "101"},
          {"stationID": "102", "channel": "102"},
        ],
      ),
      saved_ts=datetime.now(timezone.utc).timestamp() - 60.0,
    )
    ov_path = tmp_path / "overrides.yaml"
    ov_path.write_text(
      """\
version: 1
playlist: "test"
overrides:
  - id: bind_alpha
    group_regex: "^CA$"
    title_regex: "STATION ALPHA"
    channel: "IciRadioCanadaTele.ca@CBFTDT"
""",
      encoding="utf-8",
    )
    creds_path = tmp_path / "credentials.yaml"
    _write_dummy_creds(creds_path)
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
      f"""\
credentials_file: "{creds_path}"
paths:
  cache_dir: "{tmp_path / "cache"}"
  state_dir: "{tmp_path / "state"}"
  log_dir: "{tmp_path / "logs"}"
  mapping_path: "{tmp_path / "state" / "channel_mapping.json"}"
  report_path: "{tmp_path / "output" / "report.json"}"
  xtream_output_dir: "{tmp_path / "output" / "xtream"}"
upstream_xtream:
  server_url: "http://127.0.0.1:{port}"
  stream_format: "ts"
  overrides_file: "{ov_path}"
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
  validation:
    enabled: true
    unchanged:
      min_age_hours: 18.0
      max_age_hours: 42.0
    failed:
      min_age_hours: 1.0
      max_age_hours: 6.0
  logos:
    enabled: false
  epg:
    verify: false
""",
      encoding="utf-8",
    )
    cfg = load_config(cfg_path)

    res1 = await PipelineRunner(cfg).run(PipelineRunOptions())
    assert res1.validation_probed_streams == 1
    assert stream_hits == [501]
    assert "user_info" in api_actions
    doc1 = load_mapping_document(cfg.mapping_path_for())
    assert doc1 is not None
    assert doc1.channels["101"].preferred_stream_id == 501
    assert doc1.channels["101"].preferred_source == "validated"

    # Rebind stream 501 on matching side ONLY (upstream stream unchanged).
    ov_path.write_text(
      """\
version: 1
playlist: "test"
overrides:
  - id: bind_alpha
    group_regex: "^CA$"
    title_regex: "STATION ALPHA"
    channel: "CTV.ca@CFCFDT"
""",
      encoding="utf-8",
    )
    api_actions.clear()
    stream_hits.clear()

    res2 = await PipelineRunner(cfg).run(
      PipelineRunOptions(phases=["match", "validate"])
    )
    assert res2.validation_due_streams == 0
    assert res2.validation_probed_streams == 0
    assert api_actions == []
    assert stream_hits == []
    doc2 = load_mapping_document(cfg.mapping_path_for())
    assert doc2 is not None
    assert doc2.channels["102"].preferred_stream_id == 501
    assert doc2.channels["102"].preferred_source == "validated"
  finally:
    await runner_web.cleanup()


@pytest.mark.asyncio
async def test_pass2_retry_tasks_and_checkpoint_interval_1(
  tmp_path: Path,
) -> None:
  """Verify Pass-2 eviction retry and `checkpoint_interval=1` writes."""
  active_remote = 0

  async def _fetcher(_url: str, _acct: Any) -> UpstreamTunerInfo:
    return UpstreamTunerInfo(
      status="Active",
      active_connections=active_remote,
      max_connections=2,
    )

  tracker = TunerUsageTracker(
    tmp_path / "tuner.json", upstream_fetcher=_fetcher
  )
  cfg = AppConfig(
    project_root=tmp_path,
    accounts=(make_test_account(upstream_username="u", upstream_password="s"),),
    xtream=XtreamConfig(server_url="http://up.example:8080"),
    lineup=LineupConfig(lineup_id="CAN-0000001-X"),
    validation=ValidationConfig(max_tuner_count=2),
  )
  await tracker.get_usage(cfg.xtream.server_url, cfg.accounts[0])

  lineup = CableLineup(
    lineup_id="CAN-0000001-X",
    provider="Test",
    market="MTL",
    postal_prefix="H3B",
    channels=[
      LineupChannel(
        chno=1, name="C1", group="G", language="en", channel_id="1"
      ),
      LineupChannel(
        chno=2, name="C2", group="G", language="en", channel_id="2"
      ),
    ],
  )
  doc = MappingDocument(
    lineup_id="CAN-0000001-X",
    channels={
      "1": ChannelMappingSlot(
        chno=1,
        channel_id="1",
        name="C1",
        preferred_stream_id=101,
        preferred_source="matched",
        candidates=[CandidateRecord(stream_id=101, name="C1", score=90.0)],
      ),
      "2": ChannelMappingSlot(
        chno=2,
        channel_id="2",
        name="C2",
        preferred_stream_id=102,
        preferred_source="matched",
        candidates=[CandidateRecord(stream_id=102, name="C2", score=90.0)],
      ),
    },
  )

  attempts: dict[int, int] = {101: 0, 102: 0}

  async def _no_sleep(_sec: float) -> None:
    await asyncio.sleep(0)

  class _Pass2RetryValidator(StreamValidator):
    async def _execute_two_stage_probe(
      self,
      stream: XtreamStream,
      client: aiohttp.ClientSession,
      *,
      allow_audio_only: bool = False,
    ) -> ProbeResult:
      nonlocal active_remote
      _ = (client, allow_audio_only)
      sid = stream.stream_id
      attempts[sid] += 1
      if sid == 101 and attempts[101] == 1:
        return ProbeResult(
          stream_id=101,
          url="http://up.example:8080/live/u/s/101.ts",
          ok=False,
          error="Stream read timed out",
        )
      if sid == 102 and attempts[102] == 1:
        for _ in range(100):
          if 101 in self._recent_stage1_fail_sids:
            break
          await asyncio.sleep(0.005)
        active_remote = 1
        return ProbeResult(
          stream_id=102,
          url="http://up.example:8080/live/u/s/102.ts",
          ok=False,
          http_status=200,
          ffprobe_checked=True,
          error="ffprobe failed: End of file",
        )
      return ProbeResult(
        stream_id=sid,
        url=f"http://up.example:8080/live/u/s/{sid}.ts",
        ok=True,
        http_status=200,
        ts_sync_verified=True,
        video_codec="h264",
        width=1280,
        height=720,
      )

  val = _Pass2RetryValidator(
    cfg,
    XtreamAccountInfo(username="u", max_connections=2),
    tuner_usage=tracker,
    tuner_server_url=cfg.xtream.server_url,
    initial_concurrency=2,
    preemption_settle_sec=0.0,
    sleep_fn=_no_sleep,
  )
  mpath = tmp_path / "state" / "channel_mapping.json"
  ppath = tmp_path / "state" / "stream_probes.json"
  probed = await validate_mapping_candidates(
    doc,
    lineup,
    cfg,
    validator=val,
    checkpoint_path=mpath,
    probes_checkpoint_path=ppath,
    checkpoint_interval=1,
  )
  assert probed == 2
  assert attempts == {101: 2, 102: 2}
  assert val.rolled_back_sids == set()
  assert doc.channels["1"].preferred_source == "validated"
  assert doc.channels["2"].preferred_source == "validated"
  assert mpath.is_file() and ppath.is_file()
  assert (
    json.loads(mpath.read_text(encoding="utf-8"))["channels"]["1"][
      "preferred_source"
    ]
    == "validated"
  )
  assert set(load_stream_probe_cache(ppath)) == {101, 102}

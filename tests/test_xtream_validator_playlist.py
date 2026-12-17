"""Tests for Xtream client, two-stage validator, M3U8 export, and CLI."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from aiohttp import web

from bellhop.cli import main
from bellhop.config import (
  AppConfig,
  LineupConfig,
  OutputConfig,
  ValidationConfig,
  XtreamConfig,
)
from bellhop.pipeline.catalog_fetcher import fetch_daily_iptv_catalog
from bellhop.pipeline.lineup_loader import CableLineup
from bellhop.pipeline.models import (
  LineupChannel,
  MappedChannel,
  MatchCandidate,
  XtreamAccountInfo,
  XtreamStream,
)
from bellhop.pipeline.playlist import build_report_dict, resolve_playback_url
from bellhop.pipeline.validator import (
  StreamValidator,
  effective_concurrency,
  has_mpegts_sync,
)
from bellhop.xtream import fetch_xtream_catalog
from tests.conftest import (
  TEST_PASSWORD_HASH,
  make_mock_sd_lineup_payload,
  make_test_account,
  write_mock_sd_snapshot,
)
from tests.http_mock import MockHttpServer


def _make_mpegts_payload(packets: int = 60) -> bytes:
  """Construct valid 188-byte MPEG-TS packets starting with 0x47 sync byte."""
  pkt = bytes([0x47, 0x40, 0x00, 0x10]) + (b"\xff" * 184)
  assert len(pkt) == 188
  return pkt * packets


@pytest.mark.asyncio
async def test_fetch_xtream_catalog_and_cache(tmp_path: Path) -> None:
  calls = {"count": 0}

  def handler(request: web.Request) -> web.Response:
    calls["count"] += 1
    action = request.query.get("action")
    if action is None:
      return web.json_response(
        {
          "user_info": {
            "username": "demo",
            "password": "secret_password",
            "auth": 1,
            "status": "Active",
            "active_cons": "0",
            "max_connections": "2",
            "allowed_output_formats": ["ts", "m3u8"],
          },
          "server_info": {"server_protocol": "http", "port": "8080"},
        }
      )
    if action == "get_live_categories":
      return web.json_response(
        [{"category_id": "12", "category_name": "Canada | French"}]
      )
    if action == "get_live_streams":
      return web.json_response(
        [
          {
            "num": 1,
            "name": "QC | RDS FHD",
            "stream_type": "live",
            "stream_id": 9001,
            "stream_icon": "http://img.example/rds.png",
            "epg_channel_id": "RDS.ca",
            "category_id": "12",
          }
        ]
      )
    return web.Response(status=400)

  cfg = AppConfig(
    project_root=tmp_path,
    accounts=(
      make_test_account(
        upstream_username="demo", upstream_password="secret_password"
      ),
    ),
    xtream=XtreamConfig(
      server_url="http://panel.example:8080",
      cache_dir=Path("cache"),
      cache_ttl_hours=12.0,
    ),
  )

  async with MockHttpServer(handler) as mock, mock.new_session() as client:
    cfg.xtream.server_url = mock.base_url
    cat1 = await fetch_xtream_catalog(cfg, client=client)
    assert not cat1.from_cache
    assert cat1.account.max_connections == 2
    assert len(cat1.streams) == 1
    assert cat1.streams[0].category_name == "Canada | French"
    assert calls["count"] == 3

    # `fetch_daily_iptv_catalog` persists a single authoritative state cache
    # with zero upstream password leaks and serves subsequent calls from disk.
    res1 = await fetch_daily_iptv_catalog(cfg, client=client)
    assert not res1.from_cache
    assert calls["count"] == 6
    res2 = await fetch_daily_iptv_catalog(cfg, client=client)
    assert res2.from_cache
    assert len(res2.catalog.streams) == 1
    assert calls["count"] == 6

  # Verify password was sanitized before writing cache file
  cache_files = list(
    (tmp_path / "state" / "catalogs").glob("iptv_catalog_*.json")
  )
  assert len(cache_files) == 1
  assert "secret_password" not in cache_files[0].read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_validator_candidate_fallback_and_hls(tmp_path: Path) -> None:
  ts_bytes = _make_mpegts_payload(55)
  assert has_mpegts_sync(ts_bytes)

  def stream_handler(request: web.Request) -> web.Response:
    path = request.path
    if path.endswith("/1001.ts"):
      # Dead stream #1
      return web.Response(status=502, text="Bad Gateway")
    if path.endswith("/1002.ts"):
      # Working MPEG-TS stream #2
      return web.Response(
        status=200,
        headers={"Content-Type": "video/mp2t"},
        body=ts_bytes,
      )
    if path.endswith("/2001.m3u8"):
      manifest = (
        "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=4000000\nhls/variant.m3u8\n"
      )
      return web.Response(
        status=200,
        headers={"Content-Type": "application/vnd.apple.mpegurl"},
        text=manifest,
      )
    if path.endswith("/hls/variant.m3u8"):
      media = "#EXTM3U\n#EXTINF:4.0,\nseg0.ts\n"
      return web.Response(
        status=200,
        headers={"Content-Type": "application/vnd.apple.mpegurl"},
        text=media,
      )
    if path.endswith("/hls/seg0.ts"):
      return web.Response(
        status=200,
        headers={"Content-Type": "video/mp2t"},
        body=ts_bytes,
      )
    return web.Response(status=404)

  cfg = AppConfig(
    project_root=tmp_path,
    accounts=(make_test_account(upstream_username="u", upstream_password="p"),),
    xtream=XtreamConfig(
      server_url="http://panel.example:8080",
      stream_format="ts",
    ),
    validation=ValidationConfig(max_tuner_count=4),
  )
  account = XtreamAccountInfo(username="u", status="Active", max_connections=1)
  assert effective_concurrency(cfg, account) == 1

  ch_rds = LineupChannel(
    chno=1108,
    sd_chno=108,
    name="RDS",
    group="Francophone - Sports",
    language="fr",
  )
  s_dead = XtreamStream(stream_id=1001, name="QC | RDS Primary FHD")
  s_good = XtreamStream(stream_id=1002, name="QC | RDS Backup HD")
  m_rds = MappedChannel(
    channel=ch_rds,
    candidates=[
      MatchCandidate(stream=s_dead, score=95.0, reasons=["exact"]),
      MatchCandidate(stream=s_good, score=88.0, reasons=["exact"]),
    ],
  )

  ch_ctv = LineupChannel(
    chno=1201,
    sd_chno=201,
    name="CTV (Montréal)",
    group="English",
    language="en",
  )
  s_hls = XtreamStream(
    stream_id=2001,
    name="CA | CTV Montreal HLS",
    direct_source="http://panel.example:8080/live/u/p/2001.m3u8",
  )
  async with MockHttpServer(stream_handler) as mock:
    validator = StreamValidator(
      cfg,
      account,
      session_factory=mock.session_factory,
      inter_probe_delay_sec=0.0,
      min_bytes_to_read=4096,
      use_ffprobe=False,
    )
    await validator.validate_mappings([m_rds])

    assert m_rds.probes_attempted == 2
    assert m_rds.selected is not None
    assert m_rds.selected.stream.stream_id == 1002
    assert (
      m_rds.probe is not None
      and m_rds.probe.ok
      and m_rds.probe.ts_sync_verified
    )

    # Also verify HLS playlist -> variant -> segment traversal
    cfg.xtream.stream_format = "m3u8"
    m_ctv = MappedChannel(
      channel=ch_ctv,
      candidates=[MatchCandidate(stream=s_hls, score=92.0)],
    )
    hls_validator = StreamValidator(
      cfg,
      account,
      session_factory=mock.session_factory,
      inter_probe_delay_sec=0.0,
      min_bytes_to_read=4096,
      use_ffprobe=False,
    )
    await hls_validator.validate_mappings([m_ctv])
    assert m_ctv.selected is not None
    assert m_ctv.probe is not None and m_ctv.probe.ok and m_ctv.probe.is_hls


def test_playlist_numbering_modes_and_password_redaction(
  tmp_path: Path,
) -> None:
  lineup = CableLineup(
    provider="Bell Fibe TV",
    market="Montréal, QC",
    postal_prefix="H3B",
    channels=[
      LineupChannel(
        chno=1101,
        sd_chno=101,
        name="ICI Radio-Canada Télé (Montréal)",
        group="Francophone - Généralistes",
        language="fr",
        tvg_id="CBFT.ca",
      )
    ],
  )
  stream = XtreamStream(
    stream_id=777,
    name="QC | ICI Radio-Canada Montreal FHD",
    stream_icon="http://logo/cbft.png",
  )
  mapped = MappedChannel(
    channel=lineup.channels[0],
    selected=MatchCandidate(stream=stream, score=99.0, reasons=["exact"]),
    candidates=[MatchCandidate(stream=stream, score=99.0, reasons=["exact"])],
  )

  acct_alice = make_test_account(
    account_id="alice",
    email="alice@example.com",
    upstream_username="alice",
    upstream_password="super_secret_pw",
    pipeline=True,
  )
  acct_bob = make_test_account(
    account_id="bob",
    email="bob@example.com",
    xtream_username="bobstream",
    xtream_password="bobstreampw",
    upstream_username="bob",
    upstream_password="bobs_other_secret",
    pipeline=False,
  )
  cfg = AppConfig(
    project_root=tmp_path,
    accounts=(acct_alice, acct_bob),
    xtream=XtreamConfig(
      server_url="http://panel.example:8080",
      stream_format="ts",
    ),
    lineup=LineupConfig(),
    output=OutputConfig(),
  )

  url_alice = resolve_playback_url(mapped, cfg)
  assert (
    url_alice == "http://panel.example:8080/live/alice/super_secret_pw/777.ts"
  )
  url_bob = resolve_playback_url(mapped, cfg, account=acct_bob)
  assert (
    url_bob == "http://panel.example:8080/live/bob/bobs_other_secret/777.ts"
  )

  report = build_report_dict(lineup, [mapped], cfg, total_catalog_streams=1)
  assert report["summary"]["active_channels_emitted"] == 1
  assert "super_secret_pw" not in json.dumps(report)
  assert "bobs_other_secret" not in json.dumps(report)


def _seed_playlist_sd_snapshot(state_dir: Path) -> None:
  write_mock_sd_snapshot(
    state_dir,
    make_mock_sd_lineup_payload(
      lineup_id="CAN-0000001-X",
      provider="Sample Fiber TV",
      market="Montréal, QC",
      stations=[
        {
          "stationID": "10101",
          "name": "ICI Radio-Canada Télé (Montréal)",
          "callsign": "CBFTDT",
          "affiliate": "SRC",
          "broadcastLanguage": ["fr"],
          "descriptionLanguage": ["fr"],
          "broadcaster": {
            "city": "Montréal",
            "state": "QC",
            "country": "CAN",
          },
        },
        {
          "stationID": "10103",
          "name": "TVA Montreal",
          "callsign": "CFTMDT",
          "affiliate": "TVA",
          "broadcastLanguage": ["fr"],
          "descriptionLanguage": ["fr"],
          "broadcaster": {
            "city": "Montréal",
            "state": "QC",
            "country": "CAN",
          },
        },
        {
          "stationID": "10402",
          "name": "TSN2 HD",
          "callsign": "TSN2HD",
          "affiliate": "TSN",
          "broadcastLanguage": ["en"],
          "descriptionLanguage": ["en"],
          "isHD": True,
        },
        {
          "stationID": "10148",
          "name": "Canal M (FM)",
          "callsign": "VMB",
          "broadcastLanguage": ["fr"],
          "descriptionLanguage": ["fr"],
        },
        {
          "stationID": "10901",
          "name": "Stingray Classic Rock",
          "callsign": "SROCK",
          "broadcastLanguage": ["en"],
          "descriptionLanguage": ["en"],
        },
      ],
      channel_map=[
        {"stationID": "10101", "channel": "101"},
        {"stationID": "10101", "channel": "1101"},
        {"stationID": "10148", "channel": "148"},
        {"stationID": "10901", "channel": "901"},
        {"stationID": "10103", "channel": "1103"},
        {"stationID": "10402", "channel": "1402"},
      ],
    ),
  )


def test_cli_build_from_local_json(tmp_path: Path) -> None:
  _seed_playlist_sd_snapshot(tmp_path / "state")
  sample_json = tmp_path / "xtream_streams.json"
  sample_json.write_text(
    json.dumps(
      [
        {
          "stream_id": 11,
          "name": "CA FR: ICI RADIO-CANADA MONTREAL FHD",
          "category_name": "CA| FR",
        },
        {
          "stream_id": 12,
          "name": "CA FR: TVA MONTREAL FHD",
          "category_name": "CA| FR",
        },
        {
          "stream_id": 13,
          "name": "CA EN: TSN 2 FHD",
          "category_name": "CA| Sports",
        },
      ]
    ),
    encoding="utf-8",
  )
  creds_path = tmp_path / "credentials.yaml"
  creds_path.write_text(
    f"""\
accounts:
  primary:
    email: "primary@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    xtream_username: "bell1111"
    xtream_password: "bell2222"
    upstream_username: "u1"
    upstream_password: "p1"
    pipeline: true
""",
    encoding="utf-8",
  )
  out_report = tmp_path / "report.json"
  xtream_dir = tmp_path / "xtream_build"
  cfg_path = tmp_path / "config.yaml"
  cfg_path.write_text(
    f"""\
credentials_file: "{creds_path}"
paths:
  cache_dir: "{tmp_path / "cache"}"
  state_dir: "{tmp_path / "state"}"
  seed_json: "{sample_json}"
  report_path: "{out_report}"
  xtream_output_dir: "{xtream_dir}"
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
  epg:
    verify: false
""",
    encoding="utf-8",
  )

  rc = main(["run", "-c", str(cfg_path), "--skip", "validate", "--quiet"])
  assert rc == 0
  streams = json.loads(
    (xtream_dir / "get_live_streams.json").read_text(encoding="utf-8")
  )
  emitted_chnos = {int(s["num"]) for s in streams}
  assert {1101, 1103, 1402}.issubset(emitted_chnos)


def test_full_lineup_and_canonical_dedup_keeps_all_slots_with_coalesced_epg(
  tmp_path: Path,
) -> None:
  _seed_playlist_sd_snapshot(tmp_path / "state1")
  sample_json = tmp_path / "xtream_streams.json"
  sample_json.write_text(
    json.dumps(
      [
        {
          "stream_id": 11,
          "name": "CA FR: ICI RADIO-CANADA MONTREAL FHD",
          "category_name": "CA| FR",
        },
        {"stream_id": 14, "name": "CA FR: CANAL M", "category_name": "CA| FR"},
        {
          "stream_id": 15,
          "name": "CA EN: STINGRAY CLASSIC ROCK",
          "category_name": "CA| EN",
        },
      ]
    ),
    encoding="utf-8",
  )
  creds_path = tmp_path / "credentials.yaml"
  creds_path.write_text(
    f"""\
accounts:
  primary:
    email: "primary@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    xtream_username: "bell1111"
    xtream_password: "bell2222"
    upstream_username: "u1"
    upstream_password: "p1"
    pipeline: true
""",
    encoding="utf-8",
  )
  xtream_full = tmp_path / "xtream1"

  cfg_full = tmp_path / "config_full.yaml"
  cfg_full.write_text(
    f"""\
credentials_file: "{creds_path}"
paths:
  cache_dir: "{tmp_path / "cache1"}"
  state_dir: "{tmp_path / "state1"}"
  seed_json: "{sample_json}"
  report_path: "{tmp_path / "r1.json"}"
  xtream_output_dir: "{xtream_full}"
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
  validation:
    enabled: false
  epg:
    verify: false
""",
    encoding="utf-8",
  )

  # Emits full lineup {101, 148, 901, 1101}, marks SD mirror 101 duplicate
  # pointing to canonical HD 1101, and coalesces their EPG ID.
  assert main(["-c", str(cfg_full), "--quiet"]) == 0
  full_streams = json.loads(
    (xtream_full / "get_live_streams.json").read_text(encoding="utf-8")
  )
  by_no = {int(s["num"]): s for s in full_streams}
  assert {101, 148, 901, 1101}.issubset(by_no)
  assert by_no[101]["guide"]["is_duplicate"] is True
  assert by_no[101]["guide"]["canonical_chno"] == 1101
  assert by_no[101]["category_ids"] == [1]
  assert by_no[101]["epg_channel_id"] == by_no[1101]["epg_channel_id"]
  assert by_no[1101]["guide"]["is_duplicate"] is False
  assert by_no[148]["guide"]["is_duplicate"] is False
  assert by_no[901]["guide"]["is_duplicate"] is False


def test_exported_semantic_groups_preserve_surviving_validated_channels(
  tmp_path: Path,
) -> None:
  """Verify exported semantic categories reflect surviving channels only."""
  from bellhop.pipeline.xtream_exporter import build_xtream_export_bundle

  lineup = CableLineup(
    lineup_id="CAN-0000001-X",
    provider="Bell Fibe TV",
    market="Montréal, QC",
    postal_prefix="H3B",
    channels=[
      # Unmatched channels are omitted; surviving groups drop empty buckets.
      LineupChannel(
        chno=1520, name="Dead Doc", group="Science & Docs", language="en"
      ),
      LineupChannel(
        chno=1522, name="History", group="Science & Docs", language="en"
      ),
      LineupChannel(
        chno=1528, name="Discovery", group="Science & Docs", language="en"
      ),
      LineupChannel(
        chno=1600,
        name="Dead Lifestyle",
        group="Entertainment & Lifestyle",
        language="en",
      ),
      LineupChannel(
        chno=1602,
        name="HGTV",
        group="Entertainment & Lifestyle",
        language="en",
      ),
      LineupChannel(
        chno=1660,
        name="Slice",
        group="Entertainment & Lifestyle",
        language="en",
      ),
      LineupChannel(
        chno=2309,
        name="International Barker",
        group="Entertainment & Lifestyle",
        language="en",
      ),
    ],
  )

  def _ok_cand(sid: int, title: str) -> MatchCandidate:
    return MatchCandidate(
      stream=XtreamStream(stream_id=sid, name=title),
      score=100.0,
      reasons=["exact"],
      quality_tier="hd",
    )

  ch_map = {c.chno: c for c in lineup.channels}
  mappings = [
    MappedChannel(channel=ch_map[1520], candidates=[], selected=None),
    MappedChannel(
      channel=ch_map[1522],
      candidates=[_ok_cand(1, "History")],
      selected=_ok_cand(1, "History"),
    ),
    MappedChannel(
      channel=ch_map[1528],
      candidates=[_ok_cand(2, "Discovery")],
      selected=_ok_cand(2, "Discovery"),
    ),
    MappedChannel(channel=ch_map[1600], candidates=[], selected=None),
    MappedChannel(
      channel=ch_map[1602],
      candidates=[_ok_cand(3, "HGTV")],
      selected=_ok_cand(3, "HGTV"),
    ),
    MappedChannel(
      channel=ch_map[1660],
      candidates=[_ok_cand(4, "Slice")],
      selected=_ok_cand(4, "Slice"),
    ),
    MappedChannel(channel=ch_map[2309], candidates=[], selected=None),
  ]

  cfg = AppConfig(
    project_root=tmp_path,
    lineup=LineupConfig(),
  )

  report = build_report_dict(lineup, mappings, cfg)
  assert set(report["groups"].keys()) == {
    "Science & Docs",
    "Entertainment & Lifestyle",
  }

  xt_bundle = build_xtream_export_bundle(lineup, mappings, cfg)
  assert [c.category_name for c in xt_bundle.categories] == [
    "All",
    "Science & Docs",
    "Entertainment & Lifestyle",
  ]
  assert {s.category_name for s in xt_bundle.streams} == {
    "Science & Docs",
    "Entertainment & Lifestyle",
  }


@pytest.mark.asyncio
async def test_validator_and_report_redact_secrets_inside_error_strings(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  """Verify `ProbeResult.to_dict` and `StreamValidator` scrub error secrets."""
  from bellhop.pipeline.models import ProbeResult

  raw_probe = ProbeResult(
    stream_id=777,
    url="http://provider.example/live/alice/s3cr3t_pw/777.ts",
    ok=False,
    error=(
      "ffprobe failed: http://provider.example/live/alice/s3cr3t_pw/777.ts: "
      "s3cr3t_pw rejected"
    ),
  )
  redacted_dict = raw_probe.to_dict(redact_secret="s3cr3t_pw")
  assert "s3cr3t_pw" not in str(redacted_dict["url"])
  assert "s3cr3t_pw" not in str(redacted_dict["error"])
  assert "***" in str(redacted_dict["error"])

  ch = LineupChannel(chno=1101, name="RDS", group="Sports", language="fr")
  stream = XtreamStream(stream_id=777, name="CA: RDS")
  cand = MatchCandidate(
    stream=stream, score=100.0, reasons=["exact"], quality_tier="hd"
  )
  cfg = AppConfig(
    project_root=tmp_path,
    accounts=(
      make_test_account(
        upstream_username="alice", upstream_password="s3cr3t_pw"
      ),
    ),
    xtream=XtreamConfig(
      server_url="http://provider.example",
      stream_format="ts",
    ),
    validation=ValidationConfig(),
  )

  ts_payload = _make_mpegts_payload(20)

  def _ok_stream(_req: web.Request) -> web.Response:
    return web.Response(
      status=200, headers={"Content-Type": "video/mp2t"}, body=ts_payload
    )

  class _FakeProc:
    returncode = 1

    async def communicate(self) -> tuple[bytes, bytes]:
      return (
        b"",
        b"http://provider.example/live/alice/s3cr3t_pw/777.ts: Server error",
      )

  async def _fake_exec(*_args: object, **_kwargs: object) -> _FakeProc:
    return _FakeProc()

  monkeypatch.setattr("asyncio.create_subprocess_exec", _fake_exec)

  async with MockHttpServer(_ok_stream) as mock, mock.new_session() as client:
    validator = StreamValidator(
      cfg,
      XtreamAccountInfo(username="alice", max_connections=1),
      session_factory=mock.session_factory,
      inter_probe_delay_sec=0.0,
      min_bytes_to_read=512,
      use_ffprobe=True,
      detect_black_screen=False,
    )
    validator.ffprobe_path = "/usr/bin/ffprobe"
    res = await validator.probe_stream(stream, client)
    assert res.ok is False
    assert res.error is not None
    assert "s3cr3t_pw" not in res.error

  mapped = MappedChannel(
    channel=ch, candidates=[cand], selected=cand, probe=res
  )
  report = build_report_dict(
    CableLineup(
      lineup_id="TEST",
      provider="TestTV",
      market="Test",
      postal_prefix="",
      channels=[ch],
    ),
    [mapped],
    cfg,
  )
  assert "s3cr3t_pw" not in json.dumps(report)

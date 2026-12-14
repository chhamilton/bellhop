"""Tests for Stage 2/3 blackdetect, audio language, and stateful state."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from aiohttp import web

from bellhop.config import (
  AppConfig,
  LineupConfig,
  StateConfig,
  ValidationConfig,
  XtreamConfig,
)
from bellhop.pipeline.iptv_org import IptvOrgStore
from bellhop.pipeline.lineup_loader import CableLineup
from bellhop.pipeline.mapping_state import (
  ChannelMappingSlot,
  MappingDocument,
  load_mapping_document,
  reconcile_two_sided_mapping,
  save_mapping_document,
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
  XtreamAccountInfo,
  XtreamStream,
)
from bellhop.pipeline.validator import (
  StreamValidator,
  check_audio_language_compatibility,
  normalize_audio_language_code,
  parse_blackdetect_duration,
)
from bellhop.xtream import XtreamCatalog
from tests.conftest import make_mini_iptv_org_dir
from tests.http_mock import MockHttpServer


def _make_mpegts_payload(packets: int = 55) -> bytes:
  pkt = bytes([0x47, 0x40, 0x00, 0x10]) + (b"\xff" * 184)
  return pkt * packets


def _slot_by_chno(doc: MappingDocument, chno: int) -> ChannelMappingSlot:
  return next(sl for sl in doc.channels.values() if sl.chno == chno)


def _write_fake_ffprobe_and_ffmpeg(bin_dir: Path) -> tuple[str, str]:
  """Create executable `ffprobe` and `ffmpeg` test stubs keyed by URL."""
  bin_dir.mkdir(parents=True, exist_ok=True)
  py = sys.executable

  ffprobe_script = bin_dir / "fake_ffprobe"
  ffprobe_script.write_text(
    f"""#!{py}
import json
import sys

url = sys.argv[-1]
if "/4001." in url:
  # Valid H.264/AAC French headers, but pure black frames (caught in Stage 3)
  streams = [
    {{"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080, "avg_frame_rate": "30000/1001"}},
    {{"codec_type": "audio", "codec_name": "aac", "tags": {{"language": "fra"}}}},
  ]
elif "/5001." in url:
  # Cross-wired English feed (e.g. Yes TV on a Telemagino stream ID!)
  streams = [
    {{"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080, "avg_frame_rate": "60/1"}},
    {{"codec_type": "audio", "codec_name": "aac", "tags": {{"LANGUAGE": "eng"}}}},
  ]
elif "/5002." in url:
  # Bilingual or French track present alongside undetermined track
  streams = [
    {{"codec_type": "video", "codec_name": "h264", "width": 1280, "height": 720, "avg_frame_rate": "30/1"}},
    {{"codec_type": "audio", "codec_name": "ac3", "tags": {{"language": "und"}}}},
    {{"codec_type": "audio", "codec_name": "aac", "tags": {{"language": "fre"}}}},
  ]
elif "/6001." in url:
  # Untagged raw restream (no language tag -> neutral, must NOT be rejected)
  streams = [
    {{"codec_type": "video", "codec_name": "hevc", "width": 1920, "height": 1080, "r_frame_rate": "60/1"}},
    {{"codec_type": "audio", "codec_name": "aac", "tags": {{"language": "und"}}}},
  ]
elif "/7001." in url:
  # Muxer-defaulted 'eng' tag on a working French feed (e.g. 146 Télé-Québec)
  streams = [
    {{"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080, "avg_frame_rate": "30/1"}},
    {{"codec_type": "audio", "codec_name": "aac", "tags": {{"language": "eng"}}}},
  ]
else:
  streams = [
    {{"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080, "avg_frame_rate": "30/1"}},
    {{"codec_type": "audio", "codec_name": "aac", "tags": {{"language": "fra"}}}},
  ]

print(json.dumps({{"streams": streams}}))
""",
    encoding="utf-8",
  )
  ffprobe_script.chmod(0o755)

  ffmpeg_log = bin_dir / "ffmpeg_args.log"
  ffmpeg_script = bin_dir / "fake_ffmpeg"
  ffmpeg_script.write_text(
    f"""#!{py}
from pathlib import Path
import sys

args = " ".join(sys.argv[1:])
with Path({str(ffmpeg_log)!r}).open("a", encoding="utf-8") as fh:
  fh.write(args + "\\n")
if "/4001." in args:
  # Pure black 1.50s window -> triggers blackdetect rejection
  sys.stderr.write("[blackdetect @ 0x7f01] black_start:0 black_end:1.50 black_duration:1.50\\n")
elif "/5002." in args:
  # Brief 0.20s scene transition -> well below 85% threshold, must pass
  sys.stderr.write("[blackdetect @ 0x7f01] black_start:0.40 black_end:0.60 black_duration:0.20\\n")
sys.exit(0)
""",
    encoding="utf-8",
  )
  ffmpeg_script.chmod(0o755)

  return str(ffprobe_script), str(ffmpeg_script)


def test_language_normalization_and_blackdetect_parsing_helpers() -> None:
  assert normalize_audio_language_code("fra") == "fr"
  assert normalize_audio_language_code("FRE") == "fr"
  assert normalize_audio_language_code("en-US") == "en"
  assert normalize_audio_language_code("und") is None
  assert normalize_audio_language_code("mul") is None
  assert normalize_audio_language_code("") is None

  assert check_audio_language_compatibility("fr", ["en"]) == (False, False)
  assert check_audio_language_compatibility("fr", ["en", "fra"]) == (True, True)
  assert check_audio_language_compatibility("fr", ["und"]) == (True, False)
  assert check_audio_language_compatibility(
    "fr", ["en"], allow_audio_only=True
  ) == (
    True,
    False,
  )

  stderr_sample = (
    "[blackdetect @ 0x1] black_start:0 black_end:0.75 black_duration:0.75\n"
    "[blackdetect @ 0x1] black_start:0.80 black_end:1.50 black_duration:0.70\n"
  )
  assert parse_blackdetect_duration(stderr_sample) == pytest.approx(1.45)


@pytest.mark.asyncio
async def test_black_screen_rejection_and_slot_relative_audio_language_failover_and_state(
  tmp_path: Path,
) -> None:
  ts_bytes = _make_mpegts_payload()
  ffprobe_bin, ffmpeg_bin = _write_fake_ffprobe_and_ffmpeg(tmp_path / "bin")

  def stream_handler(request: web.Request) -> web.Response:
    if "/7002." in request.path:
      return web.Response(status=502, text="Bad Gateway")
    return web.Response(
      status=200,
      headers={"Content-Type": "video/mp2t"},
      body=ts_bytes,
    )

  lineup = CableLineup(
    lineup_id="CAN-0000001-X",
    provider="Bell Fibe TV",
    market="Montréal, QC",
    postal_prefix="H3B",
    channels=[
      # 1143: Top candidate #4001 is pure black -> must fail over to #4002!
      LineupChannel(
        chno=1143,
        name="Canal Famille",
        group="French — Kids & Family",
        language="fr",
      ),
      # 1140: Top candidate #5001 has English audio (Yes TV!) -> must demote
      # #5001 for 1140 and pick #5002 (fra)!
      LineupChannel(
        chno=1140,
        name="Télétoon",
        group="French — Kids & Family",
        language="fr",
      ),
      # 1651: English channel sharing #5001 -> must ACCEPT #5001 (en == en) from
      # cache!
      LineupChannel(
        chno=1651,
        name="Yes TV",
        group="Broadcast & Networks",
        language="en",
      ),
      # 1120: Untagged audio ("und") on #6001 -> treated as neutral and
      # accepted!
      LineupChannel(
        chno=1120,
        name="Addik",
        group="French — Entertainment & Lifestyle",
        language="fr",
      ),
      # 146: #7001 has muxer-stamped 'eng' audio while #7002 is dead (HTTP 502)
      # ->
      # must probe #7002 first, then select #7001 as last-resort fallback!
      LineupChannel(
        chno=146,
        name="Télé-Québec",
        group="French — Broadcast & General",
        language="fr",
      ),
    ],
  )

  catalog = XtreamCatalog(
    account=XtreamAccountInfo(username="u", status="Active", max_connections=1),
    categories={"1": "CA| FR", "2": "CA| EN"},
    streams=[
      XtreamStream(
        stream_id=4001, name="CA FR: CANAL FAMILLE FHD", epg_channel_id="CF.ca"
      ),
      XtreamStream(
        stream_id=4002, name="CA FR: CANAL FAMILLE HD", epg_channel_id=""
      ),
      XtreamStream(
        stream_id=5001,
        name="CA FR: TELEMAGINO FHD",
        epg_channel_id="Telemagino.ca",
      ),
      XtreamStream(
        stream_id=5002, name="CA FR: TELETOON HD", epg_channel_id=""
      ),
      XtreamStream(
        stream_id=6001, name="CA FR: ADDIK FHD", epg_channel_id="Addik.ca"
      ),
      XtreamStream(
        stream_id=7001,
        name="CA FR: TELE QUEBEC FHD",
        epg_channel_id="TeleQuebec.ca",
      ),
      XtreamStream(
        stream_id=7002, name="CA FR: TELE QUEBEC HD", epg_channel_id=""
      ),
    ],
  )

  from tests.conftest import make_test_account

  cfg = AppConfig(
    project_root=tmp_path,
    accounts=(
      make_test_account(upstream_username="u", upstream_password="secret"),
    ),
    xtream=XtreamConfig(
      server_url="http://panel.example:8080",
      stream_format="ts",
    ),
    lineup=LineupConfig(lineup_id="CAN-0000001-X"),
    state=StateConfig(
      state_dir=Path("state"),
      mapping_path=Path("state/channel_mapping.json"),
    ),
    validation=ValidationConfig(
      concurrency=1,
      inter_probe_delay_sec=0.0,
      min_bytes_to_read=2048,
      use_ffprobe=True,
      detect_black_screen=True,
      black_sample_sec=1.5,
      check_audio_language=True,
    ),
  )

  # Phase (3) initial two-sided mapping: #4001 and #5001 win initially by FHD +
  # EPG score
  iptv_dir = make_mini_iptv_org_dir(
    tmp_path / "iptv_org",
    extra_channels=[
      {"id": "CanalFamille.ca", "name": "Canal Famille", "country": "CA"},
      {"id": "Telemagino.ca", "name": "Telemagino", "country": "CA"},
      {"id": "Addik.ca", "name": "Addik", "country": "CA"},
      {"id": "TeleQuebec.ca", "name": "Télé-Québec", "country": "CA"},
    ],
    extra_feeds=[
      {
        "channel": "CanalFamille.ca",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "languages": ["fra"],
      },
      {
        "channel": "Telemagino.ca",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "languages": ["fra"],
      },
      {
        "channel": "Addik.ca",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "languages": ["fra"],
      },
      {
        "channel": "TeleQuebec.ca",
        "id": "Main",
        "name": "Main",
        "is_main": True,
        "languages": ["fra"],
      },
    ],
  )
  matcher = ThreeBandMatcher.from_store(IptvOrgStore(iptv_dir))
  side_a = SideACacheDocument(
    fingerprint="sa1",
    iptv_org_revision="mini-test-rev",
    languages_digest="l1",
    overrides_digest="none",
    entries={
      ch.channel_id: SideACacheEntry(
        station_id=ch.channel_id,
        status="matched",
        channel_id={
          1143: "CanalFamille.ca",
          1140: "Telemagino.ca",
          1651: "Telemagino.ca",
          1120: "Addik.ca",
          146: "TeleQuebec.ca",
        }[ch.chno],
        feed_id="Main",
      )
      for ch in lineup.channels
    },
  )
  side_b_entries = {
    ("", "CA FR: CANAL FAMILLE FHD"): SideBCacheEntry(
      category_name="",
      stream_name="CA FR: CANAL FAMILLE FHD",
      status="matched",
      channel_id="CanalFamille.ca",
      feed_id="Main",
      tech_tags=("FHD",),
    ),
    ("", "CA FR: CANAL FAMILLE HD"): SideBCacheEntry(
      category_name="",
      stream_name="CA FR: CANAL FAMILLE HD",
      status="matched",
      channel_id="CanalFamille.ca",
      feed_id="Main",
      tech_tags=("HD",),
    ),
    ("", "CA FR: TELEMAGINO FHD"): SideBCacheEntry(
      category_name="",
      stream_name="CA FR: TELEMAGINO FHD",
      status="matched",
      channel_id="Telemagino.ca",
      feed_id="Main",
      tech_tags=("FHD",),
    ),
    ("", "CA FR: TELETOON HD"): SideBCacheEntry(
      category_name="",
      stream_name="CA FR: TELETOON HD",
      status="matched",
      channel_id="Telemagino.ca",
      feed_id="Main",
      tech_tags=("HD",),
    ),
    ("", "CA FR: ADDIK FHD"): SideBCacheEntry(
      category_name="",
      stream_name="CA FR: ADDIK FHD",
      status="matched",
      channel_id="Addik.ca",
      feed_id="Main",
      tech_tags=("FHD",),
    ),
    ("", "CA FR: TELE QUEBEC FHD"): SideBCacheEntry(
      category_name="",
      stream_name="CA FR: TELE QUEBEC FHD",
      status="matched",
      channel_id="TeleQuebec.ca",
      feed_id="Main",
      tech_tags=("FHD",),
    ),
    ("", "CA FR: TELE QUEBEC HD"): SideBCacheEntry(
      category_name="",
      stream_name="CA FR: TELE QUEBEC HD",
      status="matched",
      channel_id="TeleQuebec.ca",
      feed_id="Main",
      tech_tags=("HD",),
    ),
    ("", "CA FR: TELE QUEBEC RAW"): SideBCacheEntry(
      category_name="",
      stream_name="CA FR: TELE QUEBEC RAW",
      status="matched",
      channel_id="TeleQuebec.ca",
      feed_id="Main",
      tech_tags=("RAW",),
    ),
  }
  side_b1 = SideBCacheDocument(
    fingerprint="sb1",
    iptv_org_revision="mini-test-rev",
    languages_digest="l1",
    preprocess_digest="none",
    overrides_digest="none",
    entries={
      k: v
      for k, v in side_b_entries.items()
      if k[1] != "CA FR: TELE QUEBEC RAW"
    },
  )
  doc1 = reconcile_two_sided_mapping(
    None,
    lineup,
    catalog,
    cfg,
    side_a=side_a,
    side_b=side_b1,
    matcher=matcher,
  )
  assert _slot_by_chno(doc1, 1143).preferred_stream_id == 4001
  assert _slot_by_chno(doc1, 1140).preferred_stream_id == 5001
  assert _slot_by_chno(doc1, 1651).preferred_stream_id == 5001

  mapping_path = tmp_path / "state" / "channel_mapping.json"

  async with MockHttpServer(stream_handler) as mock:
    validator = StreamValidator(
      cfg, catalog.account, session_factory=mock.session_factory
    )
    validator.ffprobe_path = ffprobe_bin
    validator.ffmpeg_path = ffmpeg_bin

    await validate_mapping_candidates(
      doc1,
      lineup,
      cfg,
      catalog.account,
      validator=validator,
      checkpoint_path=mapping_path,
    )

  # 1. Slot 1143 rejected pure-black #4001 and promoted #4002!
  ffmpeg_calls = (
    (tmp_path / "bin" / "ffmpeg_args.log")
    .read_text(encoding="utf-8")
    .splitlines()
  )
  assert ffmpeg_calls
  assert all("pix_th=0.05:pic_th=0.98" in line for line in ffmpeg_calls)
  slot_1143 = _slot_by_chno(doc1, 1143)
  assert slot_1143.preferred_stream_id == 4002
  cand_4001 = next(c for c in slot_1143.candidates if c.stream_id == 4001)
  assert cand_4001.validation_status == "invalid"
  assert cand_4001.probe is not None
  assert cand_4001.probe.black_screen is True
  assert cand_4001.probe.ok is False
  assert "Black screen" in (cand_4001.probe.error or "")

  # 2. French Slot 1140 demoted English-audio #5001 behind verified French
  #    #5002!
  slot_1140 = _slot_by_chno(doc1, 1140)
  assert slot_1140.preferred_stream_id == 5002
  assert slot_1140.candidates[0].stream_id == 5002
  cand_5001_fr = next(c for c in slot_1140.candidates if c.stream_id == 5001)
  assert cand_5001_fr.validation_status == "valid"
  assert cand_5001_fr.probe is not None
  assert cand_5001_fr.probe.ok is True
  assert cand_5001_fr.probe.audio_language_mismatch is True
  assert "Audio track language mismatch" in (cand_5001_fr.probe.error or "")

  # 3. English Slot 1651 ACCEPTED the exact same stream #5001 (en == en, no
  #    mismatch)!
  slot_1651 = _slot_by_chno(doc1, 1651)
  assert slot_1651.preferred_stream_id == 5001
  cand_5001_en = next(c for c in slot_1651.candidates if c.stream_id == 5001)
  assert cand_5001_en.validation_status == "valid"
  assert cand_5001_en.probe is not None
  assert cand_5001_en.probe.ok is True
  assert cand_5001_en.probe.audio_language_mismatch is False
  assert cand_5001_en.probe.audio_languages == ["en"]

  # 4. Slot 1120 accepted untagged ("und") #6001 as neutral
  slot_1120 = _slot_by_chno(doc1, 1120)
  assert slot_1120.preferred_stream_id == 6001
  assert slot_1120.candidates[0].probe is not None
  assert slot_1120.candidates[0].probe.audio_languages == []

  # 5. Slot 146 probed #7002 (HTTP 502) and fell back to working #7001 as last
  #    resort!
  slot_146 = _slot_by_chno(doc1, 146)
  assert slot_146.preferred_stream_id == 7001
  assert "audio language mismatch" in slot_146.change_detail
  cand_7002 = next(c for c in slot_146.candidates if c.stream_id == 7002)
  assert cand_7002.validation_status == "invalid"
  cand_7001 = next(c for c in slot_146.candidates if c.stream_id == 7001)
  assert cand_7001.validation_status == "valid"
  assert cand_7001.probe is not None
  assert cand_7001.probe.audio_language_mismatch is True

  # 6. Reload `channel_mapping.json` and run Phase (3) `reconcile_rough_mapping`
  #    again
  # (including a new unvalidated #7003 candidate for 146 to verify it queues
  # ahead of
  #    the demoted #7001 fallback without dropping #7001 until validated!):
  save_mapping_document(doc1, mapping_path)
  reloaded: MappingDocument = load_mapping_document(
    mapping_path, lineup_id=lineup.lineup_id
  )
  catalog_day2 = XtreamCatalog(
    account=catalog.account,
    categories=catalog.categories,
    streams=[
      *catalog.streams,
      XtreamStream(
        stream_id=7003,
        name="CA FR: TELE QUEBEC RAW",
        epg_channel_id="TeleQuebec.ca",
      ),
    ],
  )
  side_b2 = SideBCacheDocument(
    fingerprint="sb2",
    iptv_org_revision="mini-test-rev",
    languages_digest="l1",
    preprocess_digest="none",
    overrides_digest="none",
    entries=side_b_entries,
  )
  doc2 = reconcile_two_sided_mapping(
    reloaded,
    lineup,
    catalog_day2,
    cfg,
    side_a=side_a,
    side_b=side_b2,
    matcher=matcher,
  )

  doc2_1140 = _slot_by_chno(doc2, 1140)
  doc2_146 = _slot_by_chno(doc2, 146)
  assert _slot_by_chno(doc2, 1143).preferred_stream_id == 4002
  assert doc2_1140.preferred_stream_id == 5002
  assert _slot_by_chno(doc2, 1651).preferred_stream_id == 5001

  # Slot 146 keeps working #7001 active while queuing unvalidated #7003 at index
  # 0!
  assert doc2_146.preferred_stream_id == 7001
  assert doc2_146.change_status == "upgraded_pending_validation"
  assert doc2_146.candidates[0].stream_id == 7003

  c5002_day2 = next(c for c in doc2_1140.candidates if c.stream_id == 5002)
  assert "audio_lang_verified:fr" in c5002_day2.reasons

  c5001_en_day2 = next(
    c for c in _slot_by_chno(doc2, 1651).candidates if c.stream_id == 5001
  )
  assert c5001_en_day2.validation_status == "valid"
  assert c5001_en_day2.probe is not None
  assert c5001_en_day2.probe.audio_language_mismatch is False
  assert "audio_lang_verified:en" in c5001_en_day2.reasons

  c5001_fr_day2 = next(c for c in doc2_1140.candidates if c.stream_id == 5001)
  assert c5001_fr_day2.validation_status == "valid"
  assert c5001_fr_day2.probe is not None
  assert c5001_fr_day2.probe.audio_language_mismatch is True
  assert doc2_1140.candidates[0].stream_id == 5002
  assert any(
    r.startswith("audio_lang_mismatch:") for r in c5001_fr_day2.reasons
  )

  # Unclaimed #7001 on 146 also retains its demoted language-mismatch state
  # behind #7003
  c7001_fr_day2 = next(c for c in doc2_146.candidates if c.stream_id == 7001)
  assert c7001_fr_day2.validation_status == "valid"
  assert c7001_fr_day2.probe is not None
  assert c7001_fr_day2.probe.audio_language_mismatch is True
  assert doc2_146.candidates[0].stream_id == 7003
  assert any(
    r.startswith("audio_lang_mismatch:") for r in c7001_fr_day2.reasons
  )


@pytest.mark.asyncio
async def test_validation_prefers_hd_over_probed_sd_enforces_4k_and_selects_best_sd_fallback(
  tmp_path: Path,
) -> None:
  """Verify validator SD continuation, best-SD fallback, & strict 4K gate."""
  ts_bytes = _make_mpegts_payload()
  bin_dir = tmp_path / "bin_q"
  bin_dir.mkdir(parents=True, exist_ok=True)
  py = sys.executable

  ffprobe_script = bin_dir / "fake_ffprobe"
  ffprobe_script.write_text(
    f"""#!{py}
import json
import sys

url = sys.argv[-1]
if "/8001." in url:
  streams = [{{"codec_type": "video", "codec_name": "h264", "width": 720, "height": 576, "avg_frame_rate": "25/1"}}, {{"codec_type": "audio", "codec_name": "aac", "tags": {{"language": "eng"}}}}]
elif "/8002." in url:
  streams = [{{"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080, "avg_frame_rate": "60000/1001"}}, {{"codec_type": "audio", "codec_name": "aac", "tags": {{"language": "eng"}}}}]
elif "/8101." in url:
  streams = [{{"codec_type": "video", "codec_name": "h264", "width": 640, "height": 360, "avg_frame_rate": "30/1"}}, {{"codec_type": "audio", "codec_name": "aac", "tags": {{"language": "eng"}}}}]
elif "/8102." in url:
  streams = [{{"codec_type": "video", "codec_name": "h264", "width": 960, "height": 540, "avg_frame_rate": "30/1"}}, {{"codec_type": "audio", "codec_name": "aac", "tags": {{"language": "eng"}}}}]
else:
  streams = [{{"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080, "avg_frame_rate": "60000/1001"}}, {{"codec_type": "audio", "codec_name": "aac", "tags": {{"language": "eng"}}}}]
print(json.dumps({{"streams": streams}}))
""",
    encoding="utf-8",
  )
  ffprobe_script.chmod(0o755)

  ffmpeg_script = bin_dir / "fake_ffmpeg"
  ffmpeg_script.write_text(
    f"#!{py}\nimport sys\nsys.exit(0)\n", encoding="utf-8"
  )
  ffmpeg_script.chmod(0o755)

  def stream_handler(_request: web.Request) -> web.Response:
    return web.Response(
      status=200, headers={"Content-Type": "video/mp2t"}, body=ts_bytes
    )

  lineup = CableLineup(
    lineup_id="CAN-0000001-X",
    provider="Bell Fibe TV",
    market="Montréal, QC",
    postal_prefix="H3B",
    channels=[
      LineupChannel(
        chno=254,
        channel_id="slot_amc",
        gracenote_station_id="gn_amc",
        name="AMC HD",
        group="Movies",
        language="en",
        is_hd=True,
      ),
      LineupChannel(
        chno=500,
        channel_id="slot_sd",
        gracenote_station_id="gn_sd",
        name="SD Only Net",
        group="Entertainment",
        language="en",
        is_hd=False,
      ),
      LineupChannel(
        chno=1396,
        channel_id="slot_sn1_4k",
        gracenote_station_id="gn_sn1_4k",
        name="Sportsnet One 4K",
        group="Sports",
        language="en",
        is_hd=True,
        is_4k=True,
      ),
      LineupChannel(
        chno=1409,
        channel_id="slot_sn1_hd",
        gracenote_station_id="gn_sn1_hd",
        name="Sportsnet One HD",
        group="Sports",
        language="en",
        is_hd=True,
        is_4k=False,
      ),
    ],
  )
  catalog = XtreamCatalog(
    account=XtreamAccountInfo(username="u", status="Active", max_connections=1),
    categories={"1": "CA"},
    streams=[
      XtreamStream(stream_id=8001, name="CA EN: AMC 4K"),
      XtreamStream(stream_id=8002, name="US: AMC HD"),
      XtreamStream(stream_id=8101, name="US: SLOW SD HD"),
      XtreamStream(stream_id=8102, name="US: SLOW SD"),
      XtreamStream(stream_id=8201, name="CA EN: SPORTSNET ONE 4K"),
    ],
  )

  from tests.conftest import make_test_account

  cfg = AppConfig(
    project_root=tmp_path,
    accounts=(
      make_test_account(upstream_username="u", upstream_password="secret"),
    ),
    xtream=XtreamConfig(server_url="http://panel.example:8080"),
    lineup=LineupConfig(lineup_id="CAN-0000001-X"),
    state=StateConfig(
      state_dir=Path("state"), mapping_path=Path("state/channel_mapping.json")
    ),
    validation=ValidationConfig(
      concurrency=1,
      inter_probe_delay_sec=0.0,
      min_bytes_to_read=2048,
      use_ffprobe=True,
      detect_black_screen=False,
      check_audio_language=True,
    ),
  )

  iptv_dir = make_mini_iptv_org_dir(
    tmp_path / "iptv_val_q",
    extra_channels=[
      {"id": "AMC.us", "name": "AMC", "country": "US"},
      {"id": "SlowSD.us", "name": "Slow SD", "country": "US"},
      {"id": "SportsnetOne.ca", "name": "Sportsnet One", "country": "CA"},
    ],
    extra_feeds=[
      {"channel": "AMC.us", "id": "SD", "name": "SD", "is_main": True},
      {"channel": "SlowSD.us", "id": "SD", "name": "SD", "is_main": True},
      {
        "channel": "SportsnetOne.ca",
        "id": "SD",
        "name": "SD",
        "is_main": True,
      },
    ],
  )
  matcher = ThreeBandMatcher.from_store(IptvOrgStore(iptv_dir))
  side_a = SideACacheDocument(
    fingerprint="sa_vq",
    iptv_org_revision="mini-test-rev",
    languages_digest="l1",
    overrides_digest="none",
    entries={
      "gn_amc": SideACacheEntry(
        station_id="gn_amc", status="matched", channel_id="AMC.us", feed_id="SD"
      ),
      "gn_sd": SideACacheEntry(
        station_id="gn_sd",
        status="matched",
        channel_id="SlowSD.us",
        feed_id="SD",
      ),
      "gn_sn1_4k": SideACacheEntry(
        station_id="gn_sn1_4k",
        status="matched",
        channel_id="SportsnetOne.ca",
        feed_id="SD",
      ),
      "gn_sn1_hd": SideACacheEntry(
        station_id="gn_sn1_hd",
        status="matched",
        channel_id="SportsnetOne.ca",
        feed_id="SD",
      ),
    },
  )
  side_b = SideBCacheDocument(
    fingerprint="sb_vq",
    iptv_org_revision="mini-test-rev",
    languages_digest="l1",
    preprocess_digest="none",
    overrides_digest="none",
    entries={
      ("", "CA EN: AMC 4K"): SideBCacheEntry(
        category_name="",
        stream_name="CA EN: AMC 4K",
        status="matched",
        channel_id="AMC.us",
        feed_id="SD",
        tech_tags=("4K",),
      ),
      ("", "US: AMC HD"): SideBCacheEntry(
        category_name="",
        stream_name="US: AMC HD",
        status="matched",
        channel_id="AMC.us",
        feed_id="SD",
        tech_tags=("HD",),
      ),
      ("", "US: SLOW SD HD"): SideBCacheEntry(
        category_name="",
        stream_name="US: SLOW SD HD",
        status="matched",
        channel_id="SlowSD.us",
        feed_id="SD",
        tech_tags=("HD",),
      ),
      ("", "US: SLOW SD"): SideBCacheEntry(
        category_name="",
        stream_name="US: SLOW SD",
        status="matched",
        channel_id="SlowSD.us",
        feed_id="SD",
        tech_tags=(),
      ),
      ("", "CA EN: SPORTSNET ONE 4K"): SideBCacheEntry(
        category_name="",
        stream_name="CA EN: SPORTSNET ONE 4K",
        status="matched",
        channel_id="SportsnetOne.ca",
        feed_id="SD",
        tech_tags=("4K",),
      ),
    },
  )

  doc = reconcile_two_sided_mapping(
    None, lineup, catalog, cfg, side_a=side_a, side_b=side_b, matcher=matcher
  )
  # Initially, AMC picks unprobed fake-4K #8001 and Sn1-4K picks #8201.
  assert _slot_by_chno(doc, 254).preferred_stream_id == 8001
  assert _slot_by_chno(doc, 1396).preferred_stream_id == 8201

  mapping_path = tmp_path / "state" / "channel_mapping.json"
  async with MockHttpServer(stream_handler) as mock:
    validator = StreamValidator(
      cfg, catalog.account, session_factory=mock.session_factory
    )
    validator.ffprobe_path = str(ffprobe_script)
    validator.ffmpeg_path = str(ffmpeg_script)

    await validate_mapping_candidates(
      doc,
      lineup,
      cfg,
      catalog.account,
      validator=validator,
      checkpoint_path=mapping_path,
    )

  # 1. AMC: #8001 probed 576p -> demoted to SD, continued to #8002 (1080p60)!
  amc_slot = _slot_by_chno(doc, 254)
  assert amc_slot.preferred_stream_id == 8002
  assert [c.stream_id for c in amc_slot.candidates] == [8002, 8001]
  assert amc_slot.candidates[0].quality_tier == "fhd"
  assert amc_slot.candidates[1].quality_tier == "sd"
  assert amc_slot.candidates[0].score > amc_slot.candidates[1].score
  # Re-running _sync_slot_validation stays completely idempotent on scores!
  score_before = amc_slot.candidates[0].score
  await validate_mapping_candidates(
    doc,
    lineup,
    cfg,
    catalog.account,
    only_changed=False,
    validator=validator,
  )
  assert amc_slot.candidates[0].score == score_before

  # 2. Slow SD: #8101 (360p) kept searching and picked #8102 (540p) fallback.
  sd_slot = _slot_by_chno(doc, 500)
  assert sd_slot.preferred_stream_id == 8102
  assert [c.stream_id for c in sd_slot.candidates] == [8102, 8101]

  # 3. Sportsnet One 4K (1396) rejected 1080p #8201 without tainting 1409 HD!
  sn4k_slot = _slot_by_chno(doc, 1396)
  assert sn4k_slot.preferred_stream_id is None
  assert sn4k_slot.change_status == "unmatched"
  assert sn4k_slot.selected_candidate() is None
  assert sn4k_slot.change_detail == "No 4K stream matched live validation"

  snhd_slot = _slot_by_chno(doc, 1409)
  assert snhd_slot.preferred_stream_id == 8201
  assert snhd_slot.candidates[0].quality_tier == "fhd"

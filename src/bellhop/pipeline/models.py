"""Core typed domain models for streams, lineups, matching, and probes.

Serialized JSON Layouts
-----------------------
1. `LineupChannelDict` (entries inside `state/lineups/<lineup_id>.json` ->
   `lineup.channels[]`):
   ```json
   {
     "channel_id": "14873",
     "chno": 1108,
     "channel_number": "1108",
     "sd_chno": 108,
     "name": "RDS",
     "group": "Sports",
     "language": "fr",
     "callsign": "RDS",
     "tvg_id": "RDS.ca",
     "gracenote_station_id": "14873",
     "logo": "https://.../rds-ca.png"
   }
   ```
2. `ProbeResultDict` (stored under `probe` on `CandidateRecord` in
   `state/channel_mapping.json`):
   ```json
   {
     "stream_id": 410108,
     "url": "http://provider/live/user/pass/410108.ts",
     "ok": true,
     "http_status": 200,
     "content_type": "video/mp2t",
     "bytes_read": 8192,
     "latency_ms": 385.2,
     "is_hls": false,
     "ts_sync_verified": true,
     "ffprobe_checked": true,
     "video_codec": "h264",
     "audio_codec": "aac",
     "audio_languages": ["fr"],
     "audio_language_mismatch": false,
     "black_screen": false,
     "width": 1920,
     "height": 1080,
     "fps": 59.94,
     "error": null,
     "checked_at": "2026-11-18T04:12:00+00:00"
   }
   ```
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, TypedDict

from bellhop.common.dial import default_channel_number, resolve_channel_id
from bellhop.common.http_utils import redact_url_secrets
from bellhop.common.text_utils import opt_float, opt_int
from bellhop.xtream.client import (
  XtreamAccountInfo as XtreamAccountInfo,
)
from bellhop.xtream.client import (
  XtreamStream as XtreamStream,
)


class LineupChannelDict(TypedDict):
  """Serialized dictionary representation of a `LineupChannel`."""

  channel_id: str
  chno: int
  channel_number: str
  sd_chno: int | None
  name: str
  group: str
  language: str
  callsign: str | None
  tvg_id: str | None
  gracenote_station_id: str | None
  logo: str | None
  logo_light: str | None
  iptv_feed_id: str | None
  lang_iso3: str
  macro_genre: str
  is_hd: bool
  is_4k: bool


class ProbeResultDict(TypedDict):
  """Serialized dictionary representation of a `ProbeResult`."""

  stream_id: int
  url: str
  ok: bool
  http_status: int | None
  content_type: str | None
  bytes_read: int
  latency_ms: float
  is_hls: bool
  ts_sync_verified: bool
  ffprobe_checked: bool
  video_codec: str | None
  audio_codec: str | None
  audio_languages: list[str]
  audio_language_mismatch: bool
  black_screen: bool
  width: int | None
  height: int | None
  fps: float | None
  error: str | None
  checked_at: str
  stream_fingerprint: str


@dataclass(slots=True)
class LineupChannel:
  """Target slot in the emulated TV lineup."""

  chno: int
  name: str
  group: str
  language: str = "en"
  sd_chno: int | None = None
  channel_number: str = ""
  channel_id: str = ""
  callsign: str | None = None
  tvg_id: str | None = None
  gracenote_station_id: str | None = None
  logo: str | None = None
  logo_light: str | None = None
  iptv_feed_id: str | None = None
  lang_iso3: str = ""
  macro_genre: str = ""
  is_hd: bool = False
  is_4k: bool = False

  def __post_init__(self) -> None:
    self.channel_number = default_channel_number(self.chno, self.channel_number)
    self.channel_id = resolve_channel_id(
      channel_id=self.channel_id,
      gracenote_station_id=self.gracenote_station_id,
      tvg_id=self.tvg_id,
      chno=self.chno,
    )

  def to_dict(self) -> LineupChannelDict:
    return {
      "channel_id": self.channel_id,
      "chno": self.chno,
      "channel_number": self.channel_number,
      "sd_chno": self.sd_chno,
      "name": self.name,
      "group": self.group,
      "language": self.language,
      "callsign": self.callsign,
      "tvg_id": self.tvg_id,
      "gracenote_station_id": self.gracenote_station_id,
      "logo": self.logo,
      "logo_light": self.logo_light,
      "iptv_feed_id": self.iptv_feed_id,
      "lang_iso3": self.lang_iso3,
      "macro_genre": self.macro_genre,
      "is_hd": self.is_hd,
      "is_4k": self.is_4k,
    }

  @classmethod
  def from_dict(cls, entry: Mapping[str, Any]) -> LineupChannel:
    chno = int(entry["chno"])
    raw_label = entry.get("channel_number")
    return cls(
      chno=chno,
      channel_number=default_channel_number(
        chno, str(raw_label) if raw_label is not None else None
      ),
      channel_id=str(entry.get("channel_id") or ""),
      sd_chno=int(entry["sd_chno"])
      if entry.get("sd_chno") is not None
      else None,
      name=str(entry["name"]),
      group=str(entry.get("group", "General")),
      language=str(entry.get("language", "en")).lower(),
      callsign=str(entry["callsign"]).upper()
      if entry.get("callsign")
      else None,
      tvg_id=str(entry["tvg_id"]) if entry.get("tvg_id") else None,
      gracenote_station_id=(
        str(entry["gracenote_station_id"])
        if entry.get("gracenote_station_id")
        else None
      ),
      logo=str(entry["logo"]).strip() if entry.get("logo") else None,
      logo_light=(
        str(entry["logo_light"]).strip() if entry.get("logo_light") else None
      ),
      iptv_feed_id=(
        str(entry["iptv_feed_id"]).strip()
        if entry.get("iptv_feed_id")
        else None
      ),
      lang_iso3=str(entry.get("lang_iso3") or "").strip().lower(),
      macro_genre=str(entry.get("macro_genre") or "").strip(),
      is_hd=bool(entry.get("is_hd", False)),
      is_4k=bool(entry.get("is_4k", False)),
    )


@dataclass(slots=True)
class MatchCandidate:
  """A scored candidate Xtream stream for a target `LineupChannel`."""

  stream: XtreamStream
  score: float
  reasons: list[str] = field(default_factory=list)
  quality_tier: str = "unknown"
  is_fallback: bool = False


@dataclass(slots=True)
class ProbeResult:
  """Validation telemetry for a single Xtream stream."""

  stream_id: int
  url: str
  ok: bool
  http_status: int | None = None
  content_type: str | None = None
  bytes_read: int = 0
  latency_ms: float = 0.0
  is_hls: bool = False
  ts_sync_verified: bool = False
  ffprobe_checked: bool = False
  video_codec: str | None = None
  audio_codec: str | None = None
  audio_languages: list[str] = field(default_factory=list)
  audio_language_mismatch: bool = False
  black_screen: bool = False
  width: int | None = None
  height: int | None = None
  fps: float | None = None
  error: str | None = None
  checked_at: str = ""
  stream_fingerprint: str = ""

  @property
  def probed_quality_tier(self) -> str | None:
    """Return measured quality tier (`4k`, `fhd`, `hd`, `sd`) when probed OK."""
    if not self.ok:
      return None
    w = self.width or 0
    h = self.height or 0
    if w <= 0 and h <= 0:
      return None
    if h >= 2100 or w >= 3800:
      return "4k"
    if h >= 1000 or w >= 1900:
      return "fhd"
    if h >= 700 or w >= 1200:
      return "hd"
    return "sd"

  def to_dict(self, *, redact_secret: str = "") -> ProbeResultDict:
    safe_url = (
      redact_url_secrets(self.url, secret=redact_secret)
      if (redact_secret and self.url)
      else self.url
    )
    safe_error = (
      redact_url_secrets(self.error, secret=redact_secret)
      if self.error is not None
      else None
    )
    return {
      "stream_id": self.stream_id,
      "url": safe_url,
      "ok": self.ok,
      "http_status": self.http_status,
      "content_type": self.content_type,
      "bytes_read": self.bytes_read,
      "latency_ms": round(self.latency_ms, 1),
      "is_hls": self.is_hls,
      "ts_sync_verified": self.ts_sync_verified,
      "ffprobe_checked": self.ffprobe_checked,
      "video_codec": self.video_codec,
      "audio_codec": self.audio_codec,
      "audio_languages": list(self.audio_languages),
      "audio_language_mismatch": self.audio_language_mismatch,
      "black_screen": self.black_screen,
      "width": self.width,
      "height": self.height,
      "fps": self.fps,
      "error": safe_error,
      "checked_at": self.checked_at,
      "stream_fingerprint": self.stream_fingerprint,
    }

  @classmethod
  def from_dict(cls, data: Mapping[str, Any]) -> ProbeResult:
    return cls(
      stream_id=int(data["stream_id"]),
      url=str(data.get("url", "")),
      ok=bool(data.get("ok", False)),
      http_status=opt_int(data.get("http_status")),
      content_type=str(data["content_type"])
      if data.get("content_type") is not None
      else None,
      bytes_read=int(data.get("bytes_read", 0)),
      latency_ms=float(data.get("latency_ms", 0.0)),
      is_hls=bool(data.get("is_hls", False)),
      ts_sync_verified=bool(data.get("ts_sync_verified", False)),
      ffprobe_checked=bool(data.get("ffprobe_checked", False)),
      video_codec=str(data["video_codec"])
      if data.get("video_codec") is not None
      else None,
      audio_codec=str(data["audio_codec"])
      if data.get("audio_codec") is not None
      else None,
      audio_languages=[
        str(lg).lower()
        for lg in (data.get("audio_languages") or [])
        if str(lg).strip()
      ],
      audio_language_mismatch=bool(data.get("audio_language_mismatch", False)),
      black_screen=bool(data.get("black_screen", False)),
      width=opt_int(data.get("width")),
      height=opt_int(data.get("height")),
      fps=opt_float(data.get("fps")),
      error=str(data["error"]) if data.get("error") is not None else None,
      checked_at=str(data.get("checked_at", "")),
      stream_fingerprint=str(data.get("stream_fingerprint", "")),
    )


def is_audio_group(group: str) -> bool:
  """Return True if a channel group represents audio-only/music channels."""
  low = group.lower()
  return "audio" in low or "music" in low


@dataclass(slots=True)
class MappedChannel:
  """Final mapping decision for a target lineup slot."""

  channel: LineupChannel
  selected: MatchCandidate | None = None
  probe: ProbeResult | None = None
  candidates: list[MatchCandidate] = field(default_factory=list)
  probes_attempted: int = 0


@dataclass(frozen=True, slots=True)
class PipelineProgressEvent:
  """Structured progress update emitted across pipeline stages."""

  stage: str
  message: str
  completed: int | None = None
  total: int | None = None
  detail: str = ""
  finished: bool = False


PipelineProgressCallback = Callable[[PipelineProgressEvent], None]

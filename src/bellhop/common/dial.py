"""Canonical sub-channel numbering and dial-order encoding helpers."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

SUBCHANNEL_CHNO_BASE = 1_000_000
SUBCHANNEL_MINOR_STRIDE = 100

_DIAL_SPEC_RE = re.compile(r"^0*(\d+)(?:([.-])0*(\d+))?$")
_CHANNEL_ID_SLUG_RE = re.compile(r"[^a-z0-9._-]+")
_SYNTHETIC_CH_EID_RE = re.compile(r"^ch[.:-]\d+$", re.IGNORECASE)


def _strip_station_prefix(raw: str) -> str:
  cleaned = raw.strip()
  low = cleaned.lower()
  for prefix in ("sd:", "sd.", "gn:"):
    if low.startswith(prefix):
      rest = cleaned[len(prefix) :].strip()
      if prefix == "sd.":
        rest = rest.split(".", 1)[0].strip()
      return rest
  return cleaned


def resolve_channel_id(
  *,
  channel_id: str | None = None,
  gracenote_station_id: str | None = None,
  tvg_id: str | None = None,
  epg_channel_id: str | None = None,
  chno: int = 0,
) -> str:
  """Return canonical lineup-independent channel ID (`stationID` preferred)."""
  explicit = (channel_id or "").strip()
  if explicit:
    low_exp = explicit.lower()
    if low_exp.startswith(("sd:", "sd.", "gn:")):
      stripped = _strip_station_prefix(explicit)
      if stripped:
        return stripped
    if low_exp.startswith("id-"):
      slug = _CHANNEL_ID_SLUG_RE.sub("-", low_exp[3:].strip()).strip("-")
      if slug:
        return f"id-{slug}"
    if low_exp.startswith("ch-"):
      tail = explicit[3:].strip()
      if tail:
        return f"ch-{tail}"
    return explicit
  sid = _strip_station_prefix(gracenote_station_id or "")
  if sid:
    return sid
  for raw_eid in (tvg_id, epg_channel_id):
    eid = (raw_eid or "").strip()
    if not eid or _SYNTHETIC_CH_EID_RE.match(eid):
      continue
    low = eid.lower()
    if low.startswith(("sd.", "sd:")):
      rest = eid[3:].strip()
      base = rest.split(".", 1)[0].strip()
      if base:
        return base
    if low.startswith("gn:"):
      rest = eid[3:].strip()
      if rest:
        return rest
    slug = _CHANNEL_ID_SLUG_RE.sub("-", low).strip("-")
    if slug:
      return f"id-{slug}"
  return f"ch-{chno}"


@dataclass(frozen=True, slots=True)
class DialNumber:
  """Parsed channel number pairing a collision-free int ID & display label."""

  chno: int
  major: int
  minor: int
  display: str


def encode_subchannel_chno(major: int, minor: int) -> int:
  """Encode `(major, minor)` into a deterministic positive integer ID."""
  if major <= 0:
    raise ValueError(f"Channel major number must be positive: {major!r}")
  if minor < 0 or minor >= SUBCHANNEL_MINOR_STRIDE:
    raise ValueError(
      f"Channel minor number must be in 0..{SUBCHANNEL_MINOR_STRIDE - 1}: "
      f"{minor!r}"
    )
  if minor == 0:
    return major
  return SUBCHANNEL_CHNO_BASE + (major * SUBCHANNEL_MINOR_STRIDE) + minor


def decode_subchannel_chno(chno: int) -> tuple[int, int]:
  """Decode an internal channel integer back into `(major, minor)`."""
  if chno >= SUBCHANNEL_CHNO_BASE:
    major, minor = divmod(chno - SUBCHANNEL_CHNO_BASE, SUBCHANNEL_MINOR_STRIDE)
    return major, minor
  return chno, 0


def default_channel_number(chno: int, explicit: str | None = None) -> str:
  """Return `explicit` label or derive `major`/`major.minor` from `chno`."""
  cleaned = explicit.strip() if isinstance(explicit, str) else ""
  if cleaned:
    return cleaned
  major, minor = decode_subchannel_chno(chno)
  if minor > 0:
    return f"{major}.{minor}"
  return str(chno)


def dial_sort_key(chno: int, channel_number: str = "") -> tuple[int, int, int]:
  """Return `(major, minor, chno)` sort key honoring fractional dial order."""
  cleaned = channel_number.strip() if channel_number else ""
  if cleaned:
    m = _DIAL_SPEC_RE.match(cleaned)
    if m:
      major = int(m.group(1))
      minor = int(m.group(3)) if m.group(3) is not None else 0
      if major > 0:
        return (major, minor, chno)
  major, minor = decode_subchannel_chno(chno)
  return (major, minor, chno)


def dial_major(chno: int, channel_number: str = "") -> int:
  """Return the primary integer dial major for `chno` / `channel_number`."""
  return dial_sort_key(chno, channel_number)[0]


def m3u_tvg_chno(chno: int, channel_number: str = "") -> str:
  """Format channel number for M3U `tvg-chno` (normalizing `-` to `.`)."""
  return default_channel_number(chno, channel_number).replace("-", ".")


def parse_dial_spec(raw: int | str) -> DialNumber:
  """Parse a YAML or query dial number (`1108`, `'5.2'`, `'206-1'`) safely."""
  if isinstance(raw, bool):
    raise ValueError(f"Invalid channel number: {raw!r}")
  if isinstance(raw, int):
    if raw <= 0:
      raise ValueError(f"Channel number must be positive: {raw!r}")
    major, minor = decode_subchannel_chno(raw)
    return DialNumber(
      chno=raw,
      major=major,
      minor=minor,
      display=f"{major}.{minor}" if minor > 0 else str(major),
    )

  cleaned = str(raw).strip()
  if not cleaned:
    raise ValueError(f"Empty channel number: {raw!r}")
  m = _DIAL_SPEC_RE.match(cleaned)
  if m:
    major = int(m.group(1))
    sep = m.group(2)
    minor_raw = m.group(3)
    if sep is None and major >= SUBCHANNEL_CHNO_BASE:
      dec_maj, dec_min = decode_subchannel_chno(major)
      if dec_maj > 0 and dec_min > 0:
        return DialNumber(
          chno=major,
          major=dec_maj,
          minor=dec_min,
          display=f"{dec_maj}.{dec_min}",
        )
    minor = int(minor_raw) if minor_raw is not None else 0
    if major <= 0:
      raise ValueError(f"Channel number must be positive: {raw!r}")
    if minor == 0:
      return DialNumber(chno=major, major=major, minor=0, display=str(major))
    chno = encode_subchannel_chno(major, minor)
    used_sep = sep if sep in {".", "-"} else "."
    return DialNumber(
      chno=chno,
      major=major,
      minor=minor,
      display=f"{major}{used_sep}{minor}",
    )

  digits = re.findall(r"\d+", cleaned)
  if not digits:
    raise ValueError(f"Invalid channel number: {raw!r}")
  major = int(digits[0])
  if major <= 0:
    raise ValueError(f"Channel number must be positive: {raw!r}")
  if len(digits) >= 2 and ("." in cleaned or "-" in cleaned):
    minor = int(digits[1])
    if 0 < minor < SUBCHANNEL_MINOR_STRIDE:
      sep = "-" if "-" in cleaned else "."
      return DialNumber(
        chno=encode_subchannel_chno(major, minor),
        major=major,
        minor=minor,
        display=f"{major}{sep}{minor}",
      )
  return DialNumber(chno=major, major=major, minor=0, display=str(major))


def _opt_int_val(raw: object) -> int | None:
  if raw is None or isinstance(raw, bool):
    return None
  try:
    return int(str(raw).strip())
  except ValueError:
    return None


def parse_sd_map_channel(
  entry: Mapping[str, Any], *, fallback_seq: int
) -> DialNumber:
  """Parse a Schedules Direct `map[]` item preserving `(major, minor)` info."""
  raw_ch = entry.get("channel")
  ch_str = str(raw_ch).strip() if raw_ch is not None else ""
  atsc_maj = _opt_int_val(entry.get("atscMajor"))
  atsc_min = _opt_int_val(entry.get("atscMinor"))

  if ch_str:
    m = _DIAL_SPEC_RE.match(ch_str)
    if m:
      major = int(m.group(1))
      sep = m.group(2)
      minor_raw = m.group(3)
      if major > 0:
        if minor_raw is not None:
          minor = int(minor_raw)
          if 0 < minor < SUBCHANNEL_MINOR_STRIDE:
            used_sep = sep if sep in {".", "-"} else "-"
            return DialNumber(
              chno=encode_subchannel_chno(major, minor),
              major=major,
              minor=minor,
              display=f"{major}{used_sep}{minor}",
            )
          if minor == 0:
            return DialNumber(
              chno=major, major=major, minor=0, display=str(major)
            )
        else:
          if (
            atsc_min is not None
            and 0 < atsc_min < SUBCHANNEL_MINOR_STRIDE
            and (atsc_maj is None or atsc_maj <= 0 or atsc_maj == major)
          ):
            return DialNumber(
              chno=encode_subchannel_chno(major, atsc_min),
              major=major,
              minor=atsc_min,
              display=f"{major}.{atsc_min}",
            )
          return DialNumber(
            chno=major, major=major, minor=0, display=str(major)
          )
    try:
      return parse_dial_spec(ch_str)
    except ValueError:
      pass

  if atsc_maj is not None and atsc_maj > 0:
    minor = (
      atsc_min
      if (atsc_min is not None and 0 < atsc_min < SUBCHANNEL_MINOR_STRIDE)
      else 0
    )
    if minor > 0:
      return DialNumber(
        chno=encode_subchannel_chno(atsc_maj, minor),
        major=atsc_maj,
        minor=minor,
        display=f"{atsc_maj}.{minor}",
      )
    return DialNumber(
      chno=atsc_maj, major=atsc_maj, minor=0, display=str(atsc_maj)
    )

  uhf = _opt_int_val(entry.get("uhfVhf"))
  if uhf is not None and uhf > 0:
    return DialNumber(chno=uhf, major=uhf, minor=0, display=str(uhf))

  return DialNumber(
    chno=fallback_seq, major=fallback_seq, minor=0, display=str(fallback_seq)
  )

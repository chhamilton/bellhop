"""Shared text normalization, callsign stemming, XML & M3U safety helpers."""

from __future__ import annotations

import math
import re
import unicodedata

# Canonical ISO-639-1 / ISO-639-3 / bibliographic aliases: (iso1, iso3, aliases)
_ISO639_ROWS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
  ("ar", "ara", ()),
  ("bn", "ben", ()),
  ("de", "deu", ("ger",)),
  ("el", "ell", ("gre",)),
  ("en", "eng", ()),
  ("es", "spa", ()),
  ("fa", "fas", ("per",)),
  ("fr", "fra", ("fre",)),
  ("he", "heb", ()),
  ("hi", "hin", ()),
  ("hr", "hrv", ()),
  ("it", "ita", ()),
  ("iu", "iku", ()),
  ("ja", "jpn", ()),
  ("ko", "kor", ()),
  ("ml", "mal", ()),
  ("mr", "mar", ()),
  ("nl", "nld", ("dut",)),
  ("pa", "pan", ()),
  ("pl", "pol", ()),
  ("pt", "por", ()),
  ("ro", "ron", ("rum",)),
  ("ru", "rus", ()),
  ("sr", "srp", ()),
  ("ta", "tam", ()),
  ("te", "tel", ()),
  ("tl", "tgl", ("fil",)),
  ("tr", "tur", ()),
  ("uk", "ukr", ()),
  ("ur", "urd", ()),
  ("vi", "vie", ()),
  ("zh", "zho", ("chi", "cmn", "yue")),
)
ISO1_TO_ISO3: dict[str, str] = {i1: i3 for i1, i3, _ in _ISO639_ROWS}
ISO3_TO_ISO1: dict[str, str] = {
  code: i1 for i1, i3, aliases in _ISO639_ROWS for code in (i3, *aliases)
}
ISO_LANG_TO_ISO1: dict[str, str] = {
  **{i1: i1 for i1, _, _ in _ISO639_ROWS},
  **ISO3_TO_ISO1,
}


def opt_int(value: object) -> int | None:
  """Coerce an int, finite float, or integer string to `int`, else `None`."""
  if value is None or isinstance(value, bool):
    return None
  if isinstance(value, int):
    return value
  if isinstance(value, float):
    return int(value) if math.isfinite(value) else None
  if isinstance(value, str):
    stripped = value.strip()
    if not stripped:
      return None
    try:
      return int(stripped)
    except ValueError:
      return None
  return None


def opt_float(value: object) -> float | None:
  """Coerce an int, finite float, or numeric string to `float`, else `None`."""
  if value is None or isinstance(value, bool):
    return None
  if isinstance(value, (int, float)):
    fval = float(value)
    return fval if math.isfinite(fval) else None
  if isinstance(value, str):
    stripped = value.strip()
    if not stripped:
      return None
    try:
      fval = float(stripped)
    except ValueError:
      return None
    return fval if math.isfinite(fval) else None
  return None


def safe_int(value: object, default: int = 0) -> int:
  """Coerce `value` to `int` (including float strings), else `default`."""
  parsed = opt_int(value)
  if parsed is not None:
    return parsed
  if isinstance(value, str):
    fval = opt_float(value)
    if fval is not None:
      return int(fval)
  return default


def safe_float(value: object, default: float = 0.0) -> float:
  """Coerce `value` to finite `float`, else `default`."""
  parsed = opt_float(value)
  return default if parsed is None else parsed


LATIN_LIGATURE_TABLE = str.maketrans(
  {
    "œ": "oe",
    "Œ": "Oe",
    "æ": "ae",
    "Æ": "Ae",
    "ß": "ss",
    "ẞ": "SS",
    "ø": "o",
    "Ø": "O",
    "ł": "l",
    "Ł": "L",
    "đ": "d",
    "Đ": "D",
    "ð": "d",
    "Ð": "D",
    "þ": "th",
    "Þ": "Th",
    "’": "'",
    "‘": "'",
    # Small-capital Latin letters used in Xtream badges without NFKD folding.
    "ɪ": "i",
    "ꜰ": "f",
    "ꜱ": "s",
    "ʏ": "y",
  }
)

_NON_ALNUM_COMPACT_RE = re.compile(r"[^a-z0-9]+")
_CALLSIGN_EPG_SUFFIX_RE = re.compile(
  r"(?:[-_ ]?(?:DT|HD|TV|FM|CD|LP|CA|CAN|\d+))+$", re.IGNORECASE
)
_CONTROL_WS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_MULTI_SPACE_RE = re.compile(r"\s+")
# XML 1.0 forbids C0 controls other than TAB (0x09), LF (0x0A), and CR (0x0D).
_XML_ILLEGAL_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

CHANNEL_OFFLINE_STREAM_MARKERS: tuple[str, ...] = (
  "/black.ts",
  "/offline.ts",
  "/dummy.ts",
  "/unavailable.ts",
)
ACCOUNT_ERROR_STREAM_MARKERS: tuple[str, ...] = (
  "/expired.ts",
  "/banned.ts",
  "/limit.ts",
)


def strip_accents(value: str) -> str:
  """Fold Latin ligatures and diacritics into plain ASCII characters."""
  if not value:
    return ""
  translated = value.translate(LATIN_LIGATURE_TABLE)
  nfkd = unicodedata.normalize("NFKD", translated)
  return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def compact_alnum(value: str) -> str:
  """Return lowercase accent-folded ASCII alphanumeric lookup key."""
  return _NON_ALNUM_COMPACT_RE.sub("", strip_accents(value).lower())


def callsign_stem(callsign: str | None) -> str:
  """Strip broadcast HD/DT/TV/country/digit suffixes from a station callsign."""
  up = (callsign or "").strip().upper()
  if not up:
    return ""
  stemmed = _CALLSIGN_EPG_SUFFIX_RE.sub("", up).strip("-_ ")
  return stemmed if len(stemmed) >= 3 else up


def is_channel_offline_placeholder_url(url: str) -> bool:
  """Return `True` if `url` path indicates a channel-level offline loop TS."""
  path_lower = (url or "").split("?", 1)[0].lower()
  return any(marker in path_lower for marker in CHANNEL_OFFLINE_STREAM_MARKERS)


def is_account_error_placeholder_url(url: str) -> bool:
  """Return `True` if `url` path indicates an account/connection error TS."""
  path_lower = (url or "").split("?", 1)[0].lower()
  return any(marker in path_lower for marker in ACCOUNT_ERROR_STREAM_MARKERS)


def has_channel_offline_marker(text: str) -> bool:
  """Return `True` if manifest text references a channel-offline TS marker."""
  low = (text or "").lower()
  return any(marker in low for marker in CHANNEL_OFFLINE_STREAM_MARKERS)


def has_account_error_marker(text: str) -> bool:
  """Return `True` if manifest text references an account-error TS marker."""
  low = (text or "").lower()
  return any(marker in low for marker in ACCOUNT_ERROR_STREAM_MARKERS)


def is_offline_placeholder_url(url: str) -> bool:
  """Return `True` if `url` path matches a known panel offline/error TS."""
  return is_channel_offline_placeholder_url(
    url
  ) or is_account_error_placeholder_url(url)


def sanitize_single_line_text(value: str) -> str:
  """Collapse CR/LF/control characters so M3U header/title lines stay 1-line."""
  cleaned = _CONTROL_WS_RE.sub(" ", value or "")
  return _MULTI_SPACE_RE.sub(" ", cleaned).strip()


def strip_xml_illegal_chars(value: str) -> str:
  """Remove XML 1.0 disallowed C0/DEL control bytes while keeping whitespace."""
  if not value:
    return ""
  return _XML_ILLEGAL_CTRL_RE.sub("", value)

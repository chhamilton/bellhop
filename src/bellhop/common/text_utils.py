"""Shared text normalization, callsign stemming, XML & M3U safety helpers."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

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

OFFLINE_STREAM_MARKERS: tuple[str, ...] = (
  "/black.ts",
  "/offline.ts",
  "/dummy.ts",
  "/unavailable.ts",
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


def dedupe_casefold(items: Iterable[str]) -> list[str]:
  """Deduplicate whitespace-normalized strings case-insensitively in order."""
  seen: set[str] = set()
  out: list[str] = []
  for raw in items:
    cleaned = " ".join(raw.split())
    if not cleaned:
      continue
    key = cleaned.casefold()
    if key not in seen:
      seen.add(key)
      out.append(cleaned)
  return out


def callsign_stem(callsign: str | None) -> str:
  """Strip broadcast HD/DT/TV/country/digit suffixes from a station callsign."""
  up = (callsign or "").strip().upper()
  if not up:
    return ""
  stemmed = _CALLSIGN_EPG_SUFFIX_RE.sub("", up).strip("-_ ")
  return stemmed if len(stemmed) >= 3 else up


def is_offline_placeholder_url(url: str) -> bool:
  """Return `True` if `url` path matches a known panel offline loop TS."""
  path_lower = (url or "").split("?", 1)[0].lower()
  return any(marker in path_lower for marker in OFFLINE_STREAM_MARKERS)


def sanitize_single_line_text(value: str) -> str:
  """Collapse CR/LF/control characters so M3U header/title lines stay 1-line."""
  cleaned = _CONTROL_WS_RE.sub(" ", value or "")
  return _MULTI_SPACE_RE.sub(" ", cleaned).strip()


def strip_xml_illegal_chars(value: str) -> str:
  """Remove XML 1.0 disallowed C0/DEL control bytes while keeping whitespace."""
  if not value:
    return ""
  return _XML_ILLEGAL_CTRL_RE.sub("", value)

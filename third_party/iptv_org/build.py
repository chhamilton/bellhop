#!/usr/bin/env python3
"""Reproducible builder and integrity verifier for Bellhop's `iptv-org` DB.

Fetches (or reads locally) the pinned upstream `iptv-org/database` revision,
verifies upstream CSV SHA-256 digests, applies the checked-in unified diff
patch in pure Python with strict byte-exact matching, validates dataset keys
and referential integrity, and writes deterministic `<dataset>.json.gz` plus
`manifest.json` outputs.

Uses Python >= 3.10 standard library modules only so both local dev builds and
minimal Alpine Docker multi-stage builds run without extra dependencies.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import json
import os
import re
import sys
import tarfile
import tempfile
import urllib.request
from collections.abc import Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PIN_PATH = Path(__file__).resolve().parent / "pin.json"
DEFAULT_OUTPUT_DIR = REPO_ROOT / "src" / "bellhop" / "data" / "iptv_org"

CSV_DATASETS: tuple[str, ...] = (
  "blocklist",
  "categories",
  "channels",
  "cities",
  "countries",
  "feeds",
  "languages",
  "logos",
  "regions",
  "subdivisions",
  "timezones",
)

DATASETS: tuple[str, ...] = (
  "blocklist",
  "categories",
  "channel_locales",
  "channels",
  "cities",
  "countries",
  "feeds",
  "languages",
  "logos",
  "regions",
  "subdivisions",
  "timezones",
)

EXPECTED_HEADERS: dict[str, tuple[str, ...]] = {
  "blocklist": ("channel", "reason", "ref"),
  "categories": ("id", "name", "description"),
  "channels": (
    "id",
    "name",
    "alt_names",
    "network",
    "owners",
    "country",
    "categories",
    "is_nsfw",
    "launched",
    "closed",
    "replaced_by",
    "website",
  ),
  "cities": ("country", "subdivision", "code", "name", "wikidata_id"),
  "countries": ("name", "code", "languages", "flag"),
  "feeds": (
    "channel",
    "id",
    "name",
    "alt_names",
    "is_main",
    "broadcast_area",
    "timezones",
    "languages",
    "format",
  ),
  "languages": ("code", "name"),
  "logos": (
    "channel",
    "feed",
    "in_use",
    "tags",
    "width",
    "height",
    "format",
    "url",
  ),
  "regions": ("code", "name", "countries"),
  "subdivisions": ("country", "code", "name", "parent"),
  "timezones": ("id", "utc_offset", "countries"),
}

LIST_COLS: frozenset[str] = frozenset(
  {
    "alt_names",
    "owners",
    "broadcast_area",
    "languages",
    "categories",
    "countries",
    "timezones",
    "tags",
  }
)
BOOL_COLS: frozenset[str] = frozenset({"is_nsfw", "is_main", "in_use"})
NUM_COLS: frozenset[str] = frozenset({"width", "height"})
NULLABLE_STR_COLS: frozenset[str] = frozenset(
  {
    "network",
    "subdivision",
    "launched",
    "closed",
    "replaced_by",
    "website",
    "logo",
    "format",
    "feed",
    "parent",
  }
)

_COMMIT_HEX_RE = re.compile(r"^[0-9a-f]{40}$")
_HUNK_HEADER_RE = re.compile(
  rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?\r?\n?$"
)
_LANG_CODE_RE = re.compile(r"^[a-z]{3}$")


class BuildError(RuntimeError):
  """Raised when building or verifying the pinned `iptv-org` DB fails."""


class PatchApplyError(BuildError):
  """Raised when applying a unified diff fails context or path checks."""


class DatasetValidationError(BuildError):
  """Raised when parsed CSV data fails schema or integrity validation."""


def sha256_bytes(data: bytes) -> str:
  """Return lowercase hex SHA-256 digest for ``data``."""
  return hashlib.sha256(data).hexdigest()


def _parse_safe_patch_target(header_line: bytes, prefix: bytes) -> str:
  """Extract validated ``data/<name>.csv`` relative path from diff line."""
  text = header_line.rstrip(b"\r\n").decode("utf-8", errors="strict")
  # Handle optional trailing tab timestamp emitted by some diff generators.
  path_part = text[4:].split("\t", 1)[0]
  if path_part == "/dev/null":
    raise PatchApplyError(
      f"Unsupported /dev/null target in patch header: {text!r}"
    )
  pref_str = prefix.decode("ascii")
  if not path_part.startswith(pref_str):
    raise PatchApplyError(
      f"Expected diff path prefix {pref_str!r}, got {path_part!r}"
    )
  rel = path_part[len(pref_str) :]
  posix = PurePosixPath(rel)
  if posix.is_absolute() or ".." in posix.parts:
    raise PatchApplyError(f"Unsafe path traversal in patch: {rel!r}")
  if len(posix.parts) != 2 or posix.parts[0] != "data":
    raise PatchApplyError(
      f"Patch paths must target data/<dataset>.csv, got {rel!r}"
    )
  filename = posix.parts[1]
  if not filename.endswith(".csv"):
    raise PatchApplyError(f"Patch target must be a .csv file: {rel!r}")
  return filename[:-4]


def _strip_line_terminator(line: bytes) -> bytes:
  """Remove a single trailing LF or CRLF marker (used for NO-NEWLINE hunks)."""
  if line.endswith(b"\r\n"):
    return line[:-2]
  if line.endswith((b"\n", b"\r")):
    return line[:-1]
  return line


def _apply_file_hunks(
  dataset_name: str,
  original: bytes,
  hunks: list[tuple[int, int, int, int, list[bytes]]],
) -> bytes:
  """Apply parsed unified hunks to one CSV payload with zero fuzz."""
  src_lines = original.splitlines(keepends=True)
  out_lines: list[bytes] = []
  cursor = 0

  for old_start, old_count, _new_start, new_count, body in hunks:
    target_idx = old_start if old_count == 0 else old_start - 1
    if target_idx < cursor or target_idx > len(src_lines):
      raise PatchApplyError(
        f"{dataset_name}.csv: hunk start out of range "
        f"(-{old_start},{old_count}) at cursor {cursor}/{len(src_lines)}"
      )
    out_lines.extend(src_lines[cursor:target_idx])
    cursor = target_idx

    expected_old: list[bytes] = []
    replacement: list[bytes] = []
    prev_kind: str | None = None

    for raw_line in body:
      if raw_line.startswith(b"\\ No newline at end of file"):
        if prev_kind in ("ctx", "del") and expected_old:
          expected_old[-1] = _strip_line_terminator(expected_old[-1])
        if prev_kind in ("ctx", "add") and replacement:
          replacement[-1] = _strip_line_terminator(replacement[-1])
        prev_kind = None
        continue

      tag = raw_line[:1]
      content = raw_line[1:]
      if tag == b" ":
        expected_old.append(content)
        replacement.append(content)
        prev_kind = "ctx"
      elif tag == b"-":
        expected_old.append(content)
        prev_kind = "del"
      elif tag == b"+":
        replacement.append(content)
        prev_kind = "add"
      else:
        raise PatchApplyError(
          f"{dataset_name}.csv: unexpected hunk line prefix {tag!r}"
        )

    if len(expected_old) != old_count or len(replacement) != new_count:
      raise PatchApplyError(
        f"{dataset_name}.csv: hunk line count mismatch at -{old_start}: "
        f"expected ({old_count}, {new_count}), "
        f"got ({len(expected_old)}, {len(replacement)})"
      )

    actual_slice = src_lines[cursor : cursor + old_count]
    if actual_slice != expected_old:
      for offset, (exp, act) in enumerate(
        zip(expected_old, actual_slice, strict=False)
      ):
        if exp != act:
          raise PatchApplyError(
            f"{dataset_name}.csv: hunk mismatch at old line "
            f"{old_start + offset}: expected {exp!r}, found {act!r}"
          )
      raise PatchApplyError(
        f"{dataset_name}.csv: hunk truncated past EOF at line {old_start}"
      )

    out_lines.extend(replacement)
    cursor += old_count

  out_lines.extend(src_lines[cursor:])
  return b"".join(out_lines)


def apply_unified_patch(
  csv_files: Mapping[str, bytes],
  patch_bytes: bytes,
) -> dict[str, bytes]:
  """Apply a git unified diff strictly to a mapping of CSV byte payloads."""
  patched = dict(csv_files)
  if not patch_bytes.strip():
    return patched

  lines = patch_bytes.splitlines(keepends=True)
  idx = 0
  total = len(lines)
  parsed_file_hunks: list[
    tuple[str, list[tuple[int, int, int, int, list[bytes]]]]
  ] = []

  while idx < total:
    line = lines[idx]
    if line.startswith(b"diff --git "):
      parts = line.rstrip(b"\r\n").decode("utf-8", errors="strict").split(" ")
      if len(parts) < 4:
        raise PatchApplyError(f"Malformed diff --git header: {line!r}")
      idx += 1
      while idx < total and not lines[idx].startswith((b"--- ", b"diff ")):
        if lines[idx].startswith((b"GIT binary patch", b"rename ", b"copy ")):
          raise PatchApplyError(
            f"Unsupported git diff directive: {lines[idx]!r}"
          )
        idx += 1
      if idx >= total or not lines[idx].startswith(b"--- "):
        raise PatchApplyError(f"Missing --- header after {line!r}")
      line = lines[idx]

    if not line.startswith(b"--- "):
      raise PatchApplyError(
        f"Unexpected line outside diff hunk at patch line {idx + 1}: {line!r}"
      )
    old_name = _parse_safe_patch_target(line, b"a/")
    idx += 1
    if idx >= total or not lines[idx].startswith(b"+++ "):
      raise PatchApplyError(f"Missing +++ header after --- for {old_name}.csv")
    new_name = _parse_safe_patch_target(lines[idx], b"b/")
    if old_name != new_name:
      raise PatchApplyError(
        f"Cross-file rename not supported: {old_name!r} -> {new_name!r}"
      )
    if new_name not in patched:
      raise PatchApplyError(f"Patch references unknown dataset {new_name}.csv")
    idx += 1

    file_hunks: list[tuple[int, int, int, int, list[bytes]]] = []
    while idx < total and lines[idx].startswith(b"@@ "):
      hdr = lines[idx]
      match = _HUNK_HEADER_RE.match(hdr)
      if match is None:
        raise PatchApplyError(f"Malformed hunk header in {new_name}: {hdr!r}")
      old_start = int(match.group(1))
      old_count = int(match.group(2)) if match.group(2) is not None else 1
      new_start = int(match.group(3))
      new_count = int(match.group(4)) if match.group(4) is not None else 1
      idx += 1

      body: list[bytes] = []
      while idx < total:
        cur = lines[idx]
        if cur.startswith((b"@@ ", b"diff --git ", b"--- ")):
          break
        if cur[:1] in (b" ", b"-", b"+") or cur.startswith(
          b"\\ No newline at end of file"
        ):
          body.append(cur)
          idx += 1
        else:
          raise PatchApplyError(
            f"Unexpected line in hunk for {new_name}.csv at patch line "
            f"{idx + 1}: {cur!r}"
          )
      file_hunks.append((old_start, old_count, new_start, new_count, body))

    if not file_hunks:
      raise PatchApplyError(f"No hunks parsed for data/{new_name}.csv")
    parsed_file_hunks.append((new_name, file_hunks))

  for dataset_name, hunks in parsed_file_hunks:
    patched[dataset_name] = _apply_file_hunks(
      dataset_name, patched[dataset_name], hunks
    )
  return patched


def load_upstream_csvs_from_tarball(
  tarball_path: Path,
  datasets: Sequence[str] = CSV_DATASETS,
) -> dict[str, bytes]:
  """Load upstream `data/<dataset>.csv` byte payloads from a GitHub tarball."""
  want = {f"{name}.csv": name for name in datasets}
  found: dict[str, bytes] = {}
  with tarfile.open(tarball_path, mode="r:gz") as archive:
    for member in archive.getmembers():
      if not member.isreg():
        continue
      posix = PurePosixPath(member.name)
      if ".." in posix.parts or posix.is_absolute():
        continue
      if len(posix.parts) == 3:
        is_root_data = posix.parts[1] == "data"
      elif len(posix.parts) == 2:
        is_root_data = posix.parts[0] == "data"
      else:
        is_root_data = False
      if not is_root_data:
        continue
      ds_name = want.get(posix.parts[-1])
      if ds_name is None:
        continue
      extracted = archive.extractfile(member)
      if extracted is None:
        continue
      with extracted:
        found[ds_name] = extracted.read()
  missing = [name for name in datasets if name not in found]
  if missing:
    raise BuildError(
      f"Tarball {tarball_path} missing datasets: {', '.join(missing)}"
    )
  return found


def load_upstream_csvs_from_dir(
  source_dir: Path,
  datasets: Sequence[str] = CSV_DATASETS,
) -> dict[str, bytes]:
  """Load upstream CSV bytes from a checkout (`dir/data/` or `dir/`)."""
  data_subdir = source_dir / "data"
  base = data_subdir if data_subdir.is_dir() else source_dir
  found: dict[str, bytes] = {}
  for name in datasets:
    csv_path = base / f"{name}.csv"
    if not csv_path.is_file():
      raise BuildError(f"Missing CSV dataset file: {csv_path}")
    found[name] = csv_path.read_bytes()
  return found


def load_upstream_channel_locales_from_tarball(
  tarball_path: Path,
) -> dict[str, bytes]:
  """Load non-English root `locales/<lang>/channels.json` bytes from tarball."""
  found: dict[str, bytes] = {}
  with tarfile.open(tarball_path, mode="r:gz") as archive:
    for member in archive.getmembers():
      if not member.isreg():
        continue
      posix = PurePosixPath(member.name)
      if ".." in posix.parts or posix.is_absolute():
        continue
      if (
        len(posix.parts) == 4
        and posix.parts[1] == "locales"
        and posix.parts[3] == "channels.json"
      ):
        lang = posix.parts[2]
      elif (
        len(posix.parts) == 3
        and posix.parts[0] == "locales"
        and posix.parts[2] == "channels.json"
      ):
        lang = posix.parts[1]
      else:
        continue
      if lang == "en":
        continue
      extracted = archive.extractfile(member)
      if extracted is None:
        continue
      with extracted:
        found[f"locales/{lang}/channels.json"] = extracted.read()
  return dict(sorted(found.items()))


def load_upstream_channel_locales_from_dir(
  source_dir: Path,
) -> dict[str, bytes]:
  """Load non-English `locales/<lang>/channels.json` bytes from a checkout."""
  locales_dir = source_dir / "locales"
  if not locales_dir.is_dir():
    return {}
  found: dict[str, bytes] = {}
  for lang_dir in sorted(locales_dir.iterdir()):
    if not lang_dir.is_dir() or lang_dir.name == "en":
      continue
    ch_json = lang_dir / "channels.json"
    if ch_json.is_file():
      found[f"locales/{lang_dir.name}/channels.json"] = ch_json.read_bytes()
  return found


def compute_locales_digest(locale_blobs: Mapping[str, bytes]) -> str:
  """Compute deterministic aggregate SHA-256 over locale JSON payloads."""
  digest_map = {
    rel: sha256_bytes(blob) for rel, blob in sorted(locale_blobs.items())
  }
  encoded = json.dumps(
    digest_map, ensure_ascii=True, separators=(",", ":"), sort_keys=True
  ).encode("utf-8")
  return sha256_bytes(encoded)


def parse_channel_locales(
  locale_blobs: Mapping[str, bytes],
  valid_channel_ids: set[str],
) -> list[dict[str, Any]]:
  """Parse non-English `locales/<lang>/channels.json` payloads into rows."""
  grouped: dict[tuple[str, str], tuple[str | None, list[str]]] = {}
  for rel_path, raw_bytes in sorted(locale_blobs.items()):
    parts = PurePosixPath(rel_path).parts
    if len(parts) != 3 or parts[0] != "locales":
      raise DatasetValidationError(f"Unexpected locale path: {rel_path!r}")
    locale = parts[1]
    try:
      data = json.loads(raw_bytes.decode("utf-8", errors="strict"))
    except (UnicodeDecodeError, ValueError) as exc:
      raise DatasetValidationError(
        f"Invalid UTF-8 JSON in {rel_path}: {exc}"
      ) from exc
    if not isinstance(data, dict):
      raise DatasetValidationError(f"{rel_path} must contain a JSON object")

    per_ch_name: dict[str, str] = {}
    per_ch_alts: dict[str, list[str]] = {}
    for raw_key, raw_val in data.items():
      cid, sep, field = str(raw_key).partition("/")
      if not sep or cid not in valid_channel_ids:
        continue
      if field == "name" and isinstance(raw_val, str):
        cleaned = raw_val.strip()
        if cleaned:
          per_ch_name[cid] = cleaned
      elif field == "alt_names" and isinstance(raw_val, list):
        alts = per_ch_alts.setdefault(cid, [])
        seen_alts = {item.lower() for item in alts}
        for raw_item in raw_val:
          if isinstance(raw_item, str):
            item = raw_item.strip()
            if item and item.lower() not in seen_alts:
              alts.append(item)
              seen_alts.add(item.lower())

    for cid in sorted(set(per_ch_name) | set(per_ch_alts)):
      name_val = per_ch_name.get(cid)
      alt_list = per_ch_alts.get(cid, [])
      if name_val is not None or alt_list:
        grouped[(cid, locale)] = (name_val, alt_list)

  return [
    {
      "channel": cid,
      "locale": locale,
      "name": name_val,
      "alt_names": alt_list,
    }
    for (cid, locale), (name_val, alt_list) in sorted(grouped.items())
  ]


def download_upstream_tarball(
  repository: str,
  commit: str,
  dest_path: Path,
) -> Path:
  """Download an immutable commit tarball from GitHub to ``dest_path``."""
  if not _COMMIT_HEX_RE.match(commit):
    raise BuildError(f"Invalid upstream commit SHA: {commit!r}")
  repo_url = repository.rstrip("/")
  if not repo_url.startswith("https://"):
    raise BuildError(f"Upstream repository must use HTTPS: {repository!r}")
  url = f"{repo_url}/archive/{commit}.tar.gz"
  dest_path.parent.mkdir(parents=True, exist_ok=True)
  req = urllib.request.Request(
    url, headers={"User-Agent": "Bellhop-IptvOrgBuilder/1.0"}
  )
  tmp_fd, tmp_name = tempfile.mkstemp(
    prefix=".tmp-iptv-org-", suffix=".tar.gz", dir=dest_path.parent
  )
  os.close(tmp_fd)
  tmp_path = Path(tmp_name)
  try:
    with urllib.request.urlopen(req, timeout=120) as resp:
      status = getattr(resp, "status", 200)
      if int(status) >= 400:
        raise BuildError(f"HTTP {status} fetching {url}")
      with tmp_path.open("wb") as out_fh:
        while True:
          chunk = resp.read(65536)
          if not chunk:
            break
          out_fh.write(chunk)
    os.chmod(tmp_path, 0o644)
    os.replace(tmp_path, dest_path)
  except BaseException as exc:
    tmp_path.unlink(missing_ok=True)
    if isinstance(exc, BuildError):
      raise
    raise BuildError(f"Failed downloading {url}: {exc}") from exc
  return dest_path


def _coerce_csv_row(raw: Mapping[str | None, str | None]) -> dict[str, Any]:
  """Convert one CSV row using `iptv-org/database` `parseCSV` rules."""
  if None in raw:
    raise DatasetValidationError(
      f"Malformed CSV row with extra trailing columns: {raw!r}"
    )
  obj: dict[str, Any] = {}
  for key, raw_val in raw.items():
    if key is None:
      continue
    if raw_val is None:
      raise DatasetValidationError(f"Missing column {key!r} in CSV row")
    val = raw_val.strip()
    if key in LIST_COLS:
      obj[key] = [item for item in val.split(";") if item]
    elif key in BOOL_COLS:
      if val == "TRUE":
        obj[key] = True
      elif val == "FALSE":
        obj[key] = False
      else:
        obj[key] = val
    elif key in NUM_COLS:
      if val.isdigit():
        obj[key] = int(val)
      elif val:
        try:
          obj[key] = float(val)
        except ValueError as exc:
          raise DatasetValidationError(
            f"Invalid numeric value {val!r} for {key!r}"
          ) from exc
      else:
        obj[key] = 0
    elif key in NULLABLE_STR_COLS:
      obj[key] = None if val == "" else val
    else:
      obj[key] = val
  return obj


def csv_bytes_to_rows(
  csv_bytes: bytes,
  *,
  dataset_name: str,
) -> list[dict[str, Any]]:
  """Parse strict UTF-8 CSV bytes into coerced `iptv-org` JSON row dicts."""
  try:
    text = csv_bytes.decode("utf-8", errors="strict")
  except UnicodeDecodeError as exc:
    raise DatasetValidationError(
      f"{dataset_name}.csv is not valid UTF-8: {exc}"
    ) from exc

  reader = csv.DictReader(io.StringIO(text, newline=""))
  expected = EXPECTED_HEADERS.get(dataset_name)
  fieldnames = tuple(reader.fieldnames or ())
  if expected is not None and fieldnames != expected:
    raise DatasetValidationError(
      f"{dataset_name}.csv header mismatch: "
      f"expected {expected!r}, got {fieldnames!r}"
    )
  return [_coerce_csv_row(row) for row in reader]


def _collect_unique_keys(
  rows: Sequence[Mapping[str, Any]],
  *,
  dataset: str,
  key_fn: Any,
  case_insensitive: bool = False,
) -> set[Any]:
  seen: set[Any] = set()
  for row in rows:
    raw_key = key_fn(row)
    norm_key = (
      tuple(str(part).lower() for part in raw_key)
      if isinstance(raw_key, tuple) and case_insensitive
      else (str(raw_key).lower() if case_insensitive else raw_key)
    )
    if norm_key in seen:
      raise DatasetValidationError(f"Duplicate key in {dataset}: {raw_key!r}")
    seen.add(norm_key)
  return seen


def validate_datasets(parsed: Mapping[str, list[dict[str, Any]]]) -> None:
  """Verify unique keys and referential integrity across datasets."""
  missing = [name for name in CSV_DATASETS if name not in parsed]
  if missing:
    raise DatasetValidationError(
      f"Missing parsed datasets for validation: {', '.join(missing)}"
    )

  country_codes: set[str] = _collect_unique_keys(
    parsed["countries"],
    dataset="countries",
    key_fn=lambda r: str(r["code"]).upper(),
  )
  region_codes: set[str] = _collect_unique_keys(
    parsed["regions"],
    dataset="regions",
    key_fn=lambda r: str(r["code"]).upper(),
  )
  subdivision_codes: set[str] = _collect_unique_keys(
    parsed["subdivisions"],
    dataset="subdivisions",
    key_fn=lambda r: str(r["code"]).upper(),
  )
  city_codes: set[str] = _collect_unique_keys(
    parsed["cities"],
    dataset="cities",
    key_fn=lambda r: str(r["code"]),
  )
  _collect_unique_keys(
    parsed["languages"],
    dataset="languages",
    key_fn=lambda r: str(r["code"]),
  )
  category_ids: set[str] = _collect_unique_keys(
    parsed["categories"],
    dataset="categories",
    key_fn=lambda r: str(r["id"]),
  )
  timezone_ids: set[str] = _collect_unique_keys(
    parsed["timezones"],
    dataset="timezones",
    key_fn=lambda r: str(r["id"]),
  )

  channel_ids: set[str] = set()
  for ch in parsed["channels"]:
    cid = str(ch["id"])
    if not cid:
      raise DatasetValidationError("Channel entry with empty id")
    if cid in channel_ids:
      raise DatasetValidationError(f"Duplicate channel id: {cid!r}")
    channel_ids.add(cid)

    country = str(ch["country"]).upper()
    if country not in country_codes:
      raise DatasetValidationError(
        f"Channel {cid!r} references unknown country {ch['country']!r}"
      )
    for cat in ch["categories"]:
      if cat not in category_ids:
        raise DatasetValidationError(
          f"Channel {cid!r} references unknown category {cat!r}"
        )

  feed_keys: set[tuple[str, str]] = set()
  for fd in parsed["feeds"]:
    cid = str(fd["channel"])
    fid = str(fd["id"])
    if cid not in channel_ids:
      raise DatasetValidationError(
        f"Feed {cid}@{fid} references missing channel {cid!r}"
      )
    fkey = (cid.lower(), fid.lower())
    if fkey in feed_keys:
      raise DatasetValidationError(f"Duplicate feed key: {cid}@{fid}")
    feed_keys.add(fkey)

    for tz in fd["timezones"]:
      if tz not in timezone_ids:
        raise DatasetValidationError(
          f"Feed {cid}@{fid} references unknown timezone {tz!r}"
        )
    for lang in fd["languages"]:
      if not _LANG_CODE_RE.match(str(lang)):
        raise DatasetValidationError(
          f"Feed {cid}@{fid} has invalid 3-letter language code {lang!r}"
        )
    for area in fd["broadcast_area"]:
      area_str = str(area)
      if area_str.startswith("c/"):
        if area_str[2:].upper() not in country_codes:
          raise DatasetValidationError(
            f"Feed {cid}@{fid} references unknown country area {area_str!r}"
          )
      elif area_str.startswith("r/"):
        if area_str[2:].upper() not in region_codes:
          raise DatasetValidationError(
            f"Feed {cid}@{fid} references unknown region area {area_str!r}"
          )
      elif area_str.startswith("s/"):
        if area_str[2:].upper() not in subdivision_codes:
          raise DatasetValidationError(
            f"Feed {cid}@{fid} references unknown subdivision {area_str!r}"
          )
      elif area_str.startswith("ct/"):
        if area_str[3:] not in city_codes:
          raise DatasetValidationError(
            f"Feed {cid}@{fid} references unknown city {area_str!r}"
          )
      else:
        raise DatasetValidationError(
          f"Feed {cid}@{fid} has unsupported broadcast_area {area_str!r}"
        )

  for ch in parsed["channels"]:
    rb = ch["replaced_by"]
    if rb:
      rb_ch, sep, rb_fd = str(rb).partition("@")
      if rb_ch not in channel_ids:
        raise DatasetValidationError(
          f"Channel {ch['id']!r} replaced_by references missing channel {rb!r}"
        )
      if sep and rb_fd and (rb_ch.lower(), rb_fd.lower()) not in feed_keys:
        raise DatasetValidationError(
          f"Channel {ch['id']!r} replaced_by references missing feed {rb!r}"
        )

  logo_keys: set[tuple[str, str, str]] = set()
  for lg in parsed["logos"]:
    cid = str(lg["channel"])
    fid = str(lg["feed"] or "")
    url = str(lg["url"])
    if cid not in channel_ids:
      raise DatasetValidationError(
        f"Logo references missing channel {cid!r} ({url})"
      )
    if fid and (cid.lower(), fid.lower()) not in feed_keys:
      raise DatasetValidationError(
        f"Logo references missing feed {cid}@{fid} ({url})"
      )
    lkey = (cid.lower(), fid.lower(), url.lower())
    if lkey in logo_keys:
      raise DatasetValidationError(
        f"Duplicate logo entry for ({cid}, {fid}, {url})"
      )
    logo_keys.add(lkey)

  if "channel_locales" in parsed:
    loc_keys: set[tuple[str, str]] = set()
    for row in parsed["channel_locales"]:
      cid = str(row.get("channel") or "")
      locale = str(row.get("locale") or "")
      if cid not in channel_ids:
        raise DatasetValidationError(
          f"channel_locales entry references missing channel {cid!r}"
        )
      if not locale:
        raise DatasetValidationError(
          f"channel_locales entry for {cid!r} has empty locale"
        )
      ckey = (cid.lower(), locale.lower())
      if ckey in loc_keys:
        raise DatasetValidationError(
          f"Duplicate channel_locales key: ({cid}, {locale})"
        )
      loc_keys.add(ckey)
      name_val = row.get("name")
      if name_val is not None and (
        not isinstance(name_val, str) or not name_val.strip()
      ):
        raise DatasetValidationError(
          f"channel_locales ({cid}, {locale}) has invalid name {name_val!r}"
        )
      alt_vals = row.get("alt_names")
      if not isinstance(alt_vals, list) or not all(
        isinstance(a, str) for a in alt_vals
      ):
        raise DatasetValidationError(
          f"channel_locales ({cid}, {locale}) alt_names must be a string list"
        )


def encode_json_gz(rows: Sequence[Mapping[str, Any]]) -> bytes:
  """Deterministically serialize ``rows`` to compact gzipped JSON bytes."""
  raw_json = json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode(
    "utf-8"
  )
  buf = io.BytesIO()
  with gzip.GzipFile(
    filename="", mode="wb", fileobj=buf, compresslevel=9, mtime=0
  ) as gz:
    gz.write(raw_json)
  return buf.getvalue()


def compute_content_digest(
  commit: str,
  patch_sha256: str,
  output_sha256: Mapping[str, str],
) -> str:
  """Compute deterministic aggregate digest over commit, patch, and outputs."""
  payload = {
    "commit": commit,
    "output_sha256": {k: output_sha256[k] for k in sorted(output_sha256)},
    "patch_sha256": patch_sha256,
  }
  encoded = json.dumps(
    payload, ensure_ascii=True, separators=(",", ":"), sort_keys=True
  ).encode("utf-8")
  return sha256_bytes(encoded)


def write_public_bytes(path: Path, payload: bytes) -> None:
  """Atomically write world-readable data file (`0644` file, `0755` dirs)."""
  for parent in reversed((path.parent, *path.parent.parents)):
    if not parent.exists():
      parent.mkdir(mode=0o755, parents=True, exist_ok=True)
      os.chmod(parent, 0o755)
  tmp_fd, tmp_name = tempfile.mkstemp(
    prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
  )
  tmp_path = Path(tmp_name)
  try:
    with os.fdopen(tmp_fd, "wb") as fh:
      fh.write(payload)
    os.chmod(tmp_path, 0o644)
    os.replace(tmp_path, path)
  except BaseException:
    tmp_path.unlink(missing_ok=True)
    raise


def _load_pin(pin_path: Path) -> dict[str, Any]:
  if not pin_path.is_file():
    raise BuildError(f"Pin manifest not found: {pin_path}")
  try:
    raw = json.loads(pin_path.read_text(encoding="utf-8"))
  except (OSError, ValueError) as exc:
    raise BuildError(f"Failed parsing {pin_path}: {exc}") from exc
  if not isinstance(raw, dict):
    raise BuildError(f"{pin_path} must contain a JSON object")
  for req_key in ("repository", "commit", "datasets"):
    if req_key not in raw:
      raise BuildError(f"{pin_path} missing required field {req_key!r}")
  commit = str(raw["commit"])
  if not _COMMIT_HEX_RE.match(commit):
    raise BuildError(f"Invalid 40-char commit SHA in {pin_path}: {commit!r}")
  return raw


def _read_patch_bytes(pin: Mapping[str, Any], pin_dir: Path) -> bytes:
  patch_rel = str(pin.get("patch") or "").strip()
  if not patch_rel:
    return b""
  patch_path = pin_dir / patch_rel
  if not patch_path.is_file():
    raise BuildError(f"Pinned patch file not found: {patch_path}")
  return patch_path.read_bytes()


def _verify_digest_map(
  label: str,
  expected: Mapping[str, Any],
  actual: Mapping[str, str],
) -> None:
  if not isinstance(expected, Mapping):
    raise BuildError(f"pin.json missing mapping for {label}")
  for name, act_hash in sorted(actual.items()):
    exp_hash = str(expected.get(name) or "")
    if exp_hash != act_hash:
      raise BuildError(
        f"{label} SHA-256 mismatch for {name!r}: "
        f"expected {exp_hash!r}, got {act_hash!r}"
      )


def build_database(
  *,
  pin_path: Path = DEFAULT_PIN_PATH,
  output_dir: Path = DEFAULT_OUTPUT_DIR,
  tarball: Path | None = None,
  source_dir: Path | None = None,
  cache_dir: Path | None = None,
  update_pin: bool = False,
  commit_override: str | None = None,
) -> dict[str, Any]:
  """Build deterministic `.json.gz` datasets and manifest from pinned CSVs."""
  if tarball is not None and source_dir is not None:
    raise BuildError("Specify at most one of --tarball or --source-dir")

  pin = _load_pin(pin_path)
  pin_dir = pin_path.parent
  commit = commit_override or str(pin["commit"])
  if not _COMMIT_HEX_RE.match(commit):
    raise BuildError(f"Invalid commit SHA: {commit!r}")
  if commit_override is not None and not update_pin:
    raise BuildError("--commit requires --update-pin")

  datasets = tuple(str(x) for x in pin.get("datasets", DATASETS))
  if datasets != DATASETS:
    raise BuildError(
      f"Unexpected datasets in {pin_path}: {datasets!r} (expected {DATASETS!r})"
    )

  patch_bytes = _read_patch_bytes(pin, pin_dir)
  patch_digest = sha256_bytes(patch_bytes)
  if not update_pin:
    exp_patch = str(pin.get("patch_sha256") or "")
    if exp_patch != patch_digest:
      raise BuildError(
        f"Patch SHA-256 mismatch: expected {exp_patch!r}, got {patch_digest!r}"
      )

  tmp_dl_dir: tempfile.TemporaryDirectory[str] | None = None
  try:
    if source_dir is not None:
      upstream_csvs = load_upstream_csvs_from_dir(source_dir, CSV_DATASETS)
      upstream_locales = load_upstream_channel_locales_from_dir(source_dir)
    elif tarball is not None:
      upstream_csvs = load_upstream_csvs_from_tarball(tarball, CSV_DATASETS)
      upstream_locales = load_upstream_channel_locales_from_tarball(tarball)
    elif cache_dir is not None:
      cached_tb = cache_dir / f"{commit}.tar.gz"
      if not cached_tb.is_file():
        download_upstream_tarball(str(pin["repository"]), commit, cached_tb)
      upstream_csvs = load_upstream_csvs_from_tarball(cached_tb, CSV_DATASETS)
      upstream_locales = load_upstream_channel_locales_from_tarball(cached_tb)
    else:
      tmp_dl_dir = tempfile.TemporaryDirectory(prefix="bellhop-iptv-org-")
      dl_tb = Path(tmp_dl_dir.name) / f"{commit}.tar.gz"
      download_upstream_tarball(str(pin["repository"]), commit, dl_tb)
      upstream_csvs = load_upstream_csvs_from_tarball(dl_tb, CSV_DATASETS)
      upstream_locales = load_upstream_channel_locales_from_tarball(dl_tb)
  finally:
    if tmp_dl_dir is not None:
      tmp_dl_dir.cleanup()

  upstream_hashes = {
    f"{name}.csv": sha256_bytes(upstream_csvs[name]) for name in CSV_DATASETS
  }
  locales_digest = compute_locales_digest(upstream_locales)
  if not update_pin:
    _verify_digest_map(
      "upstream_csv_sha256", pin.get("upstream_csv_sha256", {}), upstream_hashes
    )
    exp_locales = str(pin.get("upstream_locales_sha256") or "")
    if exp_locales != locales_digest:
      raise BuildError(
        f"upstream_locales_sha256 mismatch: expected {exp_locales!r}, "
        f"got {locales_digest!r}"
      )

  patched_csvs = apply_unified_patch(upstream_csvs, patch_bytes)
  parsed: dict[str, list[dict[str, Any]]] = {
    name: csv_bytes_to_rows(patched_csvs[name], dataset_name=name)
    for name in CSV_DATASETS
  }
  valid_channel_ids = {str(ch["id"]) for ch in parsed["channels"]}
  parsed["channel_locales"] = parse_channel_locales(
    upstream_locales, valid_channel_ids
  )
  validate_datasets(parsed)

  encoded_files: dict[str, bytes] = {}
  output_hashes: dict[str, str] = {}
  counts: dict[str, int] = {}
  for name in datasets:
    filename = f"{name}.json.gz"
    gz_bytes = encode_json_gz(parsed[name])
    encoded_files[filename] = gz_bytes
    output_hashes[filename] = sha256_bytes(gz_bytes)
    counts[name] = len(parsed[name])

  agg_digest = compute_content_digest(commit, patch_digest, output_hashes)
  if not update_pin:
    _verify_digest_map(
      "output_sha256", pin.get("output_sha256", {}), output_hashes
    )
    exp_agg = str(pin.get("content_digest") or "")
    if exp_agg != agg_digest:
      raise BuildError(
        f"content_digest mismatch: expected {exp_agg!r}, got {agg_digest!r}"
      )

  manifest: dict[str, Any] = {
    "schema_version": 1,
    "upstream_repository": str(pin["repository"]),
    "upstream_commit": commit,
    "license": str(pin.get("license") or "Unlicense"),
    "patch": str(pin.get("patch") or ""),
    "patch_sha256": patch_digest,
    "content_digest": agg_digest,
    "datasets": list(datasets),
    "counts": counts,
    "files": output_hashes,
  }

  for filename, gz_bytes in encoded_files.items():
    write_public_bytes(output_dir / filename, gz_bytes)
  manifest_bytes = (
    json.dumps(manifest, indent=2, ensure_ascii=False) + "\n"
  ).encode("utf-8")
  write_public_bytes(output_dir / "manifest.json", manifest_bytes)

  if update_pin:
    updated_pin = {
      "schema_version": int(pin.get("schema_version", 1)),
      "repository": str(pin["repository"]),
      "commit": commit,
      "license": str(pin.get("license") or "Unlicense"),
      "patch": str(pin.get("patch") or ""),
      "patch_sha256": patch_digest,
      "content_digest": agg_digest,
      "datasets": list(datasets),
      "counts": counts,
      "upstream_csv_sha256": {
        k: upstream_hashes[k] for k in sorted(upstream_hashes)
      },
      "upstream_locales_sha256": locales_digest,
      "output_sha256": {k: output_hashes[k] for k in sorted(output_hashes)},
    }
    write_public_bytes(
      pin_path,
      (json.dumps(updated_pin, indent=2, ensure_ascii=False) + "\n").encode(
        "utf-8"
      ),
    )

  return manifest


def verify_built_database(
  *,
  pin_path: Path = DEFAULT_PIN_PATH,
  output_dir: Path = DEFAULT_OUTPUT_DIR,
) -> dict[str, Any]:
  """Verify existing built `.json.gz`, `manifest.json`, & patch vs pin."""
  pin = _load_pin(pin_path)
  patch_bytes = _read_patch_bytes(pin, pin_path.parent)
  patch_digest = sha256_bytes(patch_bytes)
  exp_patch = str(pin.get("patch_sha256") or "")
  if patch_digest != exp_patch:
    raise BuildError(
      f"Patch SHA-256 mismatch: expected {exp_patch!r}, got {patch_digest!r}"
    )

  manifest_path = output_dir / "manifest.json"
  if not manifest_path.is_file():
    raise BuildError(
      f"Built manifest missing: {manifest_path} "
      "(run `python3 third_party/iptv_org/build.py`)"
    )
  try:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
  except (OSError, ValueError) as exc:
    raise BuildError(f"Failed parsing {manifest_path}: {exc}") from exc
  if not isinstance(manifest, dict):
    raise BuildError(f"{manifest_path} must contain a JSON object")

  if manifest.get("upstream_commit") != pin.get("commit"):
    raise BuildError(
      f"Built commit mismatch: {manifest.get('upstream_commit')!r} "
      f"vs pin {pin.get('commit')!r}"
    )
  if manifest.get("patch_sha256") != exp_patch:
    raise BuildError("Built manifest patch_sha256 does not match pin.json")
  if manifest.get("content_digest") != pin.get("content_digest"):
    raise BuildError("Built manifest content_digest does not match pin.json")
  if manifest.get("counts") != pin.get("counts"):
    raise BuildError("Built manifest counts do not match pin.json")

  expected_outputs = pin.get("output_sha256", {})
  if not isinstance(expected_outputs, Mapping) or not expected_outputs:
    raise BuildError(f"Missing output_sha256 map in {pin_path}")

  actual_outputs: dict[str, str] = {}
  for name in DATASETS:
    filename = f"{name}.json.gz"
    fpath = output_dir / filename
    if not fpath.is_file():
      raise BuildError(f"Built dataset missing: {fpath}")
    actual_outputs[filename] = sha256_bytes(fpath.read_bytes())

  _verify_digest_map("output_sha256", expected_outputs, actual_outputs)
  if manifest.get("files") != actual_outputs:
    raise BuildError("Built manifest files map does not match disk digests")
  return manifest


def main(argv: Sequence[str] | None = None) -> int:
  """CLI entrypoint for building or verifying the pinned `iptv-org` DB."""
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument(
    "--pin",
    type=Path,
    default=DEFAULT_PIN_PATH,
    help="Path to pin.json manifest (default: third_party/iptv_org/pin.json)",
  )
  parser.add_argument(
    "--output-dir",
    type=Path,
    default=DEFAULT_OUTPUT_DIR,
    help="Output directory for built .json.gz files",
  )
  parser.add_argument(
    "--tarball",
    type=Path,
    default=None,
    help="Local upstream .tar.gz archive (skips download)",
  )
  parser.add_argument(
    "--source-dir",
    type=Path,
    default=None,
    help="Local upstream iptv-org/database directory (skips download)",
  )
  parser.add_argument(
    "--cache-dir",
    type=Path,
    default=None,
    help="Optional directory to cache downloaded upstream tarball",
  )
  parser.add_argument(
    "--verify-only",
    action="store_true",
    help="Offline-verify existing built outputs and patch against pin.json",
  )
  parser.add_argument(
    "--update-pin",
    action="store_true",
    help="Recompute and update hashes/counts in pin.json during build",
  )
  parser.add_argument(
    "--commit",
    type=str,
    default=None,
    help="New 40-char upstream commit SHA (requires --update-pin)",
  )
  args = parser.parse_args(argv)

  try:
    if args.verify_only:
      manifest = verify_built_database(
        pin_path=args.pin, output_dir=args.output_dir
      )
      print(
        f"Verified iptv-org DB commit={manifest['upstream_commit'][:12]} "
        f"digest={manifest['content_digest'][:12]} "
        f"channels={manifest['counts']['channels']} "
        f"feeds={manifest['counts']['feeds']}"
      )
      return 0

    manifest = build_database(
      pin_path=args.pin,
      output_dir=args.output_dir,
      tarball=args.tarball,
      source_dir=args.source_dir,
      cache_dir=args.cache_dir,
      update_pin=args.update_pin,
      commit_override=args.commit,
    )
    print(
      f"Built iptv-org DB -> {args.output_dir} "
      f"(commit={manifest['upstream_commit'][:12]}, "
      f"digest={manifest['content_digest'][:12]}, "
      f"channels={manifest['counts']['channels']}, "
      f"feeds={manifest['counts']['feeds']})"
    )
    return 0
  except BuildError as exc:
    print(f"ERROR: {exc}", file=sys.stderr)
    return 1


if __name__ == "__main__":
  sys.exit(main())

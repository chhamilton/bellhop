"""Static pinned `iptv-org` dataset loader and integrity store.

Loads locally built `<dataset>.json.gz` (or `.json`) resources from Bellhop's
pinned `iptv-org/database` dataset (`third_party/iptv_org/`) and verifies
SHA-256 checksums against `manifest.json`.
"""

from __future__ import annotations

import gzip
import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

COUNTRY_ISO2_MAP: dict[str, str] = {
  "CAN": "CA",
  "CA": "CA",
  "USA": "US",
  "US": "US",
  "GBR": "GB",
  "UK": "GB",
  "GB": "GB",
  "FRA": "FR",
  "FR": "FR",
}

IPTV_ORG_DATASETS: tuple[str, ...] = (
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

_CACHE_CLEAR_HOOKS: list[Callable[[], None]] = []


class IptvOrgError(RuntimeError):
  """Raised when reading or verifying `iptv-org` dataset files fails."""


def normalize_country_iso2(country: str) -> str:
  """Normalize a 2- or 3-letter country code to ISO-3166 alpha-2."""
  up = country.strip().upper()
  if up in COUNTRY_ISO2_MAP:
    return COUNTRY_ISO2_MAP[up]
  return up[:2] if len(up) >= 2 else "US"


def default_iptv_org_data_dir() -> Path:
  """Return the packaged static `iptv-org` data directory."""
  return Path(__file__).resolve().parents[1] / "data" / "iptv_org"


def register_cache_clear_hook(hook: Callable[[], None]) -> None:
  """Register a callback invoked by `clear_iptv_org_cache()`."""
  if hook not in _CACHE_CLEAR_HOOKS:
    _CACHE_CLEAR_HOOKS.append(hook)


def clear_iptv_org_cache() -> None:
  """Clear in-memory cached `iptv-org` matcher/dataset instances."""
  for hook in _CACHE_CLEAR_HOOKS:
    hook()


@dataclass(frozen=True, slots=True)
class IptvOrgManifest:
  """Provenance and SHA-256 manifest for a built static `iptv-org` bundle."""

  upstream_repository: str
  upstream_commit: str
  license: str
  patch_sha256: str
  content_digest: str
  datasets: tuple[str, ...] = ()
  counts: dict[str, int] = field(default_factory=dict)
  files: dict[str, str] = field(default_factory=dict)

  @property
  def revision_tag(self) -> str:
    """Return short deterministic revision tag for snapshot invalidation."""
    return f"{self.upstream_commit[:12]}:{self.content_digest[:12]}"

  @classmethod
  def from_dict(cls, raw: Mapping[str, Any]) -> IptvOrgManifest:
    """Parse and validate a `manifest.json` mapping."""
    upstream_repo = str(raw.get("upstream_repository") or "").strip()
    upstream_commit = str(raw.get("upstream_commit") or "").strip()
    content_digest = str(raw.get("content_digest") or "").strip()
    if not upstream_commit or not content_digest:
      raise IptvOrgError(
        "Malformed iptv-org manifest.json: missing upstream_commit or "
        "content_digest"
      )
    raw_datasets = raw.get("datasets")
    datasets = (
      tuple(str(item) for item in raw_datasets)
      if isinstance(raw_datasets, list)
      else ()
    )
    raw_counts = raw.get("counts")
    counts = (
      {str(k): int(v) for k, v in raw_counts.items()}
      if isinstance(raw_counts, Mapping)
      else {}
    )
    raw_files = raw.get("files")
    files = (
      {str(k): str(v) for k, v in raw_files.items()}
      if isinstance(raw_files, Mapping)
      else {}
    )
    return cls(
      upstream_repository=upstream_repo,
      upstream_commit=upstream_commit,
      license=str(raw.get("license") or "Unlicense"),
      patch_sha256=str(raw.get("patch_sha256") or ""),
      content_digest=content_digest,
      datasets=datasets,
      counts=counts,
      files=files,
    )


class IptvOrgStore:
  """Static pinned `iptv-org` dataset reader with SHA-256 verification."""

  def __init__(self, data_dir: Path | None = None) -> None:
    self._data_dir = (
      data_dir if data_dir is not None else default_iptv_org_data_dir()
    )

  @property
  def data_dir(self) -> Path:
    """Directory holding `<dataset>.json.gz` (or `.json`) & `manifest.json`."""
    return self._data_dir

  def is_available(self) -> bool:
    """Return True if both `channels` and `feeds` datasets exist on disk."""
    return self.has_dataset("channels") and self.has_dataset("feeds")

  def has_dataset(self, name: str) -> bool:
    """Return True if dataset `name` exists on disk as `.json.gz` or `.json`."""
    return (self._data_dir / f"{name}.json.gz").is_file() or (
      self._data_dir / f"{name}.json"
    ).is_file()

  def resolve_dataset_path(self, name: str) -> Path:
    """Return the path to dataset `name` (`.json.gz` preferred over `.json`)."""
    gz_path = self._data_dir / f"{name}.json.gz"
    if gz_path.is_file():
      return gz_path
    plain_path = self._data_dir / f"{name}.json"
    if plain_path.is_file():
      return plain_path
    raise IptvOrgError(
      f"Pinned iptv-org dataset {name!r} not found under {self._data_dir}; "
      "run `python3 third_party/iptv_org/build.py` to build static data."
    )

  def load_manifest(self) -> IptvOrgManifest:
    """Load and parse `manifest.json` from `self.data_dir`."""
    manifest_path = self._data_dir / "manifest.json"
    if not manifest_path.is_file():
      raise IptvOrgError(
        f"Pinned iptv-org manifest.json not found at {manifest_path}; "
        "run `python3 third_party/iptv_org/build.py` to build static data."
      )
    try:
      raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
      raise IptvOrgError(
        f"Failed reading iptv-org manifest {manifest_path}: {exc}"
      ) from exc
    if not isinstance(raw, Mapping):
      raise IptvOrgError(
        f"Malformed iptv-org manifest {manifest_path}: expected JSON object"
      )
    return IptvOrgManifest.from_dict(raw)

  def _expected_hash_for(
    self, manifest: IptvOrgManifest, path: Path, name: str
  ) -> str:
    expected = manifest.files.get(path.name) or manifest.files.get(name)
    if not expected:
      raise IptvOrgError(
        f"Manifest missing SHA-256 entry for {path.name} in {self._data_dir}"
      )
    return expected

  def revision(self, *, verify_manifest: bool = False) -> str:
    """Return deterministic revision tag for cache invalidation."""
    ch_path = self.resolve_dataset_path("channels")
    fd_path = self.resolve_dataset_path("feeds")
    has_locales = self.has_dataset("channel_locales")
    manifest_path = self._data_dir / "manifest.json"
    if manifest_path.is_file():
      manifest = self.load_manifest()
      if verify_manifest:
        verify_names = (
          ("channels", "feeds", "channel_locales")
          if has_locales or "channel_locales" in manifest.datasets
          else ("channels", "feeds")
        )
        for ds_name in verify_names:
          p = self.resolve_dataset_path(ds_name)
          exp = self._expected_hash_for(manifest, p, ds_name)
          act = hashlib.sha256(p.read_bytes()).hexdigest()
          if act != exp:
            raise IptvOrgError(
              f"SHA-256 mismatch for {p}: expected {exp}, got {act}"
            )
      return manifest.revision_tag
    if verify_manifest:
      # Trigger standard missing-manifest error cleanly.
      self.load_manifest()
    ch_hash = hashlib.sha256(ch_path.read_bytes()).hexdigest()
    fd_hash = hashlib.sha256(fd_path.read_bytes()).hexdigest()
    if has_locales:
      loc_path = self.resolve_dataset_path("channel_locales")
      loc_hash = hashlib.sha256(loc_path.read_bytes()).hexdigest()
      raw_tag = f"{ch_hash}:{fd_hash}:{loc_hash}"
    else:
      raw_tag = f"{ch_hash}:{fd_hash}"
    return hashlib.sha256(raw_tag.encode()).hexdigest()[:24]

  def load_dataset(
    self,
    name: str,
    *,
    manifest: IptvOrgManifest | None = None,
    verify_sha256: str | None = None,
  ) -> list[dict[str, Any]]:
    """Load one `.json.gz` or `.json` dataset list from `self.data_dir`."""
    path = self.resolve_dataset_path(name)
    expected_hash = (
      self._expected_hash_for(manifest, path, name)
      if manifest is not None
      else verify_sha256
    )
    try:
      raw_bytes = path.read_bytes()
    except OSError as exc:
      raise IptvOrgError(f"Failed reading {path}: {exc}") from exc

    if expected_hash is not None:
      actual_hash = hashlib.sha256(raw_bytes).hexdigest()
      if actual_hash != expected_hash:
        raise IptvOrgError(
          f"SHA-256 mismatch for {path}: "
          f"expected {expected_hash}, got {actual_hash}"
        )

    try:
      text = (
        gzip.decompress(raw_bytes).decode("utf-8")
        if path.suffix == ".gz"
        else raw_bytes.decode("utf-8")
      )
      parsed = json.loads(text)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
      raise IptvOrgError(f"Failed decoding {path}: {exc}") from exc

    if not isinstance(parsed, list):
      raise IptvOrgError(f"Expected JSON array in {path}")
    return parsed

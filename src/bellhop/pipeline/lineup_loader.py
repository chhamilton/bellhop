"""Lineup container models for raw Schedules Direct data and projected slots."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from bellhop.common.dial import dial_sort_key
from bellhop.pipeline.models import LineupChannel


def compute_raw_sd_digest(raw_payload: Mapping[str, Any]) -> str:
  """Return SHA-256 prefix over raw SD `metadata`/`stations`/`map`."""
  canonical = json.dumps(
    {
      "metadata": raw_payload.get("metadata") or {},
      "stations": raw_payload.get("stations") or [],
      "map": raw_payload.get("map") or [],
    },
    sort_keys=True,
    separators=(",", ":"),
    ensure_ascii=False,
  )
  return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


@dataclass(slots=True)
class RawSdLineup:
  """Verbatim Schedules Direct snapshot (`stations`, `map`, `metadata`)."""

  lineup_id: str
  provider: str
  market: str
  postal_prefix: str
  retrieved_at: str
  raw_payload: dict[str, Any]
  raw_digest: str = ""
  metadata: dict[str, Any] = field(default_factory=dict)

  def __post_init__(self) -> None:
    if not self.raw_digest:
      self.raw_digest = compute_raw_sd_digest(self.raw_payload)

  def to_dict(self) -> dict[str, Any]:
    return {
      "lineup_id": self.lineup_id,
      "provider": self.provider,
      "market": self.market,
      "postal_prefix": self.postal_prefix,
      "retrieved_at": self.retrieved_at,
      "raw_digest": self.raw_digest,
      "metadata": dict(self.metadata),
      "raw_payload": dict(self.raw_payload),
    }

  @classmethod
  def from_dict(cls, data: Mapping[str, Any]) -> RawSdLineup:
    raw_payload_in = data.get("raw_payload")
    raw_payload = (
      dict(raw_payload_in) if isinstance(raw_payload_in, Mapping) else {}
    )
    return cls(
      lineup_id=str(data.get("lineup_id") or "").strip(),
      provider=str(data.get("provider") or "").strip(),
      market=str(data.get("market") or "").strip(),
      postal_prefix=str(data.get("postal_prefix") or "").strip(),
      retrieved_at=str(data.get("retrieved_at") or "").strip(),
      raw_payload=raw_payload,
      raw_digest=str(data.get("raw_digest") or "").strip(),
      metadata=dict(data.get("metadata") or {}),
    )

  @classmethod
  def from_payload(
    cls,
    lineup_id: str,
    payload: Mapping[str, Any],
    *,
    retrieved_at: str = "",
  ) -> RawSdLineup:
    canonical_id = str(lineup_id or "").strip().upper()
    raw_payload = dict(payload)
    meta_raw = raw_payload.get("metadata")
    meta: Mapping[str, Any] = meta_raw if isinstance(meta_raw, Mapping) else {}
    provider = str(
      meta.get("name") or meta.get("lineup") or canonical_id
    ).strip()
    transport = str(meta.get("transport") or "Cable").strip()
    location = str(meta.get("location") or "").strip()
    country_prefix = (
      canonical_id.split("-", 1)[0].upper() if canonical_id else ""
    )
    market = (
      f"{location} ({transport})"
      if location
      else (f"{country_prefix} ({transport})" if country_prefix else "")
    )
    postal_prefix = str(meta.get("postalCode") or "").strip()[:3].upper()
    ts = retrieved_at.strip() or datetime.now(timezone.utc).isoformat()
    return cls(
      lineup_id=canonical_id,
      provider=provider,
      market=market,
      postal_prefix=postal_prefix,
      retrieved_at=ts,
      raw_payload=raw_payload,
      raw_digest=compute_raw_sd_digest(raw_payload),
      metadata={
        "transport": transport,
        "modified": meta.get("modified", ""),
      },
    )


@dataclass(slots=True)
class CableLineup:
  """Projected cable, satellite, or OTA provider channel lineup."""

  provider: str
  market: str
  postal_prefix: str
  channels: list[LineupChannel]
  lineup_id: str = ""
  retrieved_at: str = ""
  metadata: dict[str, Any] = field(default_factory=dict)

  @property
  def total_dial_positions(self) -> int:
    """Total dial slots (counting paired SD + HD positions)."""
    return sum(
      2 if (ch.sd_chno is not None and ch.sd_chno != ch.chno) else 1
      for ch in self.channels
    )

  def to_dict(self) -> dict[str, Any]:
    return {
      "lineup_id": self.lineup_id,
      "provider": self.provider,
      "market": self.market,
      "postal_prefix": self.postal_prefix,
      "retrieved_at": self.retrieved_at,
      "metadata": self.metadata,
      "channels": [ch.to_dict() for ch in self.channels],
    }

  @classmethod
  def from_dict(
    cls,
    data: Mapping[str, Any],
    excluded_channels: set[int] | None = None,
  ) -> CableLineup:
    excluded = excluded_channels or set()
    resolved_id = str(data.get("lineup_id") or "")
    resolved_provider = str(data.get("provider", "TV Provider"))
    channels: list[LineupChannel] = []
    for entry in data.get("channels", []):
      ch = LineupChannel.from_dict(entry)
      if ch.chno in excluded or (
        ch.sd_chno is not None and ch.sd_chno in excluded
      ):
        continue
      channels.append(ch)
    channels.sort(key=lambda c: dial_sort_key(c.chno, c.channel_number))
    return cls(
      lineup_id=resolved_id,
      provider=resolved_provider,
      market=str(data.get("market", "")),
      postal_prefix=str(data.get("postal_prefix", "")),
      retrieved_at=str(data.get("retrieved_at", "")),
      metadata=dict(data.get("metadata") or {}),
      channels=channels,
    )

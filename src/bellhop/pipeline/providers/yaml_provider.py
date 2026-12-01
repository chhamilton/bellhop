"""Curated local YAML lineup provider implementing `LineupProvider`."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from bellhop.pipeline.lineup_loader import (
  DEFAULT_BELL_FIBE_MTL_LINEUP_ID,
  CableLineup,
  load_lineup,
)

if TYPE_CHECKING:
  from bellhop.pipeline.iptv_org import IptvOrgIndex
  from bellhop.pipeline.models import PipelineProgressCallback
from bellhop.pipeline.providers.base import (
  LineupBackendError,
  LineupProvider,
)


class YamlLineupProvider(LineupProvider):
  """Loads cable lineups from a local curated YAML lineup file."""

  backend_name = "yaml"

  SUPPORTED_DEFAULT_IDS = frozenset(
    {
      DEFAULT_BELL_FIBE_MTL_LINEUP_ID,
      "CAN-BELLFIBE-QC-X",
    }
  )

  def __init__(self, yaml_path: Path) -> None:
    self.yaml_path = yaml_path

  def supports(self, lineup_id: str, *, backend_hint: str = "auto") -> bool:
    hint = backend_hint.strip().lower()
    if hint == "yaml":
      return True
    if hint != "auto":
      return False

    cleaned = lineup_id.strip().upper()
    if cleaned.startswith("YAML:"):
      return True
    return cleaned in self.SUPPORTED_DEFAULT_IDS

  async def retrieve_lineup(
    self,
    lineup_id: str,
    *,
    postal_code: str = "",
    excluded_channels: set[int] | None = None,
    iptv_org_index: IptvOrgIndex | None = None,
    on_progress: PipelineProgressCallback | None = None,
  ) -> CableLineup:
    _ = iptv_org_index, on_progress
    if not self.yaml_path.is_file():
      raise LineupBackendError(f"Lineup YAML file not found: {self.yaml_path}")
    raw_id = lineup_id.strip()
    if raw_id.upper().startswith("YAML:"):
      raw_id = raw_id.split(":", 1)[1].strip()
    lineup = load_lineup(self.yaml_path, excluded_channels=excluded_channels)
    if raw_id:
      lineup.lineup_id = raw_id.upper()
    if postal_code:
      lineup.postal_prefix = postal_code.strip()[:3].upper()
    lineup.retrieved_at = datetime.now(timezone.utc).isoformat()
    lineup.metadata["backend"] = self.backend_name
    lineup.metadata["source_file"] = str(self.yaml_path)
    return lineup

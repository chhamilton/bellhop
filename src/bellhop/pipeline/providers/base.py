"""Abstract interface and shared types for cable/OTA lineup backends."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

from bellhop.pipeline.lineup_loader import CableLineup

if TYPE_CHECKING:
  from bellhop.pipeline.iptv_org import IptvOrgIndex
  from bellhop.pipeline.models import PipelineProgressCallback


class LineupBackendError(RuntimeError):
  """Raised when a lineup backend fails auth, discovery, or retrieval."""


class LineupProvider(ABC):
  """Interface implemented by all cable/satellite/OTA lineup backends."""

  backend_name: str = "abstract"

  @abstractmethod
  def supports(self, lineup_id: str, *, backend_hint: str = "auto") -> bool:
    """Return True if this backend handles `lineup_id` under `backend_hint`."""

  @abstractmethod
  async def retrieve_lineup(
    self,
    lineup_id: str,
    *,
    postal_code: str = "",
    excluded_channels: set[int] | None = None,
    iptv_org_index: IptvOrgIndex | None = None,
    on_progress: PipelineProgressCallback | None = None,
  ) -> CableLineup:
    """Retrieve and normalize a full channel lineup for `lineup_id`."""

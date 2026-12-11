"""Abstract interface for Schedules Direct lineup backends."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

from bellhop.pipeline.lineup_loader import RawSdLineup

if TYPE_CHECKING:
  from bellhop.pipeline.models import PipelineProgressCallback


class LineupBackendError(RuntimeError):
  """Raised when a lineup backend fails auth, discovery, or retrieval."""


class LineupProvider(ABC):
  """Interface implemented by Schedules Direct lineup backends."""

  backend_name: str = "schedules_direct"

  @abstractmethod
  async def fetch_raw_lineup(
    self,
    lineup_id: str,
    *,
    postal_code: str = "",
    on_progress: PipelineProgressCallback | None = None,
  ) -> RawSdLineup:
    """Retrieve the full raw lineup payload for `lineup_id`."""

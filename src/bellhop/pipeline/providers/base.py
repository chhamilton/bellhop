"""Abstract interface for Schedules Direct lineup providers."""

from __future__ import annotations

from abc import ABC, abstractmethod

from bellhop.pipeline.lineup_loader import RawSdLineup


class LineupBackendError(RuntimeError):
  """Raised when a lineup backend fails auth, discovery, or retrieval."""


class LineupProvider(ABC):
  """Interface implemented by Schedules Direct lineup providers."""

  @abstractmethod
  async def fetch_raw_lineup(
    self,
    lineup_id: str,
    *,
    postal_code: str = "",
  ) -> RawSdLineup:
    """Retrieve the full raw lineup payload for `lineup_id`."""

"""Owner-thread state shared by graph navigation and repository refresh."""
from __future__ import annotations

from collections.abc import Callable

from src.core.history_count import HistoryCountCache


class SnapshotCoordinator:
    """Keep data freshness separate from repository binding and busy indicators."""

    def __init__(self) -> None:
        self.revision = 0
        self.counts = HistoryCountCache()
        self.loading = False
        self.page_requested = False
        self.after_refresh: Callable[[], None] | None = None
        self.pending_continue: Callable[[], None] | None = None

    def invalidate(self) -> None:
        self.revision += 1

    def reset(self) -> None:
        self.invalidate()
        self.counts = HistoryCountCache()
        self.finish()

    def begin(self) -> int:
        self.invalidate()
        self.loading = True
        return self.revision

    def finish(self) -> tuple[Callable[[], None] | None, Callable[[], None] | None, bool]:
        """Take continuations once, before signals can initiate another operation."""
        actions = self.after_refresh, self.pending_continue, self.page_requested
        self.after_refresh = self.pending_continue = None
        self.page_requested = self.loading = False
        return actions

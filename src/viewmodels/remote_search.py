"""Search the pinned history of one SSH tab without a command per result."""
from __future__ import annotations

from PySide6.QtCore import QObject, Signal

from src.utils.latest_worker import LatestWorker
from src.viewmodels.remote_repository_viewmodel import RemoteRepositoryViewModel, RemoteSnapshot


def _matches(snapshot: RemoteSnapshot, text: str) -> list[str]:
    needle = text.casefold()
    matches = []
    for row in snapshot.rows:
        if row.get("kind") != "commit" or not row.get("sha"):
            continue
        commit = snapshot.manager.cached_commit(row["sha"])
        if commit and any(needle in field.casefold() for field in (
            commit.sha, commit.message, commit.author_name, commit.author_email,
        )):
            matches.append(commit.sha)
    return matches


class RemoteSearchViewModel(QObject):
    """Reuse graph pagination. Never change selection after a new query or navigation."""

    changed = Signal()

    def __init__(self, session: RemoteRepositoryViewModel) -> None:
        super().__init__(session)
        self._session = session
        self._worker = LatestWorker(self)
        self._worker.finished.connect(self._results)
        self._worker.failed.connect(self._failed)
        self._after: int | None = None
        self._paging = False
        self.query = ""
        self.matches: list[str] = []
        self.failed = False
        session.snapshot_changed.connect(self._refresh)
        session.selection_changed.connect(self._selection)
        session.error_occurred.connect(self._paging_failed)

    @property
    def available(self) -> bool:
        vm = self._session
        return bool(vm.snapshot and not vm.offline and not vm.writing and not vm.can_resolve)

    @property
    def busy(self) -> bool:
        return self._worker.busy or self._paging

    @property
    def position(self) -> int:
        vm = self._session
        sha = vm.pending_sha or (vm.commit.sha if vm.commit else None)
        return self.matches.index(sha) + 1 if sha and sha in self.matches else 0

    def clear(self) -> None:
        self._worker.invalidate()
        self._after = None
        self._paging = self.failed = False
        self.matches = []
        self.query = ""
        self.changed.emit()

    def search(self, text: str) -> None:
        self.clear()
        if self.available and text.strip():
            self.query = text.strip()
            self._after = 0
            self._scan()

    def _refresh(self) -> None:
        if not self._session.snapshot:
            self.clear()
        elif self.query:
            self._paging = False
            self._scan()

    def _scan(self) -> None:
        snapshot, query = self._session.snapshot, self.query
        self.failed = False
        self._worker.submit((id(snapshot), query), lambda: _matches(snapshot, query))
        self.changed.emit()

    def _selection(self) -> None:
        self._after = None
        if self.query:
            self.changed.emit()

    def _failed(self, key, error) -> None:
        self._after = None
        self.failed = True
        self.changed.emit()

    def _paging_failed(self) -> None:
        if self._paging:
            self._paging = False
            self._after = None
            self.changed.emit()

    def _results(self, key, matches: list[str]) -> None:
        start, self._after = self._after, None
        self.matches = matches
        if start is not None and start < len(matches):
            self._reveal(matches[start])
        self.changed.emit()

    def _reveal(self, sha: str) -> None:
        if self.available:
            graph = self._session.graph
            graph.select_commit(sha)
            graph.scroll_to_commit(sha)

    def navigate(self, step: int) -> None:
        if self.matches and not self.busy:
            position = self.position
            index = position - 1 + step if position else (0 if step > 0 else -1)
            self._reveal(self.matches[index % len(self.matches)])

    def more(self) -> None:
        vm = self._session
        if self.available and self.query and vm.graph.truncated_count and not (
            vm.busy or self.busy
        ):
            self._after = len(self.matches)
            vm.graph.load_more_commits()
            self._paging = vm.busy
            if not self._paging:
                self._after = None
            self.changed.emit()

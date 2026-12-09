"""Pinned file history and revision previews; widgets only consume this state."""
from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QObject, Signal

from src.core.blame import BlameResult, read_blame
from src.core.file_history import (
    FileRevision,
    FileRevisionPreview,
    read_file_history,
    read_file_revision,
)
from src.utils.config import normalize_config
from src.utils.latest_worker import LatestWorker


class FileHistoryViewModel(QObject):
    state_changed = Signal()
    revisions_changed = Signal()
    preview_changed = Signal()
    blame_changed = Signal()
    error_occurred = Signal(str)
    commit_requested = Signal(str)

    def __init__(self, parent=None, *, config=None, async_enabled=False):
        super().__init__(parent)
        config = normalize_config(config or {})
        self._async_enabled = async_enabled
        self._page_size = config.get("file_history_page_size", 100)
        self._max_bytes = config.get("file_history_max_bytes", 2 * 1024 * 1024)
        self._max_lines = config.get("blame_max_lines", 20000)
        self.navigation_busy = False
        self._loaders: dict[str, LatestWorker] = {}
        for kind in ("history", "preview", "blame"):
            loader = LatestWorker(self)
            loader.finished.connect(self._loaded)
            loader.failed.connect(self._failed)
            self._loaders[kind] = loader
        self.reset()

    def reset(self) -> None:
        for loader in self._loaders.values():
            loader.invalidate()
        self.repo_path: str | None = None
        self.path = ""
        self.anchor = ""
        self.revisions: tuple[FileRevision, ...] = ()
        self.next_offset: int | None = None
        self.selected_index = -1
        self.preview: FileRevisionPreview | None = None
        self.blame: BlameResult | None = None
        self.blame_visible = False
        for kind in self._loaders:
            setattr(self, f"{kind}_busy", False)
            setattr(self, f"{kind}_error", "")
        self.revisions_changed.emit()
        self.preview_changed.emit()
        self.blame_changed.emit()
        self.state_changed.emit()

    @property
    def selected_revision(self) -> FileRevision | None:
        return self.revisions[self.selected_index] if self.selected_index >= 0 else None

    def open_file(self, repo_path: str, path: str, revision: str = "HEAD") -> None:
        self.reset()
        self.repo_path, self.path, self.anchor = repo_path, path, revision
        self.next_offset = 0
        self.load_more()

    def _load(self, kind: str, key: tuple, work: Callable) -> None:
        setattr(self, f"{kind}_busy", True)
        setattr(self, f"{kind}_error", "")
        self.state_changed.emit()
        key = (kind, *key)
        if self._async_enabled:
            self._loaders[kind].submit(key, work)
        else:
            try:
                result = work()
            except Exception as exc:
                self._failed(key, exc)
            else:
                self._loaded(key, result)

    def load_more(self) -> None:
        if not self.repo_path or self.next_offset is None or self.history_busy:
            return
        repo, path, anchor, offset = self.repo_path, self.path, self.anchor, self.next_offset
        size = self._page_size
        self._load("history", (repo, path, anchor, offset), lambda: read_file_history(
            repo, path, anchor, offset=offset, limit=size,
        ))

    def select_revision(self, index: int) -> None:
        if not 0 <= index < len(self.revisions):
            return
        if index == self.selected_index and (self.preview_busy or self.preview is not None):
            return
        self.selected_index = index
        for kind in ("preview", "blame"):
            self._loaders[kind].invalidate()
            setattr(self, f"{kind}_busy", False)
            setattr(self, f"{kind}_error", "")
        self.preview = self.blame = None
        self.preview_changed.emit()
        self.blame_changed.emit()
        repo, row, size = self.repo_path, self.selected_revision, self._max_bytes
        self._load("preview", (repo, row.sha, row.path), lambda: read_file_revision(
            repo, row, max_bytes=size,
        ))

    def set_navigation_busy(self, busy: bool) -> None:
        self.navigation_busy = busy
        self.state_changed.emit()

    def set_blame_visible(self, visible: bool) -> None:
        self.blame_visible = visible
        if visible:
            self.load_blame()
        self.state_changed.emit()

    def load_blame(self) -> None:
        if (self.blame_busy or self.blame is not None or self.preview is None
                or not self.preview.can_blame):
            return
        repo, row = self.repo_path, self.selected_revision
        size, lines = self._max_bytes, self._max_lines
        self._load("blame", (repo, row.sha, row.path), lambda: read_blame(
            repo, row.sha, row.path, max_bytes=size, max_lines=lines,
        ))

    def retry(self) -> None:
        if self.history_error:
            self.load_more()
        elif self.preview_error:
            self.select_revision(self.selected_index)
        elif self.blame_error:
            self.load_blame()

    def show_selected_commit(self) -> None:
        if self.selected_revision is not None and not self.navigation_busy:
            self.commit_requested.emit(self.selected_revision.sha)

    def show_blame_commit(self, line: int) -> None:
        if self.blame is None or self.navigation_busy:
            return
        for hunk in self.blame.hunks:
            if hunk.start <= line < hunk.start + hunk.count:
                self.commit_requested.emit(hunk.sha)
                return

    def _loaded(self, key, result):
        kind = key[0]
        setattr(self, f"{kind}_busy", False)
        if kind == "history":
            self.anchor = result.anchor
            self.revisions += result.revisions
            self.next_offset = result.next_offset
            self.revisions_changed.emit()
            if self.selected_index < 0 and self.revisions:
                self.select_revision(0)
        elif kind == "preview":
            self.preview = result
            self.preview_changed.emit()
            if self.blame_visible:
                self.load_blame()
        else:
            self.blame = result
            self.blame_changed.emit()
        self.state_changed.emit()

    def _failed(self, key, error):
        kind = key[0]
        setattr(self, f"{kind}_busy", False)
        setattr(self, f"{kind}_error", str(error))
        self.state_changed.emit()
        self.error_occurred.emit(str(error))

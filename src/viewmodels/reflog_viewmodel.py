"""Local reflog pages and explicit recovery of one side of a recorded ref change."""
from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, Signal

from src.core.exceptions import GitError
from src.core.reflog import (
    ReflogCursor,
    ReflogEntry,
    ReflogPage,
    list_reflog_refs,
    read_reflog_page,
)
from src.core.repository import RepositoryManager
from src.utils.latest_worker import LatestWorker
from src.viewmodels.reflog_commands import RecoverBranchCommand

if TYPE_CHECKING:
    from src.viewmodels.main_viewmodel import MainViewModel


def _read(
    path: str, ref: str, cursor: ReflogCursor | None, limit: int, scan_refs: bool,
) -> tuple[tuple[str, ...] | None, ReflogPage | GitError]:
    """A read owns its handle, including during a tab switch or a cancelled request."""
    manager = RepositoryManager(path)
    try:
        refs = list_reflog_refs(manager) if scan_refs else None
        try:
            return refs, read_reflog_page(manager, ref, cursor=cursor, limit=limit)
        except GitError as exc:
            # A broken HEAD log must not hide a healthy branch log.
            return refs, exc.with_traceback(None)
    finally:
        manager.close()


class ReflogViewModel(QObject):
    state_changed = Signal()
    error_occurred = Signal(str)
    revealed = Signal()

    def __init__(
        self, main: MainViewModel, *, page_size: int = 100, async_enabled: bool = True,
    ) -> None:
        super().__init__(main)
        self._main = main
        self._async_enabled = async_enabled
        self._page_size = page_size
        self._loader = LatestWorker(self)
        self._loader.finished.connect(self._loaded)
        self._loader.failed.connect(self._failed)
        self._visible = False
        self._loading = False
        self._reveal_sha = ""
        self.mutating = False
        self.ref = "HEAD"
        self.refs: tuple[str, ...] = ()
        self.entries: tuple[ReflogEntry, ...] = ()
        self.selected: ReflogEntry | None = None
        self._cursor: ReflogCursor | None = None
        self.message = self.notice = self.error = ""
        self.error_occurred.connect(main.error_occurred)
        main.repository_changed.connect(self._reset)
        main.busy_changed.connect(self._update_actions)
        main.commit_panel_view_model().file_editor.state_changed.connect(self._update_actions)
        graph = main.graph_view_model()
        graph.commit_revealed.connect(self._on_revealed)
        graph.reveal_cancelled.connect(self._on_reveal_cancelled)
        graph.error_occurred.connect(self._on_reveal_error)

    @property
    def busy(self) -> bool:
        return self._loading or self._blocked

    @property
    def _blocked(self) -> bool:
        return self.mutating or bool(self._reveal_sha) or self._main.is_busy()

    @property
    def recovery_disabled_reason(self) -> str:
        manager = self._main.repository_manager()
        if not manager or not manager.is_open:
            return "Open a repository first."
        if manager.is_bare:
            return "Branch recovery requires a non-bare repository."
        if self._main.commit_panel_view_model().file_editor.active:
            return "Finish editing the file before recovering a branch."
        return ""

    @property
    def has_more(self) -> bool:
        return self._cursor is not None

    def _update_actions(self) -> None:
        if self._visible:
            self.state_changed.emit()

    def _reset(self, _path) -> None:
        self.mutating = False
        self.close()

    def close(self) -> None:
        self._visible = self._loading = False
        self._loader.invalidate()
        if self._reveal_sha:
            self._reveal_sha = ""
            self._main.graph_view_model().cancel_reveal()
        self.ref = "HEAD"
        self.refs = self.entries = ()
        self.selected = self._cursor = None
        self.message = self.notice = self.error = ""
        self.state_changed.emit()

    def open(self, ref: str = "HEAD") -> None:
        if self._blocked:
            return
        self._visible = True
        self.ref = ref
        self.refs = (ref,)
        self.refresh()

    def refresh(self) -> None:
        if self._visible and not self._blocked:
            self._load(scan_refs=True)

    def select_ref(self, ref: str) -> None:
        if self._blocked:
            return
        if ref == self.ref or ref not in self.refs:
            return
        self.ref = ref
        self._load()

    def select_entry(self, index: int) -> None:
        if not self.busy and 0 <= index < len(self.entries):
            entry = self.entries[index]
            if entry is not self.selected:
                self.selected = entry
                self.state_changed.emit()

    def load_more(self) -> None:
        if self.has_more and not self.busy:
            self._load(append=True)

    def _load(self, *, append: bool = False, scan_refs: bool = False) -> None:
        manager = self._main.repository_manager()
        if not manager or not manager.is_open:
            self.close()
            return
        self._loader.invalidate()
        self.error = ""
        if not append:
            self.message = self.notice = ""
            self.entries = ()
            self.selected = self._cursor = None
        key = (self.ref, self._cursor)
        read = partial(_read, manager.path, self.ref, self._cursor, self._page_size, scan_refs)
        self._loading = True
        if self._async_enabled:
            self._loader.submit(key, read)
            self.state_changed.emit()
            return
        try:
            result = read()
        except GitError as exc:
            self._failed(key, exc)
        else:
            self._loaded(key, result)

    def _loaded(self, _key, result) -> None:
        self._loading = False
        refs, page = result
        if refs is not None:
            self.refs = refs if self.ref in refs else (*refs, self.ref)
        if isinstance(page, GitError):
            self._failed(_key, page)
            return
        self.entries += page.entries
        self._cursor = page.next_cursor
        self.notice = page.notice
        if self.selected is None and self.entries:
            self.selected = self.entries[0]
        self.state_changed.emit()

    def _failed(self, _key, error) -> None:
        # A rotated log invalidates the cursor. Never splice unrelated pages.
        self._loading = False
        self._cursor = None
        self._report(str(error))

    def _report(self, message: str) -> None:
        self.error = message
        self.message = ""
        self.error_occurred.emit(message)
        self.state_changed.emit()

    def _can_use(self, entry: ReflogEntry, sha: str) -> bool:
        if not self._visible or self.busy:
            return False
        if entry is not self.selected or not entry or entry.ref != self.ref:
            self._report("The reflog selection changed. Select the entry again.")
            return False
        if not sha or not (
            (sha == entry.sha and entry.available)
            or (sha == entry.old_sha and entry.old_available)
        ):
            self._report("This commit is unavailable. Refresh the local reflog.")
            return False
        if self._main.commit_panel_view_model().file_editor.active:
            self._report("Finish editing the file before using this commit.")
            return False
        self.error = self.message = ""
        return True

    def reveal_commit(self, entry: ReflogEntry, sha: str) -> None:
        if self._can_use(entry, sha):
            self._reveal_sha = sha
            self._main.graph_view_model().reveal_commit(sha, include_head=True)

    def _on_reveal_cancelled(self) -> None:
        if self._reveal_sha:
            self._reveal_sha = ""
            self.state_changed.emit()

    def _on_revealed(self, sha: str) -> None:
        if self._reveal_sha and self._reveal_sha == sha:
            self._reveal_sha = ""
            self.state_changed.emit()
            self.revealed.emit()

    def _on_reveal_error(self, message: str) -> None:
        if self._reveal_sha:
            self._reveal_sha = ""
            self.error = message  # GraphViewModel already reported this to MainViewModel.
            self.state_changed.emit()

    def recover_branch(self, entry: ReflogEntry, sha: str, name: str) -> None:
        """Pin the exact object, never a selector whose meaning changes on the next commit."""
        if not self._can_use(entry, sha):
            return
        manager = self._main.repository_manager()
        if not manager or not manager.is_open:
            return
        if reason := self.recovery_disabled_reason:
            self._report(reason)
            return
        if not name.strip():
            self._report("Enter a new branch name.")
            return
        self._main.recover_reflog_branch(RecoverBranchCommand(manager, name, sha))

    def command_failed(self, message: str) -> None:
        self.mutating = False
        self._report(message)

    def command_finished(self, command: RecoverBranchCommand, *, undone: bool) -> None:
        self.mutating = False
        if not self._visible:
            return
        name, sha = command.branch_name, command.sha
        ref = f"refs/heads/{name}"
        # Undo or Redo may have started while an independent read was pending.
        # That result can contain a deleted ref or omit the newly created one.
        reload_refs = self._loading
        if undone:
            self.refs = tuple(r for r in self.refs if r != ref)
            if ref == self.ref:
                self.ref = "HEAD"
                reload_refs = True
            message = f"Removed recovery branch {name}."
        else:
            if ref not in self.refs:
                self.refs += (ref,)
            message = f"Created {name} at {sha[:12]}. HEAD is unchanged."
        self.error = ""
        if reload_refs:
            # The write has finished, but MainViewModel can still be busy
            # applying the result. Invalidate the old read before it can
            # append entries from a branch that Undo has just removed.
            self._load(scan_refs=True)
        self.message = message
        self.state_changed.emit()

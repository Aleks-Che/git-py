"""Worktree inventory, read-only previews and explicit checkout management."""
from __future__ import annotations

from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, Signal

from src.core.exceptions import GitError
from src.core.repository import RepositoryManager
from src.core.worktree_inventory import (
    WorktreeBranch,
    WorktreeFile,
    WorktreeInfo,
    WorktreeInventory,
    read_worktree_diff,
    read_worktree_files,
    read_worktree_inventory,
    validate_worktree,
)
from src.core.worktree_operations import common_worktree_lock
from src.core.worktree_status import WorktreeChanges
from src.utils.latest_worker import LatestWorker
from src.viewmodels.graph_viewmodel import WIP_SHA
from src.viewmodels.worktree_commands import (
    AddWorktreeCommand,
    LockWorktreeCommand,
    RemoveWorktreeCommand,
    UnlockWorktreeCommand,
    WorktreeCommand,
)

if TYPE_CHECKING:
    from src.viewmodels.main_viewmodel import MainViewModel


def _read(path, action, *args):
    manager = RepositoryManager(path)
    try:
        # Release Git handles before another tab can remove a checkout on Windows.
        with common_worktree_lock(manager):
            return action(manager, *args)
    finally:
        manager.close()


class WorktreeViewModel(QObject):
    state_changed = Signal()
    catalog_changed = Signal()
    opening_changed = Signal()
    opened = Signal()
    error_occurred = Signal(str)

    def __init__(self, main: MainViewModel, *, async_enabled: bool = True):
        super().__init__(main)
        self._main = main
        self._async_enabled = async_enabled
        self._expanded = self._visible = False
        self._catalog_pending = False
        self._open_paths: set[Path] = set()
        self._terminal_active = False
        self._preferred_path = ""
        self._loading = self.opening = self.mutating = False
        self.files_busy = self.patch_busy = False
        self.items: tuple[WorktreeInfo, ...] = ()
        self.branches: tuple[WorktreeBranch, ...] = ()
        self.selected: WorktreeInfo | None = None
        self.files: tuple[WorktreeFile, ...] = ()
        self.selected_file: WorktreeFile | None = None
        self.patch = self.error = self.message = ""
        self._catalog = LatestWorker(self)
        self._preview = LatestWorker(self)
        self._open = LatestWorker(self)
        for worker in (self._catalog, self._preview, self._open):
            worker.finished.connect(self._receive)
            worker.failed.connect(self._failed)
        main.repository_changed.connect(self._reset)
        main.busy_changed.connect(self._busy_changed)
        self.error_occurred.connect(main.error_occurred)

    def _busy_changed(self, busy: bool) -> None:
        self.state_changed.emit()
        if not busy and self._catalog_pending:
            self.refresh_catalog()

    @property
    def free_branches(self) -> tuple[WorktreeBranch, ...]:
        return tuple(branch for branch in self.branches if branch.path is None)

    @property
    def busy(self) -> bool:
        return self._loading or self.opening or self.mutating or self._main.is_busy()

    def _reset(self, _path) -> None:
        self.close()
        self.items = self.branches = ()
        self.mutating = False
        self.catalog_changed.emit()
        self.refresh_catalog()

    def close(self) -> None:
        self._visible = self._loading = False
        self._catalog_pending = False
        if self.opening:
            self.opening = False
            self.opening_changed.emit()
        self._catalog.invalidate()
        self._open.invalidate()
        self._clear_preview()
        self.selected = None
        self._preferred_path = self.message = self.error = ""

    def _clear_preview(self) -> None:
        self._preview.invalidate()
        self.files_busy = self.patch_busy = False
        self.files = ()
        self.selected_file = None
        self.patch = ""

    def set_expanded(self, expanded: bool) -> None:
        if self._expanded != expanded:
            self._expanded = expanded
            self.refresh_catalog()

    def refresh_catalog(self) -> None:
        if not self._expanded or self._visible:
            return
        self._catalog_pending = self._main.is_busy()
        if not self.busy:
            self._load()

    def refresh(self, path: str = "") -> None:
        if self.mutating or self.opening:
            return
        self._visible = True
        self.error = self.message = ""
        self._load(path)

    def _load(self, path: str = "") -> None:
        manager = self._main.repository_manager()
        if manager is None or not manager.is_open or manager.is_bare:
            return
        self._preferred_path = path or (self.selected.path if self.selected else "")
        self._clear_preview()
        self._catalog.invalidate()
        self._loading = True
        self._request(self._catalog, "catalog", read_worktree_inventory)

    def _request(self, worker, kind, action, *args) -> None:
        manager = self._main.repository_manager()
        if not manager:
            return
        work = partial(_read, manager.path, action, *args)
        key = (kind, *args)
        if self._async_enabled:
            worker.submit(key, work)
            self.state_changed.emit()
            return
        try:
            result = work()
        except GitError as exc:
            self._failed(key, exc)
        else:
            self._receive(key, result)

    def _failed(self, key, exc) -> None:
        if key[0] == "catalog":
            self._loading = False
            self.items = self.branches = ()
            self.selected = None
            self.catalog_changed.emit()
        elif key[0] == "open":
            self.opening = False
            self.opening_changed.emit()
        else:
            self.files_busy = self.patch_busy = False
        self._report(str(exc))

    def _report(self, message: str) -> None:
        self.error = message
        self.error_occurred.emit(message)
        self.state_changed.emit()

    def _receive(self, key, result) -> None:
        if key[0] == "catalog":
            self._apply_inventory(result)
            return
        if key[0] == "open":
            self.opening = False
            self.opening_changed.emit()
            editor = self._main.commit_panel_view_model().file_editor
            if not self._main.is_busy() and editor.finish_editing():
                self.opened.emit()
                self._main.open_worktree_requested.emit(key[1].path)
        elif key[0] == "files":
            self.files_busy = False
            self.files = result
            if self.files:
                self.select_file(self.files[0].path, self.files[0].staged)
                return
        else:
            self.patch_busy = False
            self.patch = result
        self.state_changed.emit()

    def _apply_inventory(self, inventory: WorktreeInventory) -> None:
        self._loading = False
        self.selected = None
        self.items = inventory.worktrees
        self.branches = inventory.branches
        self.catalog_changed.emit()
        if self._visible:
            index = next((i for i, row in enumerate(self.items)
                          if Path(row.path) == Path(self._preferred_path)), None)
            if index is None:
                index = next((i for i, row in enumerate(self.items) if row.is_current), 0)
            self.select_worktree(index)
        else:
            self.state_changed.emit()

    def select_worktree(self, index: int) -> None:
        if self._loading or self.mutating or not 0 <= index < len(self.items):
            return
        if self.selected is not None:
            self.message = ""
        self._clear_preview()
        self.selected = item = self.items[index]
        self.error = ""
        if item.available and item.dirty:
            self.files_busy = True
            self._request(self._preview, "files", read_worktree_files, item)
        else:
            self.state_changed.emit()

    def select_file(self, path: str, staged: bool) -> None:
        file = next((f for f in self.files if (f.path, f.staged) == (path, staged)), None)
        if file is None or self.mutating:
            return
        self.selected_file = file
        self.patch = self.error = ""
        self.patch_busy = True
        self._request(self._preview, "diff", read_worktree_diff, self.selected, file)

    def focus(self, path: str) -> None:
        item = next((row for row in self.items if Path(row.path) == Path(path)), None)
        if not item or not item.available or self._main.is_busy():
            return
        graph = self._main.graph_view_model()
        sibling = next((w for w in graph.other_worktrees() if Path(w.path) == Path(path)), None)
        node = sibling.node_id if sibling else WIP_SHA if item.is_current and item.dirty else None
        if node:
            self._main.set_selected_commit(node)
            graph.scroll_to_commit(node)
        elif item.sha:
            graph.reveal_commit(item.sha, from_search=True)

    def set_open_paths(self, paths: list[str]) -> None:
        # RepoTabViewModel already resolves aliases on insertion and restore.
        self._open_paths = {Path(p) for p in paths}
        self.catalog_changed.emit()
        self.state_changed.emit()

    def set_terminal_active(self, active: bool) -> None:
        self._terminal_active = active
        self.state_changed.emit()

    def is_open(self, item: WorktreeInfo | WorktreeChanges) -> bool:
        return Path(item.path) in self._open_paths

    def _in_use(self, path: str) -> str:
        if any(tab.is_relative_to(Path(path)) for tab in self._open_paths):
            return "Close the repository tab before removing this worktree."
        if self._terminal_active:
            return "Exit the embedded shell before removal. It may be using this folder."
        return ""

    def disabled_reason(self, action: str, item: WorktreeInfo | None = None) -> str:
        if self.busy:
            return "Wait for the current operation to finish."
        if action == "add":
            return "" if self.items else "Open a repository first."
        item = item or self.selected
        if not item or not any(row is item for row in self.items):
            return "Select a worktree from the current list."
        if not item.available:
            return item.error or "This worktree is missing or unavailable."
        if action == "open":
            return "Already in this worktree." if item.is_current else ""
        if item.is_main:
            return "The primary worktree cannot be removed or locked."
        if action == "unlock":
            return "" if item.locked else "This worktree is already unlocked."
        if item.locked:
            return "This worktree is locked. " + item.lock_reason
        if action == "lock":
            return ""
        if item.is_current:
            return "Cannot remove the current worktree."
        if item.operation:
            return f"An operation is in progress ({item.operation})."
        if item.ignored:
            return "This worktree contains ignored files."
        if not item.clean or not item.sha:
            return "Only clean worktrees with a commit can be removed."
        return self._in_use(item.path)

    def open_worktree(self, item: WorktreeChanges | None = None) -> None:
        if item is None:
            if reason := self.disabled_reason("open"):
                self._report(reason)
                return
            item = self.selected
        if item is not None and not self._main.is_busy():
            self.opening = True
            self.opening_changed.emit()
            self._request(self._open, "open", validate_worktree, item)

    def add_worktree(self, path: str, branch: str | None, sha: str) -> None:
        self._run("add", AddWorktreeCommand, path, branch, sha.lower())

    def create_branch(self, name: str, sha: str) -> bool:
        if self.disabled_reason("add"):
            return False
        if (not name or name.startswith("-") or name in ("HEAD", "@")
                or any(row.name == name for row in self.branches)
                or any(item.branch == name for item in self.items)):
            self._report("Choose a new, unused local branch name.")
            return False
        sha = sha.lower()
        manager = self._main.repository_manager()
        if len(sha) != (64 if manager.cli else 40) or set(sha) - set("0123456789abcdef"):
            self._report("Enter a full commit ID for this repository.")
            return False
        self.error = ""
        if not self._main.create_worktree_branch(name, sha):
            return False
        self.branches += (WorktreeBranch(name, sha),)
        self.message = f"Created branch {name}."
        self.state_changed.emit()
        return True

    def remove_worktree(self, item: WorktreeInfo) -> None:
        self._run("remove", RemoveWorktreeCommand, item)

    def lock_worktree(self, item: WorktreeInfo, reason: str = "") -> None:
        self._run("lock", LockWorktreeCommand, item, reason)

    def unlock_worktree(self, item: WorktreeInfo) -> None:
        self._run("unlock", UnlockWorktreeCommand, item)

    def _run(self, action: str, command_type: type[WorktreeCommand], *args) -> None:
        item = args[0] if action != "add" else None
        if reason := self.disabled_reason(action, item):
            self._report(reason)
            return
        manager = self._main.repository_manager()
        if not manager:
            return
        self._clear_preview()
        self.mutating = True
        self.error = self.message = ""
        self.state_changed.emit()
        self._main.execute_worktree_command(command_type(manager, *args))

    def allow_history(self, command: WorktreeCommand, action: str) -> bool:
        if command.removes_path(action) and (reason := self._in_use(command.path)):
            self._report(reason)
            return False
        return True

    def command_finished(self, command: WorktreeCommand, error: str = "") -> None:
        self.mutating = False
        if error:
            self.error = error
            self.state_changed.emit()
        elif self._visible:
            self.message = (
                "Worktree added. Choose Open in tab to continue."
                if isinstance(command, AddWorktreeCommand) else command.name
            )
            self._load(command.path)
        elif self._expanded:
            # An Undo can overtake a sidebar scan started before the mutation.
            self._load()

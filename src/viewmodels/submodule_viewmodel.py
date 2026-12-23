"""Submodule inventory and explicit navigation or changes from a reviewed snapshot."""
from __future__ import annotations

from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, Signal

from src.core.exceptions import GitError
from src.core.repository import RepositoryManager
from src.core.submodules import SubmoduleInfo, read_submodules, validate_submodule
from src.utils.latest_worker import LatestWorker
from src.viewmodels.submodule_commands import InitSubmoduleCommand, UpdateSubmoduleCommand

if TYPE_CHECKING:
    from src.viewmodels.main_viewmodel import MainViewModel

_SELECTION_GONE = "The selected submodule is no longer listed. Select another path."


def _read(root: str, action: str, item: SubmoduleInfo | None, path: str):
    """Keep live Git handles on the worker, including for tab navigation."""
    repo = RepositoryManager(root)
    try:
        if action == "list":
            return read_submodules(repo)
        if item is not None:
            current = validate_submodule(repo, item)
        else:
            current = next((row for row in read_submodules(repo) if row.path == path), None)
        if current is None or not current.can_open:
            raise GitError("Open Submodules and check out this submodule first.")
        return current.child_path
    finally:
        repo.close()


class SubmoduleViewModel(QObject):
    state_changed = Signal()
    catalog_changed = Signal()
    error_occurred = Signal(str)
    opened = Signal(str)
    compared = Signal(str, str, str)

    def __init__(self, main: MainViewModel, *, async_enabled: bool = True):
        super().__init__(main)
        self._main = main
        self._async_enabled = async_enabled
        self._loader = LatestWorker(self)
        self._loader.finished.connect(self._loaded)
        self._loader.failed.connect(self._failed)
        self._open_paths: set[Path] = set()
        self._expanded = self._pending = False
        self._preferred_path = ""
        self.items: tuple[SubmoduleInfo, ...] = ()
        self.selected: SubmoduleInfo | None = None
        self.active = self.loading = self.mutating = False
        self.error = ""
        self.error_occurred.connect(main.error_occurred)
        main.repository_changed.connect(self._reset)
        main.busy_changed.connect(self._busy_changed)
        main.conflict_state_changed.connect(self._availability_changed)
        main.command_processor().stack_changed.connect(self._availability_changed)
        main.commit_panel_view_model().file_editor.state_changed.connect(self._availability_changed)

    @property
    def busy(self) -> bool:
        return self.loading or self.mutating or self._main.is_busy()

    @property
    def available(self) -> bool:
        manager = self._main.repository_manager()
        return bool(manager and manager.is_open and not manager.is_bare)

    @property
    def blocked_reason(self) -> str:
        if not self.available:
            return "Open a local working copy first."
        if self._main.conflict_state() or self._main.command_processor().sequence_active:
            return "Finish the current Git operation before changing submodules."
        if self._main.commit_panel_view_model().file_editor.active:
            return "Finish editing the file before changing submodules."
        return ""

    @property
    def open_disabled_reason(self) -> str:
        if not self.selected:
            return "Select a submodule."
        if not self.selected.can_open:
            return self.selected.issue or "Check out this submodule first."
        return ""

    def _mutation_reason(self, *, update: bool) -> str:
        item = self.selected
        if not item:
            return "Select a submodule."
        if item.conflict:
            return "Resolve the gitlink conflict with Git before updating."
        if self.blocked_reason:
            return self.blocked_reason
        if item.issue:
            return item.issue
        if item.url_changed:
            return "The submodule URLs differ. Review and synchronize them outside Git-Py."
        if not item.index_sha:
            return "No gitlink in the parent index."
        if not item.enabled or item.operation or not item.url or not item.name:
            return item.status
        if item.dirty or item.ignored:
            return "Preserve local and ignored files before changing the checkout."
        if update:
            if not item.initialized:
                return "Initialize the submodule first."
            if not item.can_update:
                return "The checkout already matches the index."
        elif not item.can_init:
            return "The submodule is already initialized."
        return ""

    @property
    def init_disabled_reason(self) -> str:
        return self._mutation_reason(update=False)

    @property
    def update_disabled_reason(self) -> str:
        return self._mutation_reason(update=True)

    @property
    def can_open(self) -> bool:
        return self.active and not self.busy and not self.open_disabled_reason

    @property
    def can_init(self) -> bool:
        return self.active and not self.busy and not self.init_disabled_reason

    @property
    def can_update(self) -> bool:
        return self.active and not self.busy and not self.update_disabled_reason

    @property
    def pairs(self) -> tuple[tuple[str, str, str], ...]:
        item = self.selected
        if not item:
            return ()
        if item.conflict:
            choices = (
                ("Ours → Theirs", item.ours_sha, item.theirs_sha),
                ("Base → Ours", item.base_sha, item.ours_sha),
                ("Base → Theirs", item.base_sha, item.theirs_sha),
            )
        else:
            choices = (
                ("HEAD → Index", item.head_sha, item.index_sha),
                ("Index → Checkout", item.index_sha, item.child_sha),
                ("HEAD → Checkout", item.head_sha, item.child_sha),
            )
        unique = {}
        for label, left, right in choices:
            if left and right and left != right:
                unique.setdefault((left, right), label)
        return tuple((label, left, right) for (left, right), label in unique.items())

    def compare_reason(self, left: str, right: str) -> str:
        if self.open_disabled_reason:
            return self.open_disabled_reason
        if not any((a, b) == (left, right) for _, a, b in self.pairs):
            return "Choose two different gitlink commits."
        if any(sha in self.selected.missing_shas for sha in (left, right)):
            return "A commit is missing in the child repository. Comparison does not fetch it."
        return ""

    @property
    def compare_disabled_reason(self) -> str:
        return self.compare_reason(*self.pairs[0][1:]) if self.pairs else "No differing commits."

    @property
    def can_compare(self) -> bool:
        return self.active and not self.busy and any(
            not self.compare_reason(a, b) for _, a, b in self.pairs
        )

    def _availability_changed(self) -> None:
        if self.active:
            self.state_changed.emit()

    def set_open_paths(self, paths: list[str]) -> None:
        self._open_paths = {Path(p) for p in paths}
        self._availability_changed()

    def is_open(self, item: SubmoduleInfo) -> bool:
        return bool(item.child_path and Path(item.child_path) in self._open_paths)

    def _reset(self) -> None:
        self.close()
        self.mutating = False
        self.items = ()
        self.catalog_changed.emit()
        self.refresh_catalog()

    def _busy_changed(self, busy: bool) -> None:
        self._availability_changed()
        if not busy and not self.mutating and self._pending:
            self._load_catalog()

    def set_expanded(self, expanded: bool) -> None:
        if expanded != self._expanded:
            self._expanded = expanded
            self.refresh_catalog()

    def refresh_catalog(self) -> None:
        if self._expanded and not self.active:
            self._load_catalog()

    def open(self, path: str = "") -> None:
        if self.mutating:
            return
        self.active = True
        self._preferred_path = path or (self.selected.path if self.selected else "")
        self.refresh()

    def close(self) -> None:
        self._loader.invalidate()
        self.active = self.loading = self._pending = False
        self.selected = None
        self._preferred_path = self.error = ""
        self.state_changed.emit()

    def dismiss(self) -> None:
        """Closing the dialog must leave the expanded sidebar up to date."""
        if self.active:
            self.close()
            self.refresh_catalog()

    def refresh(self) -> None:
        if self.active and not self.mutating:
            self.error = ""
            self._load_catalog()

    def _load_catalog(self) -> None:
        if not self.available:
            return
        # A graph refresh must not cancel an in-flight navigation or comparison.
        self._pending = self.busy
        if not self._pending:
            self._request("list")

    def _request(
        self, action: str, item: SubmoduleInfo | None = None, path: str = "",
        left: str = "", right: str = "",
    ) -> None:
        root = self._main.repository_manager().path
        self._loader.invalidate()
        self.loading = True
        key = (action, left, right)
        read = partial(_read, root, action, item, path)
        self.state_changed.emit()
        if self._async_enabled:
            self._loader.submit(key, read)
            return
        try:
            result = read()
        except GitError as exc:
            self._failed(key, exc)
        else:
            self._loaded(key, result)

    def _loaded(self, key, result) -> None:
        action, left, right = key
        self.loading = False
        if action == "list":
            self.items = result
            preferred = next((row for row in result if row.path == self._preferred_path), None)
            if self._preferred_path and not preferred and self.active:
                self.selected = None
                self.error = _SELECTION_GONE
            else:
                self.selected = preferred or (result[0] if result else None)
                self._preferred_path = self.selected.path if self.selected else ""
                if self.error == _SELECTION_GONE:
                    self.error = ""
            self.catalog_changed.emit()
        elif self._main.is_busy():
            self._report("Another operation is in progress. Try again after it completes.")
            return
        elif action == "open":
            self.opened.emit(result)
        else:
            self.compared.emit(result, left, right)
        self.state_changed.emit()
        if self._pending:
            self._load_catalog()

    def _failed(self, key, error: Exception) -> None:
        self.loading = False
        if key[0] == "list":
            self.items = ()
            self.selected = None
            self.catalog_changed.emit()
        self._report(str(error))
        if self._pending:
            self._load_catalog()

    def _report(self, message: str) -> None:
        self.error = message
        self.error_occurred.emit(message)
        self.state_changed.emit()

    def select_submodule(self, index: int) -> None:
        if self.busy or not 0 <= index < len(self.items):
            return
        self.selected = self.items[index]
        self._preferred_path = self.selected.path
        self.error = ""
        self.state_changed.emit()

    def _reviewed(self, item: SubmoduleInfo) -> bool:
        if not self.active or self.busy:
            return False
        if item is not self.selected or not item:
            self._report("The submodule selection changed. Review it again.")
            return False
        self.error = ""
        return True

    def open_submodule(self, item: SubmoduleInfo) -> None:
        if self._reviewed(item) and self.can_open:
            self._request("open", item)

    def compare_submodule(self, item: SubmoduleInfo, left: str, right: str) -> None:
        if not self._reviewed(item):
            return
        if reason := self.compare_reason(left, right):
            self._report(reason)
            return
        self._request("compare", item, item.path, left, right)

    def compare_gitlink(self, path: str, left: str, right: str) -> None:
        """A historical F02 selection can differ from all three current tips."""
        if self.available and not self.busy:
            self.error = ""
            self._request("compare", None, path, left, right)

    def init_submodule(self, item: SubmoduleInfo) -> bool:
        if not self._reviewed(item) or not self.can_init:
            return False
        return self._main.run_submodule_command(
            InitSubmoduleCommand(self._main.repository_manager(), item),
        )

    def update_submodule(self, item: SubmoduleInfo) -> bool:
        if not self._reviewed(item) or not self.can_update:
            return False
        return self._main.run_submodule_command(
            UpdateSubmoduleCommand(self._main.repository_manager(), item),
        )

    def command_finished(self, error: str = "") -> None:
        self.mutating = False
        if error:
            self._report(error)
        else:
            self.error = ""
        if self.active or self._expanded:
            self._load_catalog()
        self.state_changed.emit()

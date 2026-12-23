"""Preview local patches and submit only the complete, reviewed bytes to MainViewModel."""
from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, Signal

from src.core.exceptions import GitError
from src.core.patch_apply import PatchCheck, check_patch
from src.core.patch_series import SeriesPlan, check_patch_series
from src.core.patches import PatchFileExistsError, export_patch, read_patch_file, save_patch_file
from src.core.repository import RepositoryManager
from src.utils.latest_worker import LatestWorker

if TYPE_CHECKING:
    from src.viewmodels.main_viewmodel import MainViewModel


@dataclass(frozen=True)
class PatchPreview:
    source: str
    data: bytes
    text: str
    truncated: bool
    path: str = ""
    check: PatchCheck | SeriesPlan | None = None
    error: str = ""


def _preview_text(data: bytes) -> tuple[str, bool]:
    """Keep long lines and binary payloads out of Qt's layout and diff alignment."""
    prefix = data[:256 * 1024]
    try:
        text = prefix.decode("utf-8")
        truncated = len(prefix) < len(data)
    except UnicodeDecodeError:
        text = prefix.decode("utf-8", errors="replace")
        truncated = True
    lines = text.splitlines()
    truncated |= len(lines) > 4_000
    lines = lines[:4_000]
    for index, line in enumerate(lines):
        if len(line) > 3_900:
            lines[index] = line[:3_900] + "…"
            truncated = True
    return "\n".join(lines), truncated


def _read(
    root: str, source: str, first: str, last: str, path: str, target: str,
) -> PatchPreview:
    repo = RepositoryManager(root)
    try:
        if source not in ("import", "am"):
            data = export_patch(repo, source, first, last)
            return PatchPreview(source, data, *_preview_text(data))

        data = read_patch_file(path)
        text, truncated = _preview_text(data)
        try:
            if source == "am":
                check = check_patch_series(repo, data)
            else:
                check = check_patch(repo, data, target)
        except GitError as exc:
            # Even a failed check leaves the full patch available for inspection.
            return PatchPreview(source, data, text, truncated, path, error=str(exc))
        return PatchPreview(source, data, text, truncated, path, check)
    finally:
        repo.close()


def _verify(preview: PatchPreview) -> None:
    if read_patch_file(preview.path) != preview.data:
        raise GitError("The patch file changed after preview. Check it again before applying.")


def _write(root: str, path: str, data: bytes, version: tuple | None) -> None:
    repo = RepositoryManager(root)
    try:
        save_patch_file(repo, path, data, overwrite=version is not None, expected_version=version)
    finally:
        repo.close()


class PatchViewModel(QObject):
    """Asynchronous, replaceable reads and a single non-cancellable save."""

    state_changed = Signal()
    submitted = Signal()
    replacement_requested = Signal(str, object, object)
    error_occurred = Signal(str)

    def __init__(self, main: MainViewModel, *, async_enabled: bool = True):
        super().__init__(main)
        self._main = main
        self._async_enabled = async_enabled
        self._loader = LatestWorker(self)
        self._loader.finished.connect(self._loaded)
        self._loader.failed.connect(self._failed)
        self._writer = LatestWorker(self)
        self._writer.finished.connect(self._saved)
        self._writer.failed.connect(self._save_failed)
        self._visible = self._submitted = False
        self.loading = self.verifying = self.saving = False
        self.source = "staged"
        self.target = "worktree"
        self.first_sha = self.last_sha = self.path = ""
        self.error = self.message = ""
        self.preview: PatchPreview | None = None
        self.error_occurred.connect(main.error_occurred)
        main.repository_changed.connect(self.close)
        main.busy_changed.connect(self._availability_changed)
        main.conflict_state_changed.connect(self._availability_changed)
        main.commit_panel_view_model().file_editor.state_changed.connect(self._availability_changed)

    def _availability_changed(self) -> None:
        if self._visible:
            self.state_changed.emit()

    @property
    def active(self) -> bool:
        return self._visible

    @property
    def importing(self) -> bool:
        return self.source in ("import", "am")

    @property
    def busy(self) -> bool:
        return (
            self.loading or self.saving or self.verifying or self._submitted or self._main.is_busy()
        )

    @property
    def blocked_reason(self) -> str:
        manager = self._main.repository_manager()
        if manager is None or not manager.is_open:
            return "Open a repository first."
        if self.importing or self.source in ("staged", "unstaged"):
            if manager.is_bare:
                return "This action requires a working folder."
            if self._main.conflict_state():
                return "Finish or abort the current Git operation, then refresh."
            if self._main.commit_panel_view_model().file_editor.active:
                return "Finish editing the file, then refresh."
        return ""

    @property
    def can_refresh(self) -> bool:
        if not self._visible or self.busy or self.blocked_reason:
            return False
        if self.importing:
            return bool(self.path)
        return self.source != "compare" or bool(self.last_sha)

    @property
    def can_apply(self) -> bool:
        return (
            self.can_refresh and self.importing and self.preview is not None
            and self.preview.check is not None
        )

    @property
    def can_save(self) -> bool:
        return self.can_refresh and not self.importing and self.preview is not None

    def _clear(self) -> None:
        self._loader.invalidate()
        self.loading = self.verifying = self._submitted = False
        self.preview = None
        self.error = self.message = ""

    def close(self) -> None:
        self._visible = False
        self._clear()
        self.state_changed.emit()

    def open(
        self, source: str = "staged", first_sha: str = "", last_sha: str = "",
        *, path: str = "", target: str = "worktree", refresh: bool = True,
    ) -> None:
        """Editing any input invalidates the old preview, even before pressing Return."""
        if self.saving or self._submitted:
            return
        self._visible = True
        self._clear()
        self.source, self.first_sha, self.last_sha = source, first_sha, last_sha
        self.path, self.target = path, target
        if refresh:
            self.refresh()
        else:
            self.state_changed.emit()

    def refresh(self) -> None:
        if not self.can_refresh:
            self.state_changed.emit()
            return
        self._clear()
        self.loading = True
        read = partial(
            _read, self._main.repository_manager().path, self.source, self.first_sha,
            self.last_sha, self.path, self.target,
        )
        self._run(self._loader, "preview", read)

    def _run(self, worker: LatestWorker, key, work) -> None:
        if self._async_enabled:
            worker.submit(key, work)
            self.state_changed.emit()
            return
        try:
            result = work()
        except GitError as exc:
            worker.failed.emit(key, exc)
        else:
            worker.finished.emit(key, result)

    def _failure(self, error: str) -> None:
        self.message = ""
        self.error = error
        self.error_occurred.emit(error)
        self.state_changed.emit()

    def _failed(self, _key, exc: Exception) -> None:
        self._clear()
        self._failure(str(exc))

    def _loaded(self, key, result) -> None:
        if key == "verify":
            self.verifying = False
            self._apply()
            return
        self.loading = False
        self.preview = result
        if result.error:
            self._failure(result.error)
        else:
            self.state_changed.emit()

    def _current(self, confirmed: PatchPreview) -> bool:
        # A modal file chooser or confirmation may have spun a nested event loop.
        if not self._visible or self.busy:
            return False
        if confirmed is not self.preview:
            self._failure("The preview changed. Review the current patch again.")
            return False
        return True

    def save(self, path: str, confirmed: PatchPreview, *, version: tuple | None = None) -> None:
        if not self._current(confirmed) or not self.can_save or not path:
            return
        self.error = self.message = ""
        self.saving = True
        write = partial(_write, self._main.repository_manager().path, path, confirmed.data, version)
        self._run(self._writer, path, write)

    def _saved(self, path: str, _result) -> None:
        self.saving = False
        if self._visible:
            self.message = f"Saved {path}"
        self.state_changed.emit()

    def _save_failed(self, path: str, exc: Exception) -> None:
        self.saving = False
        if isinstance(exc, PatchFileExistsError) and self._visible:
            self.replacement_requested.emit(path, self.preview, exc.version)
            self.state_changed.emit()
        else:
            self._failure(f"Could not save {path}. {exc}")

    def submit(self, confirmed: PatchPreview) -> None:
        if not self._current(confirmed) or not self.can_apply:
            return
        self.error = self.message = ""
        self.verifying = True
        self._run(self._loader, "verify", partial(_verify, confirmed))

    def _apply(self) -> None:
        # Core checks the Git state again inside the command's mutation guard.
        if not self.can_apply:
            self.state_changed.emit()
            return
        preview = self.preview
        self._submitted = True
        if self.source == "am":
            accepted = self._main.start_patch_series(preview.data, preview.check)
        else:
            accepted = self._main.apply_patch(preview.data, preview.check)
        if accepted:
            self.submitted.emit()
        else:
            self._submitted = False
            self._failure("The operation did not start. Check the repository and try again.")

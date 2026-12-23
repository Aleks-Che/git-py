"""Read-only comparison of two pinned commit trees and one selected patch."""
from __future__ import annotations

import re
from collections.abc import Callable
from functools import partial

from PySide6.QtCore import QObject, Signal

from src.core.revision_diff import (
    FileOccurrence,
    RevisionComparison,
    RevisionFile,
    RevisionPair,
    TouchedPath,
    branch_tips,
    compare_revisions,
    compare_root,
    compare_series,
    gitlink_commits,
    merge_base,
    revision_patch,
)
from src.utils.image_preview import ImageDiff, is_image_path
from src.utils.latest_worker import LatestWorker
from src.viewmodels.image_diff_viewmodel import load_revision_image_diff


def _read_comparison(
    root: str, pair: RevisionPair, mode: str, series: tuple[str, ...],
    *, submodule: bool = False,
) -> RevisionComparison:
    if mode == "root":
        return compare_root(root, pair.right)
    if series:
        return compare_series(root, series, touched=mode == "touched")
    base = merge_base(root, pair.left, pair.right) if mode == "base" else pair.left
    # A-only/B-only always describe the two pins, even when showing a merge-base diff.
    commits = gitlink_commits(root, pair.left, pair.right) if submodule else ()
    files = tuple(compare_revisions(root, base, pair.right))
    return RevisionComparison(base, files, commits=commits)


class RevisionCompareViewModel(QObject):
    """Keep the selected commits independent of moving branches and HEAD."""

    state_changed = Signal()
    error_occurred = Signal(str)

    def __init__(
        self, parent=None, *, async_enabled: bool = True, submodule: bool = False,
    ) -> None:
        super().__init__(parent)
        self.submodule = submodule
        self._async_enabled = async_enabled
        self._files_loader = LatestWorker(self)
        self._patch_loader = LatestWorker(self)
        self._branch_loader = LatestWorker(self)
        self._files_loader.finished.connect(self._files_ready)
        self._patch_loader.finished.connect(self._patch_ready)
        self._files_loader.failed.connect(self._failed)
        self._patch_loader.failed.connect(self._failed)
        self._branch_loader.finished.connect(self._branches_ready)
        self._branch_loader.failed.connect(self._branches_failed)
        self.root: str | None = None
        self.first_sha: str | None = None
        self.first_ref = ""
        self._reset_pair()

    def _reset_pair(self) -> None:
        self._files_loader.invalidate()
        self._patch_loader.invalidate()
        self._branch_loader.invalidate()
        self.pair: RevisionPair | None = None
        self.mode = "trees"
        self.series: tuple[str, ...] = ()
        self.branch_notice = ""
        self.refreshing = False
        self.left: str | None = None
        self.right: str | None = None
        self.base: str | None = None
        self.parent_count = 0
        self.files: tuple[RevisionFile | TouchedPath, ...] = ()
        self.commits: tuple[tuple[str, str, str], ...] = ()
        self.selected_index = -1
        self.occurrence_index = -1
        self.patch = ""
        self.full_patch = ""
        self.image_pair: ImageDiff | None = None
        self.image_path: str | None = None
        self._patch_key: tuple | None = None
        self.files_busy = False
        self.patch_busy = False
        self.error = ""

    def set_repository(self, root: str | None) -> None:
        """A re-open of the same path also starts a fresh comparison session."""
        self.root = root
        self.close()

    def close(self) -> None:
        self._reset_pair()
        self.first_sha = None
        self.first_ref = ""
        self.state_changed.emit()

    def _valid_commit(self, sha: str) -> bool:
        if not self.root:
            return False
        if not isinstance(sha, str) or not re.fullmatch(r"[a-fA-F0-9]{40}|[a-fA-F0-9]{64}", sha):
            self.error_occurred.emit("Select a commit with a full SHA to compare.")
            return False
        return True

    def select_first(self, sha: str, ref: str = "") -> None:
        if not self._valid_commit(sha):
            return
        self._reset_pair()
        self.first_sha = sha.lower()
        self.first_ref = ref
        self.state_changed.emit()

    def compare_with(self, sha: str, ref: str = "", *, from_base: bool = False) -> None:
        if self.first_sha and self._valid_commit(sha):
            pair = RevisionPair(self.first_sha, sha.lower(), self.first_ref, ref)
            self._compare(pair, "base" if from_base else "trees")

    def compare_root(self, sha: str) -> None:
        if self._valid_commit(sha):
            self._compare(RevisionPair(None, sha.lower()), "root")

    def compare_series(self, shas: list[str], touched: bool = False) -> None:
        if not shas or not all(self._valid_commit(sha) for sha in shas):
            return
        series = tuple(sha.lower() for sha in shas)
        pair = RevisionPair(series[-1], series[0])
        self._compare(pair, "touched" if touched else "summary", series)

    def set_mode(self, mode: str) -> None:
        if not self.pair or self.mode in ("root", mode):
            return
        allowed = ("summary", "touched") if self.series else ("trees", "base")
        if mode in allowed:
            self._compare(self.pair, mode, self.series)

    def swap(self) -> None:
        if self.pair and self.left and not self.series:
            pair = RevisionPair(self.right, self.left, self.pair.right_ref, self.pair.left_ref)
            self._compare(pair, self.mode)

    def _compare(
        self, pair: RevisionPair, mode: str, series: tuple[str, ...] = (),
    ) -> None:
        self._reset_pair()
        self.pair, self.mode, self.series = pair, mode, series
        self.first_sha = self.left = pair.left
        self.first_ref = pair.left_ref
        self.right = pair.right
        self.files_busy = True
        key = (self.root, pair, mode, series)
        self._load(
            self._files_loader, key, partial(_read_comparison, *key, submodule=self.submodule),
        )

    def _files_ready(self, _key, result: RevisionComparison) -> None:
        self.files_busy = False
        self.base = result.base
        self.parent_count = result.parent_count
        self.files = result.files
        self.commits = result.commits
        if self.files:
            self.select_file(0)
        else:
            self.state_changed.emit()
        self.check_branches()

    @property
    def has_branches(self) -> bool:
        return bool(self.pair and (self.pair.left_ref or self.pair.right_ref))

    def check_branches(self, *, refresh: bool = False) -> None:
        """A ref change alone never replaces pinned commits or a visible patch."""
        if not self.has_branches or self.refreshing:
            return
        key = (self.root, self.pair, refresh)
        self.refreshing = refresh
        if self._async_enabled:
            # A second references_changed event can arrive while a prior read of
            # the *same* pinned pair is in flight. Its answer may already be stale.
            self._branch_loader.invalidate()
            self._branch_loader.submit(key, partial(branch_tips, self.root, self.pair))
            if refresh:
                self.state_changed.emit()
            return
        try:
            self._branches_ready(key, branch_tips(self.root, self.pair))
        except Exception as exc:
            self._branches_failed(key, exc)

    def _branches_ready(self, key, latest: RevisionPair) -> None:
        self.refreshing = False
        if key[-1]:
            self._compare(latest, self.mode)
            return
        notice = (
            "Branch tips changed. Refresh branches to compare their latest commits."
            if latest != self.pair else ""
        )
        if self.branch_notice != notice:
            self.branch_notice = notice
            self.state_changed.emit()

    def _branches_failed(self, _key, error: Exception) -> None:
        self.refreshing = False
        self.branch_notice = str(error)
        self.state_changed.emit()

    @property
    def occurrences(self) -> tuple[FileOccurrence, ...]:
        if 0 <= self.selected_index < len(self.files):
            row = self.files[self.selected_index]
            if isinstance(row, TouchedPath):
                return row.occurrences
        return ()

    def select_file(self, index: int) -> None:
        """Fetch only the selected delta. Re-selecting a failed patch retries it."""
        if not 0 <= index < len(self.files):
            return
        if index == self.selected_index and not self.error:
            return
        self.selected_index, self.occurrence_index = index, -1
        item = self.files[index]
        if isinstance(item, TouchedPath):
            self.select_occurrence(0)
        else:
            self._load_patch(self.base, self.right, item)

    def select_occurrence(self, index: int) -> None:
        if not 0 <= index < len(self.occurrences):
            return
        if self.occurrence_index == index and not self.error:
            return
        self.occurrence_index = index
        occurrence = self.occurrences[index]
        parent = occurrence.parents[0] if occurrence.parents else None
        self._load_patch(parent, occurrence.commit, occurrence.file)

    @property
    def selected_gitlink(self) -> tuple[str, str, str] | None:
        if self.submodule or self._patch_key is None:
            return None
        file = self._patch_key[3]
        if file.old_gitlink and file.new_gitlink and file.old_gitlink != file.new_gitlink:
            return file.new_path, file.old_gitlink, file.new_gitlink
        return None

    def _load_patch(self, left: str | None, right: str, file: RevisionFile) -> None:
        self._patch_loader.invalidate()
        self.patch = self.full_patch = self.error = ""
        self.image_pair = None
        self.image_path = None
        self.patch_busy = True
        key = (self.root, left, right, file)
        self._patch_key = key
        if (not file.old_gitlink and not file.new_gitlink
                and (is_image_path(file.old_path) or is_image_path(file.new_path))):
            self.image_path = file.new_path or file.old_path
            read = partial(
                load_revision_image_diff, self.root, left, right, file.old_path, file.new_path,
            )
        else:
            read = partial(revision_patch, *key)
        self._load(self._patch_loader, (key, False), read)

    def request_full_document(self) -> None:
        """Expand only the currently selected delta. Keep the compact patch on failure."""
        if not self._patch_key or self.patch_busy or self.full_patch or not self.patch:
            return
        self.patch_busy = True
        self.error = ""
        read = partial(revision_patch, *self._patch_key, full_document=True)
        self._load(self._patch_loader, (self._patch_key, True), read)

    def _patch_ready(self, key, patch: str | ImageDiff) -> None:
        self.patch_busy = False
        if isinstance(patch, ImageDiff):
            self.image_pair = patch
        elif key[1]:
            self.full_patch = patch
        else:
            self.patch = patch
        self.state_changed.emit()

    def _load(self, loader: LatestWorker, key: tuple, read: Callable) -> None:
        if self._async_enabled:
            loader.submit(key, read)
            self.state_changed.emit()
            return
        # Notify synchronous views of the cleared list too, even if the new
        # comparison happens to contain the same number of files.
        self.state_changed.emit()
        if not (self.files_busy or self.patch_busy):
            return
        try:
            result = read()
        except Exception as exc:
            self._failed(key, exc)
        else:
            apply = self._files_ready if loader is self._files_loader else self._patch_ready
            apply(key, result)

    def _failed(self, _key, error: Exception) -> None:
        self.files_busy = self.patch_busy = False
        self.error = str(error)
        self.error_occurred.emit(self.error)
        self.state_changed.emit()

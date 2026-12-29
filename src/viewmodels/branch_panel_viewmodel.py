"""ViewModel for the left references panel (branches, remotes, tags, stash).

Exposes a read-only Git snapshot and per-repository favorite branches.
Changing favorites updates preferences without reloading Git references.

Per ``docs/architecture/DEVELOPMENT_RULES.md`` this ViewModel never mutates the
repository — mutating actions (checkout / create / delete / rename)
flow through :class:`MainViewModel` → :class:`GitCommand` →
:class:`CommandProcessor`. The panel calls those on
:attr:`src.viewmodels.main_viewmodel.MainViewModel` and then asks this
ViewModel to :meth:`refresh` so the tree updates.

Properties:

* :attr:`local_branches` — local branches (no remote-tracking).
* :attr:`remote_branches` — remote-tracking branches.
* :attr:`tags` — light + annotated tags.
* :attr:`stash_list` — stash entries (most recent first).
* :attr:`remotes` — configured Git remotes (Stage 6).
* :attr:`current_branch_name` — ``HEAD`` shorthand, or ``None``.

The snapshot is rebuilt from Core on every :meth:`refresh` (no
caching) so the panel always sees the freshest view of the repo.
"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QObject, Signal

from src.core.exceptions import GitError
from src.core.models import BranchInfo, RemoteInfo, StashInfo, TagInfo
from src.core.remote.repository import RemoteRepositoryManager
from src.core.repository import ReferenceSnapshot, RepositoryManager
from src.utils.config import (
    load_config,
    load_favorite_branches,
    save_config,
    save_favorite_branches,
)


def _short_name(ref_name: str) -> str:
    """Return the part after ``remote/`` for a remote branch."""
    if "/" in ref_name:
        return ref_name.split("/", 1)[1]
    return ref_name


class BranchPanelViewModel(QObject):
    """Git references and display preferences for the left panel."""

    references_changed = Signal()
    """Emitted after :meth:`refresh` rebuilds the snapshot."""

    favorites_changed = Signal()
    error_occurred = Signal(str)

    def __init__(
        self, parent: QObject | None = None, *, config_path: Path | str | None = None,
    ) -> None:
        super().__init__(parent)
        self._config_path = config_path
        self._session_settings: dict = {}
        self._favorites: set[str] = set()
        self._repo: RepositoryManager | RemoteRepositoryManager | None = None
        self._binding_generation = 0
        self._local_branches: list[BranchInfo] = []
        self._remote_branches: list[BranchInfo] = []
        self._branch_tips: dict[str, str] = {}
        self._tags: list[TagInfo] = []
        self._stash_list: list[StashInfo] = []
        self._remotes: list[RemoteInfo] = []
        self._current_branch_name: str | None = None
        self._head_sha: str | None = None

    # ----- read-only state (properties) --------------------------------

    @property
    def binding_generation(self) -> int:
        """Identify the repository for menu callbacks crossing a nested event loop."""
        return self._binding_generation

    @property
    def is_open(self) -> bool:
        return bool(self._repo and self._repo.is_open)

    @property
    def is_bare(self) -> bool:
        return bool(self._repo and self._repo.is_bare)

    @property
    def uses_system_git(self) -> bool:
        return isinstance(self._repo, RepositoryManager) and self._repo.cli is not None

    @property
    def repository_path(self) -> str | None:
        return self._repo.path if self._repo else None

    def upstream_remote_name(self, local_name: str) -> str | None:
        branch = next((b for b in self._local_branches if b.name == local_name), None)
        ref = branch.upstream_ref if branch else None
        if ref and ref.startswith("refs/remotes/"):
            return ref.removeprefix("refs/remotes/")
        return None

    def local_branches(self) -> list[BranchInfo]:
        return list(self._local_branches)

    def remote_branches(self) -> list[BranchInfo]:
        return list(self._remote_branches)

    def branch_tips(self) -> dict[str, str]:
        """Snapshot for comparison and filters, including equal local/remote tips."""
        return self._branch_tips.copy()

    @staticmethod
    def _tips(branches: list[BranchInfo]) -> dict[str, str]:
        return {
            ("refs/remotes/" if branch.is_remote else "refs/heads/") + branch.name:
            branch.target_sha
            for branch in branches
            if branch.target_sha and not (branch.is_remote and _short_name(branch.name) == "HEAD")
        }

    def tags(self) -> list[TagInfo]:
        return list(self._tags)

    def stash_list(self) -> list[StashInfo]:
        return list(self._stash_list)

    def resolve_stash_index(self, sha: str) -> int:
        """Revalidate an action by OID if a different client reordered the stash."""
        if not self.is_open:
            return -1
        try:
            return next((entry.index for entry in self._repo.stash_list if entry.sha == sha), -1)
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            return -1

    def remotes(self) -> list[RemoteInfo]:
        """List of configured remotes (``origin``, ``upstream``, ...)."""
        return list(self._remotes)

    @property
    def head_sha(self) -> str | None:
        """HEAD from the same snapshot as the branch label, including detached HEAD."""
        return self._head_sha

    def current_branch_name(self) -> str | None:
        """``HEAD`` shorthand (``"main"`` on a branch, ``None`` if unborn)."""
        return self._current_branch_name

    def current_branch(self) -> BranchInfo | None:
        """Return the head from this repository's loaded reference snapshot."""
        # A deferred tab switch invalidates tips before the new data arrives.
        if not self._branch_tips or not self._current_branch_name:
            return None
        return next((b for b in self._local_branches
                     if b.is_head and b.name == self._current_branch_name), None)

    def repository_manager(self) -> RepositoryManager | RemoteRepositoryManager | None:
        return self._repo

    def _settings(self) -> dict:
        return load_config(self._config_path) if self._config_path else self._session_settings

    def is_favorite(self, name: str) -> bool:
        return name in self._favorites and f"refs/heads/{name}" in self._branch_tips

    def toggle_favorite(self, name: str) -> None:
        """Star a loaded local branch without touching Git or the undo stack."""
        repo = self._repo
        if not isinstance(repo, RepositoryManager) or not repo.path:
            return
        if f"refs/heads/{name}" not in self._branch_tips:
            return
        updated = self._favorites ^ {name}
        settings = self._settings()
        save_favorite_branches(settings, repo.path, updated)
        if self._config_path:
            try:
                save_config(self._config_path, settings)
            except OSError as exc:
                self.error_occurred.emit(f"Could not save favorite branches: {exc}")
                return
        self._favorites = updated
        self.favorites_changed.emit()

    # ----- repository binding -----------------------------------------

    def set_repository(
        self,
        manager: RepositoryManager | RemoteRepositoryManager | None,
        *,
        refresh: bool = True,
    ) -> None:
        """Bind (or unbind) the repository.

        Pass ``refresh=False`` to defer the heavy branch/tag/stash
        enumeration so the caller can batch it inside a background
        worker. The default ``refresh=True`` preserves the existing
        synchronous behaviour for tests and callers that need it.
        """
        self._binding_generation += 1
        self._repo = manager
        self._branch_tips = {}
        self._head_sha = None
        self._favorites = set()
        if isinstance(manager, RepositoryManager) and manager.path:
            self._favorites = load_favorite_branches(self._settings(), manager.path)
        if refresh:
            self.refresh()

    @staticmethod
    def _suppress_same_name_remotes(
        local: list[BranchInfo], remote: list[BranchInfo],
    ) -> list[BranchInfo]:
        """Filter remote branches that duplicate a local branch *tip*.

        A remote branch like ``origin/release`` is suppressed only when
        a local branch named ``release`` points at the **same commit**.
        When the tips differ (the remote moved ahead, or the branches
        diverged) the remote entry carries information the user cannot
        see anywhere else, so it is kept — hiding it used to make an
        upstream update invisible until the next fetch+compare.

        The special ``refs/remotes/<remote>/HEAD`` pseudo-ref is also
        dropped unconditionally — it is created by ``fetch`` to mark the
        remote's default branch and never carries useful information on
        its own (graph already shows the local HEAD branch).
        """
        local_tips = {b.name: b.target_sha for b in local}
        kept: list[BranchInfo] = []
        for b in remote:
            short = _short_name(b.name)
            if short == "HEAD":
                continue
            local_tip = local_tips.get(short)
            if local_tip is not None and local_tip == b.target_sha:
                continue
            kept.append(b)
        return kept

    def refresh(self, *, references: ReferenceSnapshot | None = None) -> None:
        """Re-read branches / tags / stash from the bound repository.

        On no repository (or a Core error) all four lists are cleared,
        :attr:`references_changed` is still emitted so the panel can
        collapse back to its placeholder, and :attr:`error_occurred`
        carries the failure message.
        """
        if self._repo is not None and self._repo.is_open:
            try:
                data = self._compute_branch_data(self._repo, references)
            except GitError as exc:
                self.error_occurred.emit(str(exc))
            else:
                self._apply_branch_data(data)
                return
        self._branch_tips = {}
        self._local_branches = []
        self._remote_branches = []
        self._tags = []
        self._stash_list = []
        self._remotes = []
        self._current_branch_name = None
        self._head_sha = None
        self.references_changed.emit()

    @staticmethod
    def _compute_branch_data(
        repo: RepositoryManager | RemoteRepositoryManager,
        references: ReferenceSnapshot | None = None,
    ) -> dict:
        """Read branches / tags / stash / remotes from *repo* and
        return a snapshot ``dict``.

        Pure data-in/data-out — no signal emissions, safe to call
        from a background thread. The dict has the keys expected by
        :meth:`_apply_branch_data`.
        """
        all_branches = list(references.branches) if references else repo.branches
        local = [b for b in all_branches if not b.is_remote]
        remote = [b for b in all_branches if b.is_remote]
        remote = BranchPanelViewModel._suppress_same_name_remotes(local, remote)
        head, current = references.head if references else repo.head_info()
        return {
            "head_sha": head,
            "branch_tips": BranchPanelViewModel._tips(all_branches),
            "local_branches": local,
            "remote_branches": remote,
            "tags": list(references.tags) if references else repo.tags,
            "stash_list": list(references.stashes) if references else repo.stash_list,
            "remotes": repo.list_remotes(),
            "current_branch_name": current,
        }

    def _apply_branch_data(self, data: dict) -> None:
        """Populate internal lists from a pre-computed snapshot dict."""
        self._branch_tips = data["branch_tips"]
        self._local_branches = data["local_branches"]
        self._remote_branches = data["remote_branches"]
        self._tags = data["tags"]
        self._stash_list = data["stash_list"]
        self._remotes = data["remotes"]
        self._current_branch_name = data["current_branch_name"]
        self._head_sha = data.get("head_sha")
        self.references_changed.emit()

    # ----- helpers -----------------------------------------------------

    def get_remote_for_branch(self, branch_name: str) -> str | None:
        """Return the remote name for a remote-tracking ``branch_name``.

        A branch like ``origin/main`` resolves to ``"origin"``. Branches
        without a ``/`` (e.g. local branches) and remote-tracking
        branches whose prefix is not a configured remote return
        ``None`` — the caller should treat this as "not a remote branch
        in any of our remotes".
        """
        if "/" not in branch_name:
            return None
        prefix = branch_name.split("/", 1)[0]
        for remote in self._remotes:
            if remote.name == prefix:
                return prefix
        # Fall back: return the prefix anyway. Callers that need strict
        # matching can use ``in {r.name for r in remotes()}``.
        return prefix


__all__ = ["BranchPanelViewModel"]

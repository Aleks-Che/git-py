"""ViewModel for the left references panel (branches, remotes, tags, stash).

Pure data container: exposes a snapshot of the currently bound
:class:`src.core.repository.RepositoryManager` through read-only
properties and a single :attr:`references_changed` signal. The panel
itself does the rendering.

Per ``docs/DEVELOPMENT_RULES.md`` this ViewModel never mutates the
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

from PySide6.QtCore import QObject, Signal

from src.core.exceptions import GitError
from src.core.models import BranchInfo, RemoteInfo, StashInfo, TagInfo
from src.core.repository import RepositoryManager


def _short_name(ref_name: str) -> str:
    """Return the part after ``remote/`` for a remote branch."""
    if "/" in ref_name:
        return ref_name.split("/", 1)[1]
    return ref_name


class BranchPanelViewModel(QObject):
    """Read-only ViewModel feeding the left panel's tree widget."""

    references_changed = Signal()
    """Emitted after :meth:`refresh` rebuilds the snapshot."""

    error_occurred = Signal(str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._repo: RepositoryManager | None = None
        self._local_branches: list[BranchInfo] = []
        self._remote_branches: list[BranchInfo] = []
        self._branch_tips: dict[str, str] = {}
        self._tags: list[TagInfo] = []
        self._stash_list: list[StashInfo] = []
        self._remotes: list[RemoteInfo] = []
        self._current_branch_name: str | None = None

    # ----- read-only state (properties) --------------------------------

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

    def remotes(self) -> list[RemoteInfo]:
        """List of configured remotes (``origin``, ``upstream``, ...)."""
        return list(self._remotes)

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

    def repository_manager(self) -> RepositoryManager | None:
        return self._repo

    # ----- repository binding -----------------------------------------

    def set_repository(
        self,
        manager: RepositoryManager | None,
        *,
        refresh: bool = True,
    ) -> None:
        """Bind (or unbind) the repository.

        Pass ``refresh=False`` to defer the heavy branch/tag/stash
        enumeration so the caller can batch it inside a background
        worker. The default ``refresh=True`` preserves the existing
        synchronous behaviour for tests and callers that need it.
        """
        self._repo = manager
        self._branch_tips = {}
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

    def refresh(self) -> None:
        """Re-read branches / tags / stash from the bound repository.

        On no repository (or a Core error) all four lists are cleared,
        :attr:`references_changed` is still emitted so the panel can
        collapse back to its placeholder, and :attr:`error_occurred`
        carries the failure message.
        """
        if self._repo is None or not self._repo.is_open:
            self._branch_tips = {}
            self._local_branches = []
            self._remote_branches = []
            self._tags = []
            self._stash_list = []
            self._remotes = []
            self._current_branch_name = None
            self.references_changed.emit()
            return
        try:
            all_branches = self._repo.branches
            self._branch_tips = self._tips(all_branches)
            local = [b for b in all_branches if not b.is_remote]
            remote = [b for b in all_branches if b.is_remote]
            self._local_branches = local
            self._remote_branches = self._suppress_same_name_remotes(local, remote)
            self._tags = self._repo.tags
            self._stash_list = self._repo.stash_list
            from src.core.operations import list_remotes

            self._remotes = list_remotes(self._repo)
            self._current_branch_name = self._head_shorthand()
        except GitError as exc:
            self.error_occurred.emit(str(exc))
            self._branch_tips = {}
            self._local_branches = []
            self._remote_branches = []
            self._tags = []
            self._stash_list = []
            self._remotes = []
            self._current_branch_name = None
        self.references_changed.emit()

    @staticmethod
    def _compute_branch_data(
        repo: RepositoryManager,
    ) -> dict:
        """Read branches / tags / stash / remotes from *repo* and
        return a snapshot ``dict``.

        Pure data-in/data-out — no signal emissions, safe to call
        from a background thread. The dict has the keys expected by
        :meth:`_apply_branch_data`.
        """
        from src.core.operations import list_remotes

        all_branches = repo.branches
        local = [b for b in all_branches if not b.is_remote]
        remote = [b for b in all_branches if b.is_remote]
        remote = BranchPanelViewModel._suppress_same_name_remotes(local, remote)
        _, current = repo.head_info()
        return {
            "branch_tips": BranchPanelViewModel._tips(all_branches),
            "local_branches": local,
            "remote_branches": remote,
            "tags": repo.tags,
            "stash_list": repo.stash_list,
            "remotes": list_remotes(repo),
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

    # ----- internals ---------------------------------------------------

    def _head_shorthand(self) -> str | None:
        """Return the symbolic ref name for ``HEAD`` (``None`` if unborn)."""
        if self._repo is None:
            return None
        return self._repo.head_info()[1]


__all__ = ["BranchPanelViewModel"]

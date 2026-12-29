"""Identity of a paused local two-parent merge, independent of index resolutions."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pygit2

from src.core.exceptions import GitError, MergeConflictError
from src.core.repository import RepositoryManager, unwrap


@dataclass(frozen=True)
class MergeContext:
    git_dir: str  # Unique per worktree, including linked worktrees.
    workdir: str | None
    branch: str | None
    head: str | None
    source: str | None

    @classmethod
    def from_error(cls, manager: RepositoryManager, error: MergeConflictError) -> MergeContext:
        return cls(
            manager.storage.path, manager.storage.workdir,
            error.target_branch, error.target_oid, error.source_oid,
        )

    @classmethod
    def from_state(cls, manager: RepositoryManager, state: dict) -> MergeContext:
        head, branch, markers = state.get("identity", (None, None, ()))
        return cls(
            manager.storage.path, manager.storage.workdir, state.get("target") or branch,
            state.get("target_oid") or head,
            state.get("source_oid") or dict(markers).get("MERGE_HEAD"),
        )

    def verify(self, repo: RepositoryManager | pygit2.Repository) -> None:
        """Check the live operation even when another Git client changed the index."""
        with unwrap(repo) as r:
            try:
                marker = (Path(r.path) / "MERGE_HEAD").read_text(encoding="ascii").strip()
                head = r.head
                ref = f"refs/heads/{self.branch}" if self.branch else "HEAD"
                if (
                    r.path == self.git_dir and r.workdir == self.workdir
                    and r.state() == pygit2.GIT_REPOSITORY_STATE_MERGE
                    and head.name == ref and str(head.target) == self.head
                    and marker == self.source and len(marker.splitlines()) == 1
                ):
                    return
            except (OSError, KeyError, ValueError, pygit2.GitError) as exc:
                raise GitError("The merge changed or ended. Review the current operation.") from exc
            raise GitError("The merge changed. Review the current operation.")

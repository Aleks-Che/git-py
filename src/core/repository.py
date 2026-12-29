"""RepositoryManager: open, init, clone, and inspect a Git repository.

The manager is the only object in the Core layer that holds a
``pygit2.Repository``. All higher layers (ViewModels, widgets) talk to
it through the typed properties and dataclass return values defined
here; they never touch ``pygit2`` directly. Every public method
translates ``pygit2`` exceptions into domain exceptions from
:mod:`src.core.exceptions` so the UI sees a single, narrow failure
vocabulary.
"""
from __future__ import annotations

import contextlib
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import islice
from pathlib import Path

import pygit2

from src.core.exceptions import (
    GitError,
    InvalidRefError,
    RepositoryNotFoundError,
)
from src.core.history_count import HistoryCountCache, HistoryRoots
from src.core.models import (
    BranchInfo,
    CommitInfo,
    FileChange,
    FileContent,
    FileStatus,
    RemoteInfo,
    StashInfo,
    TagInfo,
)
from src.core.sha256_repository import Sha256Repository

SORT_TOPOLOGICAL_TIME: int = pygit2.GIT_SORT_TOPOLOGICAL | pygit2.GIT_SORT_TIME
"""Combined sort flag: topological order primary, committer time as tiebreaker.

Used by :meth:`RepositoryManager.get_history` and
:meth:`RepositoryManager.get_all_history` so the returned list is a
proper ancestor-first commit order, not a flat "newest by time"
list. This is the same combination keifu's
``git2::Sort::TOPOLOGICAL | git2::Sort::TIME`` uses, and the one the
graph layout engine in :mod:`src.core.graph_v2` assumes (its lane
algorithm depends on the first element being HEAD topologically).
"""


@dataclass(frozen=True)
class ReferenceSnapshot:
    """The graph and branch panel use the same labels, tips and tracking counts."""

    head: tuple[str | None, str | None]
    branches: tuple[BranchInfo, ...]
    tags: tuple[TagInfo, ...]
    stashes: tuple[StashInfo, ...]

    def branch_tips(self) -> set[str]:
        tips = {branch.target_sha for branch in self.branches if branch.target_sha}
        if self.head[0]:
            tips.add(self.head[0])
        return tips


@contextlib.contextmanager
def unwrap(repo_or_manager: RepositoryManager | pygit2.Repository) -> Iterator[pygit2.Repository]:
    """Accept either a :class:`RepositoryManager` or a raw ``pygit2.Repository``."""
    if isinstance(repo_or_manager, RepositoryManager):
        yield repo_or_manager.repo
    else:
        yield repo_or_manager


def commit_diff(repo: pygit2.Repository, sha: str, context_lines: int = 3) -> pygit2.Diff:
    """Compare with the first parent without writing an empty tree for root commits."""
    try:
        commit = repo.revparse_single(sha).peel(pygit2.Commit)
    except (KeyError, pygit2.GitError, ValueError) as exc:
        raise InvalidRefError(f"Unknown revision: {sha!r}") from exc
    try:
        parents = commit.parent_ids
        parent = repo.get(parents[0]) if parents else None
        if parent is None:
            # A shallow boundary is also displayed as a root.
            return commit.tree.diff_to_tree(swap=True, context_lines=context_lines)
        diff = repo.diff(parent.tree, commit.tree, context_lines=context_lines)
        diff.find_similar(flags=pygit2.GIT_DIFF_FIND_RENAMES)
        return diff
    except (pygit2.GitError, KeyError, ValueError) as exc:
        raise GitError(f"Failed to diff {sha!r}: {exc}") from exc


def _delta_status(delta: pygit2.DiffDelta) -> FileStatus:
    """Translate a single ``pygit2`` delta into a :class:`FileStatus`.

    The decision tree follows what ``git status`` / ``git diff`` show
    to the user; rename/copy live in their own branches and a
    "first-parent path" change is reported as a modify.
    """
    raw = delta.status
    if raw == pygit2.GIT_DELTA_DELETED:
        return FileStatus.DELETED
    if raw == pygit2.GIT_DELTA_RENAMED:
        return FileStatus.RENAMED
    if raw == pygit2.GIT_DELTA_COPIED:
        return FileStatus.COPIED
    if raw == pygit2.GIT_DELTA_TYPECHANGE:
        return FileStatus.TYPE_CHANGED
    if raw == pygit2.GIT_DELTA_ADDED:
        return FileStatus.NEW
    if raw == pygit2.GIT_DELTA_MODIFIED:
        return FileStatus.MODIFIED
    # ``GIT_DELTA_UNMODIFIED`` / ``GIT_DELTA_IGNORED`` / ``GIT_DELTA_UNTRACKED``
    # are not produced by ``Repository.diff`` for committed changes, but
    # treat them defensively. ``UNTRACKED`` becomes NEW so the user sees
    # the file in the file list (matches what ``get_status`` does).
    if raw == pygit2.GIT_DELTA_UNTRACKED:
        return FileStatus.NEW
    return FileStatus.MODIFIED


class RepositoryManager:
    """Facade over :class:`pygit2.Repository` with typed, exception-safe APIs."""

    def __init__(self, path: str | None = None) -> None:
        self._path: str | None = None
        self._repo: pygit2.Repository | Sha256Repository | None = None
        if path is not None:
            self.open(path)

    # ----- accessors ---------------------------------------------------

    @property
    def path(self) -> str | None:
        """Filesystem path of the currently open repository, or ``None``."""
        return self._path

    @property
    def repo(self) -> pygit2.Repository:
        """Underlying ``pygit2.Repository``. Raises if no repo is open."""
        backend = self.storage
        if isinstance(backend, Sha256Repository):
            raise GitError("Use the repository terminal for this operation on SHA-256.")
        return backend

    @property
    def cli(self) -> Sha256Repository | None:
        return self._repo if isinstance(self._repo, Sha256Repository) else None

    @property
    def storage(self) -> pygit2.Repository | Sha256Repository:
        """Repository location for Git operations shared by both backends."""
        if self._repo is None:
            raise GitError("No repository is open. Call open() or init() first.")
        return self._repo

    @property
    def is_open(self) -> bool:
        return self._repo is not None

    @property
    def is_bare(self) -> bool:
        return self.is_open and self.storage.workdir is None

    def head_info(self) -> tuple[str | None, str | None]:
        if self.cli:
            return self.cli.head_info()
        if self.repo.head_is_unborn:
            return None, None
        head = self.repo.head
        return str(head.target), head.shorthand

    def reference_snapshot(
        self, head: tuple[str | None, str | None] | None = None,
    ) -> ReferenceSnapshot:
        try:
            return ReferenceSnapshot(
                head or self.head_info(), tuple(self.branches), tuple(self.tags),
                tuple(self.stash_list),
            )
        except (pygit2.GitError, KeyError, ValueError, OSError) as exc:
            raise GitError(f"Cannot read repository references: {exc}") from exc

    def refresh_index(self) -> None:
        """Synchronize this handle after a different handle changed the index."""
        if self.cli or self.is_bare:
            return
        try:
            self.repo.index.read(force=True)
        except (OSError, ValueError, pygit2.GitError) as exc:
            raise GitError(f"Cannot refresh index: {exc}") from exc

    def can_revert_commit(self) -> bool:
        """Snapshot eligibility for the graph menu. Commands revalidate on execution."""
        if not self.is_open or self.cli or self.is_bare:
            return False
        try:
            repo = self.repo
            return (
                not repo.head_is_unborn and not repo.head_is_detached
                and repo.state() == pygit2.GIT_REPOSITORY_STATE_NONE
            )
        except pygit2.GitError:
            return False

    def head_contains_file(self, path: str) -> bool:
        if self.cli:
            entry = self.head_info()[0] and self.cli.git("ls-tree", "-z", "HEAD", "--", path)
            return bool(entry) and not entry.startswith(b"040000 tree ")
        try:
            return not isinstance(self.repo.revparse_single(f"HEAD:{path}"), pygit2.Tree)
        except (KeyError, ValueError, pygit2.GitError):
            return False

    def stage_file(self, path: str) -> None:
        if self.cli:
            self.cli.git("add", "--", path)
            return
        try:
            repo = self.repo
            index = repo.index
            index.read(force=True)
            if (repo.workdir and not (Path(repo.workdir) / path).exists()
                    and self.head_contains_file(path)):
                index.remove(path)
            else:
                index.add(path)
            index.write()
        except (KeyError, ValueError, OSError, pygit2.GitError) as exc:
            raise GitError(f"Cannot stage {path!r}: {exc}") from exc

    # ----- lifecycle ---------------------------------------------------

    def open(self, path: str) -> None:
        """Open an existing repository at ``path``.

        Keep the previous binding until the new backend has opened successfully.
        System Git verifies the storage format before handling a SHA-256 checkout.
        """
        p = Path(path)
        if not p.exists():
            raise RepositoryNotFoundError(f"Path does not exist: {path}")
        try:
            repo = pygit2.Repository(str(p))
        except pygit2.GitError as exc:
            try:
                repo = Sha256Repository.open_if_supported(p)
            except GitError as cli_error:
                # Preserve the actionable Git diagnostic for a known format failure
                # (old Git, missing executable, ownership check, unreadable config).
                diagnostic = str(exc).lower()
                if "object format" in diagnostic or "objectformat" in diagnostic:
                    raise cli_error from exc
                raise RepositoryNotFoundError(f"Cannot open Git repository {path}: {exc}") from exc
            if repo is None:
                raise RepositoryNotFoundError(f"Cannot open Git repository {path}: {exc}") from exc
        # Atomic-ish: only commit state once construction has fully succeeded.
        self.release_handles()
        self._repo = repo
        self._path = str(p)

    def init(
        self,
        path: str,
        initial_head: str = "main",
        bare: bool = False,
    ) -> None:
        """Create a new repository at ``path`` and open it.

        The default is an empty repo (no initial commit); ``HEAD`` is set
        up as an unborn reference pointing at ``initial_head``. Callers
        that need a starting commit should make one explicitly.

        On failure the previously open repository is left untouched.
        """
        try:
            repo = pygit2.init_repository(path, bare=bare, initial_head=initial_head)
        except pygit2.GitError as exc:
            raise GitError(f"Failed to initialize repository at {path}: {exc}") from exc
        self.release_handles()
        self._repo = repo
        self._path = str(Path(path))

    def clone(
        self,
        url: str,
        path: str,
        bare: bool = False,
        callbacks: pygit2.RemoteCallbacks | None = None,
        ssh_key_path: str | None = None,
    ) -> None:
        """Clone ``url`` to ``path``.

        Synchronous for now; Stage 6 will wrap this in
        :class:`src.utils.async_worker.AsyncWorker`. Authenticated
        remotes require a ``callbacks`` object — without it, a
        :class:`src.core.exceptions.AuthError` is raised on the first
        credential prompt.

        For SSH URLs (``git@host:path`` / ``ssh://...``) we delegate to
        the system ``git`` CLI via :func:`src.core.operations._clone_via_cli`
        because the prebuilt ``pygit2`` wheel on Windows is built without
        ``libssh2`` and surfaces these as ``unsupported URL protocol``.
        HTTPS / ``file://`` / ``git://`` URLs go through ``pygit2`` and
        benefit from its in-process transport.

        ``ssh_key_path`` is only meaningful for SSH URLs — when provided
        it is passed to the underlying ``ssh`` invocation so the user's
        key (which may live outside ``~/.ssh/``) is actually used.

        On failure the previously open repository, if any, is dropped so
        callers do not see a stale handle.
        """
        # Import locally to avoid a circular import: repository.py is
        # imported by operations.py for unwrap().
        from src.core.operations import _clone_via_cli, _url_needs_cli_fallback

        if _url_needs_cli_fallback(url):
            _clone_via_cli(url, path, bare=bare, ssh_key_path=ssh_key_path)
            try:
                self.open(path)
            except GitError:
                self.close()
                raise
            return

        try:
            repo = pygit2.clone_repository(url, path, bare=bare, callbacks=callbacks)
        except (pygit2.GitError, KeyError) as exc:
            raise GitError(f"Failed to clone {url} -> {path}: {exc}") from exc
        self.release_handles()
        self._repo = repo
        self._path = str(Path(path))

    def release_handles(self) -> None:
        """Release cached database files while keeping the repository usable.

        libgit2 retains pack mappings after reads, preventing external repack,
        deletion and directory renames on Windows. ``Repository.free()`` closes
        those handles without destroying the repository; the next read reopens
        them. Call only between operations on this manager's owning thread.
        This never removes Git lock files or changes repository data.
        """
        if self._repo is not None and self.cli is None:
            try:
                self._repo.free()
            except pygit2.GitError as exc:
                raise GitError(f"Cannot release repository handles: {exc}") from exc

    def close(self) -> None:
        """Release database handles even if a traceback or caller retains the repo."""
        self.release_handles()
        self._repo = None
        self._path = None

    @staticmethod
    def is_valid(path: str) -> bool:
        """Return ``True`` if ``path`` looks like a Git repository (regular or bare)."""
        p = Path(path)
        if not p.exists():
            return False
        if (p / ".git").exists():
            return True
        # Bare repo: HEAD + objects + refs at the root.
        if (p / "HEAD").exists() and (p / "objects").exists() and (p / "refs").exists():
            return True
        return False

    # ----- queries (properties) ----------------------------------------

    @property
    def head_commit(self) -> CommitInfo:
        """The commit ``HEAD`` points at. Raises if HEAD is unborn."""
        if self.cli:
            return self.get_commit("HEAD")
        if self.repo.head_is_unborn:
            raise GitError("HEAD is unborn (repository has no commits yet).")
        try:
            commit = self.repo[self.repo.head.target]
        except (KeyError, pygit2.GitError) as exc:
            raise GitError(f"Cannot resolve HEAD: {exc}") from exc
        return self._to_commit_info(commit)

    def list_remotes(self) -> list[RemoteInfo]:
        from src.core.operations import list_remotes

        return list_remotes(self)

    @property
    def branches(self) -> list[BranchInfo]:
        """All local and remote-tracking branches known to the repository."""
        if self.cli:
            return self.cli.branches()
        result: list[BranchInfo] = []
        head_name = self.repo.head.shorthand if not self.repo.head_is_unborn else None
        for name in self.repo.branches.local:
            try:
                branch = self.repo.lookup_branch(name)
            except Exception:
                continue
            if branch.target is None:
                continue
            # Tracking state: upstream ref name/tip + ahead/behind
            # counts.  ``branch.upstream`` raises ``ValueError`` when
            # no upstream is configured — that is the common case, not
            # an error.
            upstream_name: str | None = None
            upstream_sha: str | None = None
            ahead: int | None = None
            behind: int | None = None
            try:
                upstream_ref = branch.upstream_name
            except (KeyError, ValueError, pygit2.GitError):
                upstream_ref = None
            try:
                up = branch.upstream
            except (KeyError, ValueError, pygit2.GitError):
                up = None
            if up is not None:
                try:
                    upstream_name = up.shorthand
                    resolved_up = up.resolve()
                    if resolved_up.target is not None:
                        upstream_sha = str(resolved_up.target)
                        ahead, behind = self.repo.ahead_behind(
                            branch.target, resolved_up.target,
                        )
                except (ValueError, pygit2.GitError):
                    # A dangling upstream (deleted remote branch):
                    # keep the name but no counts.
                    pass
            result.append(
                BranchInfo(
                    name=name,
                    is_head=(name == head_name),
                    is_remote=False,
                    upstream=upstream_name,
                    target_sha=str(branch.target),
                    upstream_sha=upstream_sha,
                    upstream_ref=upstream_ref,
                    ahead=ahead,
                    behind=behind,
                ),
            )
        for name in self.repo.branches.remote:
            try:
                branch = self.repo.lookup_branch(name, pygit2.enums.BranchType.REMOTE)
            except Exception:
                continue
            # Resolve symbolic refs (e.g. origin/HEAD → origin/main) so
            # ``target_sha`` is always a commit OID string, never a
            # symbolic path like ``refs/remotes/origin/main``.
            try:
                resolved = branch.resolve()
                target_sha = None if resolved.target is None else str(resolved.target)
            except Exception:
                target_sha = None
            if target_sha is None:
                continue
            # ``upstream_name`` is a local-branch-only property; remote
            # branches raise ``ValueError`` if you call it. The remote
            # branch's own name (e.g. "origin/main") is the most useful
            # upstream identifier we have.
            try:
                upstream: str | None = branch.upstream_name
            except (ValueError, AttributeError):
                upstream = name
            result.append(
                BranchInfo(
                    name=name,
                    is_head=False,
                    is_remote=True,
                    upstream=upstream,
                    target_sha=target_sha,
                ),
            )
        return result

    @property
    def tags(self) -> list[TagInfo]:
        """All tags (annotated and lightweight)."""
        if self.cli:
            return self.cli.tags()
        result: list[TagInfo] = []
        for ref_name in self.repo.references:
            if not ref_name.startswith("refs/tags/"):
                continue
            name = ref_name[len("refs/tags/"):]
            try:
                ref = self.repo.lookup_reference(ref_name)
                # ``ref.peel()`` would skip straight to the target commit,
                # losing the annotated-tag object. Look up the ref's direct
                # target instead: it points at the tag object for annotated
                # tags and at the commit for lightweight ones.
                obj = self.repo[ref.target]
            except KeyError as exc:
                # References can disappear between enumeration and lookup
                # (for example when another process deletes a tag).
                raise GitError(f"Cannot resolve tag {name!r}: {exc}") from exc
            if obj.type == pygit2.GIT_OBJECT_TAG:
                tag: pygit2.Tag = obj
                tagger = tag.tagger
                target = tag.target
                target_sha = str(target.id if hasattr(target, "id") else target)
                result.append(
                    TagInfo(
                        name=name,
                        target_sha=target_sha,
                        is_annotated=True,
                        message=tag.message,
                        tagger_name=tagger.name if tagger else None,
                        tagger_email=tagger.email if tagger else None,
                    ),
                )
            else:
                result.append(
                    TagInfo(
                        name=name,
                        target_sha=str(obj.id),
                        is_annotated=False,
                    ),
                )
        return result

    @property
    def stash_list(self) -> list[StashInfo]:
        """All stash entries, most recent first (index 0 is ``stash@{0}``)."""
        if self.cli:
            return self.cli.stashes()
        result: list[StashInfo] = []
        for idx, entry in enumerate(self.repo.listall_stashes()):
            sha = entry.commit_id if hasattr(entry, "commit_id") else entry
            parent_sha = None
            author_time = 0
            try:
                oid = pygit2.Oid(hex=str(sha))
                commit = self.repo.get(oid)
                if commit is not None:
                    author_time = int(commit.author.time)
                    if commit.parents:
                        parent_sha = str(commit.parents[0].id)
            except Exception:
                pass
            result.append(StashInfo(
                index=idx,
                message=entry.message.strip(),
                sha=str(sha),
                parent_sha=parent_sha,
                author_time=author_time,
            ))
        return result

    # ----- queries (methods) -------------------------------------------

    def get_raw_status(self) -> dict[str, int]:
        """Read status without holding the Python GIL during the worktree scan."""
        from src.core.status import read_status

        return {} if self.is_bare else read_status(self.storage)

    def get_status(self) -> list[FileChange]:
        """Working-tree and index status as a list of :class:`FileChange`.

        When a file is both staged and modified in the worktree, the
        staged (index) status is reported — matching ``git status``.
        """
        return self.get_status_from_raw(self.get_raw_status())

    def get_status_from_raw(
        self,
        raw_status: dict[str, int],
    ) -> list[FileChange]:
        """Same as :meth:`get_status` but takes a pre-fetched ``pygit2``
        status dict, letting callers reuse a single ``repo.status()``
        call for both the file-change list and the staged-files set.
        """
        return [
            FileChange(path=path, status=self._map_status(flag))
            for path, flag in raw_status.items()
        ]

    def get_history(
        self,
        branch: str | None = None,
        max_count: int = 100,
    ) -> list[CommitInfo]:
        """Walk commit history, newest first.

        ``branch`` is a local branch name; ``None`` means ``HEAD``.
        Returns an empty list if the repository has no commits.

        Sort order is **topological primary, committer time
        secondary** (see :data:`SORT_TOPOLOGICAL_TIME`). A plain
        ``GIT_SORT_TIME`` walk can place a parent after its child
        when two commits have the same timestamp (very common on
        CI runs), which then breaks the graph layout in
        :mod:`src.core.graph_v2` because that algorithm assumes
        ``history[0]`` is the HEAD commit topologically.
        """
        if self.cli:
            if branch is None and not self.head_info()[0]:
                return []
            return self.cli.history([self.cli.resolve(branch or "HEAD")], max_count)
        if max_count <= 0:
            return []
        if branch is None:
            if self.repo.head_is_unborn:
                return []
            start = self.repo.head.target
        else:
            try:
                looked_up = self.repo.lookup_branch(branch)
            except (KeyError, ValueError) as exc:
                raise InvalidRefError(f"Unknown branch: {branch!r}") from exc
            if looked_up is None:
                raise InvalidRefError(f"Unknown branch: {branch!r}")
            start = looked_up.target
        result: list[CommitInfo] = []
        for commit in self.repo.walk(start, SORT_TOPOLOGICAL_TIME):
            if len(result) >= max_count:
                break
            result.append(self._to_commit_info(commit))
        return result

    def _collect_all_tip_oids(self, extra_tips: list[str] | None = None) -> set[pygit2.Oid]:
        """Return the set of OIDs reachable from every local/remote/tag tip.

        R3.1 (P2): shared between :meth:`get_all_history` (which
        walks them) and :meth:`count_all_history` (which counts
        them).  Centralised so the two stay in sync — adding a new
        tip category (e.g. stash refs in a future stage) only needs
        one edit.

        ``KeyError``/``ValueError`` from individual lookups are
        swallowed (a stale ref must not poison the count for the
        rest of the repo) — matches the previous per-method
        behaviour.
        """
        # An unborn HEAD does not preclude branches recovered from the reflog.
        tip_oids: set[pygit2.Oid] = set()
        if not self.repo.head_is_unborn:
            # A linked worktree may be detached at a commit unreachable from refs.
            tip_oids.add(self.repo.head.target)
        for name in self.repo.branches.local:
            branch = self.repo.lookup_branch(name)
            if branch.target is not None:
                tip_oids.add(branch.target)
        for name in self.repo.branches.remote:
            try:
                ref = self.repo.lookup_reference(f"refs/remotes/{name}")
                ref = ref.resolve()
            except (KeyError, ValueError):
                continue
            if ref.target is not None and isinstance(ref.target, pygit2.Oid):
                tip_oids.add(ref.target)
        for ref_name in self.repo.references:
            if not ref_name.startswith("refs/tags/"):
                continue
            ref = self.repo.lookup_reference(ref_name)
            try:
                tip_oids.add(ref.peel(pygit2.Commit).id)
            except (KeyError, ValueError, pygit2.GitError):
                # Git also permits tags on trees and blobs. Passing their
                # object IDs to revwalk.push would break the entire graph.
                continue
        tip_oids.update(pygit2.Oid(hex=sha) for sha in extra_tips or ())
        return tip_oids

    def get_all_history(
        self, max_count: int = 500, *, extra_tips: list[str] | None = None,
    ) -> list[CommitInfo]:
        """Walk the full commit DAG reachable from any branch (local/remote) or tag.

        Used by the graph view, which needs every commit visible in the
        repository (not just the chain under ``HEAD``). All tip OIDs
        (local branches, remote-tracking branches, tags) are pushed
        into a **single** revwalk sorted with
        :data:`SORT_TOPOLOGICAL_TIME` (``GIT_SORT_TOPOLOGICAL |
        GIT_SORT_TIME``). libgit2 then emits commits in ancestor
        order, deduplicating internally when two tips share an
        ancestor. We stop as soon as ``max_count`` commits have been
        collected.

        The previous implementation walked each tip with
        ``GIT_SORT_TIME`` and then re-sorted the merged set by
        ``commit_time``; that completely destroyed topological order
        on repositories with many CI-style commits sharing the same
        timestamp and was the root cause of mis-rendered branch
        graphs on large projects. Mirrors ``keifu``'s
        ``Repository::get_commits`` (``src/git/repository.rs:60``).

        Returns an empty list if the repository has no commits or
        ``max_count <= 0``.

        ``extra_tips`` includes detached sibling-worktree HEADs in the same
        topological walk without creating or moving any references.
        """
        if max_count <= 0:
            return []
        rows, _ = self._read_history(max_count, extra_tips, count_remaining=False)
        return rows

    def count_all_history(self, *, extra_tips: list[str] | None = None) -> int:
        """Count unique commits reachable from the same roots as get_all_history."""
        _, total = self.get_history_window(0, extra_tips=extra_tips)
        return total

    def get_history_window(
        self, max_count: int, *, extra_tips: list[str] | None = None,
        references: ReferenceSnapshot | None = None, counts: HistoryCountCache | None = None,
    ) -> tuple[list[CommitInfo], int]:
        """Read a graph page and the remaining commit count from one tip snapshot."""
        return self._read_history(
            max_count, extra_tips, count_remaining=True, references=references, counts=counts,
        )

    def _snapshot_tips(
        self, references: ReferenceSnapshot, extra_tips: list[str] | None,
    ) -> set[pygit2.Oid]:
        tips = {pygit2.Oid(hex=sha) for sha in references.branch_tips()}
        tips.update(pygit2.Oid(hex=sha) for sha in extra_tips or ())
        for tag in references.tags:
            try:
                tips.add(self.repo[tag.target_sha].peel(pygit2.Commit).id)
            except (KeyError, ValueError, pygit2.GitError):
                # Tags may also refer to trees, blobs or nested annotated tags.
                continue
        return tips

    def _read_history(
        self, max_count: int, extra_tips: list[str] | None, *, count_remaining: bool,
        references: ReferenceSnapshot | None = None, counts: HistoryCountCache | None = None,
    ) -> tuple[list[CommitInfo], int]:
        try:
            max_count = max(0, max_count)
            if self.cli:
                if references is None:
                    tips = self.cli.all_tips(extra_tips)
                else:
                    tips = sorted(references.branch_tips())
                    tips.extend(tag.target_sha for tag in references.tags)
                    tips.extend(self.cli.resolve(tip) for tip in extra_tips or ())
                roots = HistoryRoots.read(self, frozenset(tips)) if counts else None
                rows = self.cli.history(tips, max_count)

                def count() -> int:
                    return self.cli.count_history(tips)

            else:
                tip_oids = (
                    self._snapshot_tips(references, extra_tips) if references
                    else self._collect_all_tip_oids(extra_tips)
                )
                if not tip_oids:
                    return [], 0
                roots = HistoryRoots.read(self, frozenset(map(str, tip_oids))) if counts else None
                revwalk = self.repo.walk(None, SORT_TOPOLOGICAL_TIME)
                for tip in tip_oids:
                    revwalk.push(tip)
                rows = [self._to_commit_info(commit) for commit in islice(revwalk, max_count)]

                def count() -> int:
                    return len(rows) + sum(1 for _ in revwalk)

            if not count_remaining or len(rows) < max_count:
                return rows, 0
            total = counts.lookup(roots) if counts else None
            if total is None:
                total = count()
                if counts:
                    counts.remember(self, roots, total)
            return rows, max(0, total - len(rows))
        except (pygit2.GitError, ValueError, KeyError, OSError) as exc:
            raise GitError(f"Cannot read repository history: {exc}") from exc

    def get_commit(self, sha: str) -> CommitInfo:
        """Resolve any revision (``HEAD``, branch name, short SHA, full SHA) to a commit."""
        if self.cli:
            return self.cli.history([self.cli.resolve(sha)], 1)[0]
        try:
            obj = self.repo.revparse_single(sha).peel(pygit2.Commit)
        except (KeyError, pygit2.GitError, ValueError) as exc:
            raise InvalidRefError(f"Unknown revision: {sha!r}") from exc
        return self._to_commit_info(obj)

    def get_commit_changes(
        self, sha: str, *, include_line_stats: bool = False,
    ) -> list[FileChange]:
        """Return the list of files changed by ``sha`` (vs its first parent).

        The result is a list of :class:`FileChange` — one per delta in
        the commit. ``status`` follows :class:`FileStatus` semantics
        (added, modified, deleted, renamed, type-changed, copied). The
        initial commit (``parents == []``) is diffed against the empty
        tree, so every file it introduces is reported as
        :attr:`FileStatus.NEW`.

        Only the commit-detail view requests line counts. Read one patch
        at a time without materialising a unified diff or retaining blobs.
        """
        if self.cli:
            return self.cli.changes(sha, include_line_stats=include_line_stats)
        diff = commit_diff(self.repo, sha)
        result: list[FileChange] = []
        for index, delta in enumerate(diff.deltas):
            new_path = delta.new_file.path
            old_path = delta.old_file.path
            path = new_path or old_path
            if path is None:
                continue
            status = _delta_status(delta)
            counts = None
            if include_line_stats:
                # Metadata remains usable even when a blob is unavailable.
                with contextlib.suppress(pygit2.GitError, KeyError, ValueError, OSError):
                    patch = diff[index]
                    if not patch.delta.is_binary:
                        _, added, removed = patch.line_stats
                        counts = added, removed
            result.append(FileChange(path=path, status=status, line_stats=counts))
        return result

    def get_commit_diff_text(self, sha: str, context_lines: int = 3) -> str:
        """Return the full unified diff for ``sha`` vs its first parent.

        A root commit is compared with the empty tree. Returns an empty
        string for an empty diff. Raises :class:`InvalidRefError` if ``sha``
        cannot be resolved.
        """
        if self.cli:
            return self.cli.commit_diff(sha, [f"-U{context_lines}"], []).decode("utf-8", "replace")
        return commit_diff(self.repo, sha, context_lines).patch or ""

    def get_stash_diff_text(self, sha: str, context_lines: int = 3) -> str:
        """Show the saved worktree, index-only changes and any untracked files."""
        commit = self.get_commit(sha)
        patch = self.get_commit_diff_text(commit.sha, context_lines)
        if len(commit.parents) not in (2, 3) or not any(
            entry.sha == commit.sha for entry in self.stash_list
        ):
            return patch

        # A file can match the base on disk but differ in the saved index.
        # Compare literal endpoints so that each rename side counts as a path.
        base, index, *untracked = commit.parents
        if self.cli:
            args = ("diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames")

            def names(tip: str) -> set[str]:
                data = self.cli.git(*args, "--name-only", "-z", base, tip, "--")
                try:
                    return set(data.decode().split("\0")) - {""}
                except UnicodeDecodeError as exc:
                    raise GitError("Cannot decode a file name in the stash.") from exc

            paths = sorted(names(index) - names(commit.sha))
            if paths:
                patch += self.cli.git(
                    *args, f"-U{context_lines}", base, index, "--", *paths,
                ).decode("utf-8", "replace")
        else:
            try:
                original = self.repo[base].tree
                saved = self.repo.diff(original, self.repo[commit.sha].tree)
                shown = {delta.new_file.path for delta in saved.deltas}
                staged = self.repo.diff(
                    original, self.repo[index].tree, context_lines=context_lines,
                )
                patch += "".join(
                    staged[i].text or "" for i, delta in enumerate(staged.deltas)
                    if delta.new_file.path not in shown
                )
            except (pygit2.GitError, KeyError, ValueError) as exc:
                raise GitError(f"Failed to diff stash {sha!r}: {exc}") from exc
        if untracked:
            patch += self.get_commit_diff_text(untracked[0], context_lines)
        return patch

    def get_commit_file_diff_text(
        self, sha: str, path: str, context_lines: int = 3,
    ) -> str:
        """Return the unified diff for a single file in ``sha``.

        Works for regular commits and for stash entries — both are
        commits whose tree diffs against their first parent's tree.

        Returns the empty string when the commit has no changes for
        ``path`` (the file was not touched by the commit, or the
        per-file patch is empty for any other reason). Raises
        :class:`InvalidRefError` if ``sha`` does not resolve to a
        commit, and :class:`GitError` if computing the diff fails.
        """
        from src.core.operations import commit_file_diff_text

        return commit_file_diff_text(self, sha, path, context_lines)


    def read_file_content(
        self, path: str, *, staged: bool = False, sha: str | None = None,
    ) -> FileContent:
        """Read the selected version without decoding binary data or changing Git.

        Commit/stash selections read their tree; staged selections read the
        index; unstaged selections read the worktree. A deleted file uses its
        first-parent, HEAD, or index version respectively.
        """
        try:
            if sha is not None:
                try:
                    return FileContent(self._read_blob(path, sha))
                except KeyError:
                    parents = self.get_commit(sha).parents
                    if not parents:
                        raise GitError(f"File {path!r} does not exist in {sha!r}.") from None
                    return FileContent(self._read_blob(path, parents[0]), before_deletion=True)
            if staged:
                try:
                    return FileContent(self._read_blob(path, None))
                except KeyError:
                    if not self.head_info()[0]:
                        raise GitError(f"File {path!r} does not exist in the index.") from None
                    return FileContent(self._read_blob(path, "HEAD"), before_deletion=True)

            workdir = self.storage.workdir
            if workdir is None:
                raise GitError("Repository has no working directory.")
            root = Path(workdir).resolve()
            full_path = root / path
            if full_path.is_symlink() or not full_path.resolve().is_relative_to(root):
                raise GitError(f"Cannot preview a file outside the working directory: {path!r}")
            try:
                return FileContent(full_path.read_bytes())
            except FileNotFoundError:
                return FileContent(self._read_blob(path, None), before_deletion=True)
        except (pygit2.GitError, KeyError, ValueError, OSError) as exc:
            raise GitError(f"Cannot read {path!r}: {exc}") from exc

    def _read_blob(self, path: str, revision: str | None) -> bytes:
        if self.cli:
            oid = self.cli.resolve(revision) if revision is not None else None
            return self.cli.blob(oid, path)
        repo = self.repo
        if revision is None:
            index = repo.index
            index.read()
            if any(
                entry is not None and entry.path == path
                for stages in index.conflicts or () for entry in stages
            ):
                # Stage zero is absent for both deletions and unresolved conflicts.
                # Only a deleted file should fall back to its last committed bytes.
                raise GitError(f"Resolve the index conflict for {path!r} before previewing it.")
            blob = repo[index[path].id]
        else:
            blob = repo.revparse_single(revision).peel(pygit2.Commit).tree[path]
            if isinstance(blob, pygit2.Tree):
                # The previous file at this path was replaced by a directory.
                raise KeyError(path)
        if not isinstance(blob, pygit2.Blob):
            raise GitError(f"Cannot preview {path!r}: it is not a regular file.")
        return blob.data

    def get_workdir_diff_text(self, context_lines: int = 3) -> str:
        """Return the full unified diff of the working tree vs HEAD.

        Includes both staged and unstaged changes. Returns an empty
        string when the working tree is clean or the repository has
        no commits yet.
        """
        if self.cli:
            return (self.cli.text("diff", "--no-ext-diff", "--no-textconv", f"-U{context_lines}",
                                  "HEAD", "--") if self.head_info()[0] else "")
        if self.repo.head_is_unborn:
            return ""
        try:
            head_tree = self.repo.head.peel(pygit2.Commit).tree
        except (KeyError, pygit2.GitError, ValueError) as exc:
            raise GitError(f"Failed to resolve HEAD tree: {exc}") from exc
        staged = self.repo.diff(head_tree, context_lines=context_lines)
        unstaged = self.repo.diff(context_lines=context_lines)
        staged.merge(unstaged)
        return staged.patch or ""

    # ----- internals ---------------------------------------------------

    @staticmethod
    def _to_commit_info(commit: pygit2.Commit) -> CommitInfo:
        author = commit.author
        committer = commit.committer
        return CommitInfo(
            sha=str(commit.id),
            short_sha=str(commit.short_id),
            message=commit.message,
            author_name=author.name,
            author_email=author.email,
            author_time=author.time,
            committer_name=committer.name,
            committer_email=committer.email,
            committer_time=committer.time,
            parents=[str(p) for p in commit.parent_ids],
        )

    @staticmethod
    def _map_status(flag: int) -> FileStatus:
        """Translate a pygit2 status bitfield into a :class:`FileStatus`."""
        if flag & pygit2.GIT_STATUS_CONFLICTED:
            return FileStatus.CONFLICTED
        if flag & pygit2.GIT_STATUS_IGNORED:
            return FileStatus.IGNORED
        # Index flags take priority over worktree flags (matches ``git status``).
        if flag & pygit2.GIT_STATUS_INDEX_NEW:
            return FileStatus.NEW
        if flag & pygit2.GIT_STATUS_INDEX_RENAMED:
            return FileStatus.RENAMED
        if flag & pygit2.GIT_STATUS_INDEX_DELETED:
            return FileStatus.DELETED
        if flag & pygit2.GIT_STATUS_INDEX_TYPECHANGE:
            return FileStatus.TYPE_CHANGED
        if flag & pygit2.GIT_STATUS_INDEX_MODIFIED:
            return FileStatus.MODIFIED
        if flag & pygit2.GIT_STATUS_WT_NEW:
            return FileStatus.UNTRACKED
        if flag & pygit2.GIT_STATUS_WT_RENAMED:
            return FileStatus.RENAMED
        if flag & pygit2.GIT_STATUS_WT_DELETED:
            return FileStatus.DELETED
        if flag & pygit2.GIT_STATUS_WT_TYPECHANGE:
            return FileStatus.TYPE_CHANGED
        if flag & pygit2.GIT_STATUS_WT_MODIFIED:
            return FileStatus.MODIFIED
        # pygit2 reports GIT_STATUS_CURRENT (=0) for clean files; callers filter those out.
        return FileStatus.MODIFIED


__all__ = ["RepositoryManager", "unwrap"]

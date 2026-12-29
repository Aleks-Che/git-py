"""Read-only working-tree snapshots for background monitoring."""
from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pygit2

from src.core.exceptions import GitError
from src.core.repository import RepositoryManager
from src.core.status import UNSTAGED_FLAGS
from src.core.worktree_inventory import sibling_identity


@dataclass(frozen=True)
class WorktreeStatus:
    raw_status: dict[str, int]
    selected_version: tuple | None
    line_stats_version: tuple | None = None
    head: tuple[str | None, str | None] = (None, None)


@dataclass(frozen=True)
class WorktreeChanges:
    """A dirty sibling worktree, detached from its repository handle."""

    path: str
    branch: str | None
    head_sha: str | None
    count: int
    root_id: tuple[int, int, int] | None = None
    git_dir_id: tuple[int, int, int] | None = None

    @property
    def node_id(self) -> str:
        return f"WIP:{os.path.normcase(self.path)}"


def _other_worktree_paths(
    manager: RepositoryManager,
    error_callback: Callable[[str], None] | None = None,
) -> list[Path]:
    """List existing sibling checkouts, including the primary from a linked one."""
    if manager.cli:
        output = manager.cli.git("worktree", "list", "--porcelain", "-z")
        current = Path(manager.cli.workdir or manager.cli.path).resolve()
        paths = [Path(os.fsdecode(field[9:])) for field in output.split(b"\0")
                 if field.startswith(b"worktree ")]
        return [path for path in paths if path.resolve() != current and (path / ".git").exists()]
    primary = RepositoryManager()
    try:
        current = Path(manager.repo.workdir).resolve() if manager.repo.workdir else None
        git_dir = Path(manager.repo.path)
        common_file = git_dir / "commondir"
        common_dir = (
            (git_dir / common_file.read_text(encoding="utf-8").strip()).resolve()
            if common_file.exists() else git_dir
        )
        primary.open(str(common_dir))
        candidates = [primary.repo.workdir] if primary.repo.workdir else []
        for name in primary.repo.list_worktrees():
            try:
                candidates.append(primary.repo.lookup_worktree(name).path)
            except (pygit2.GitError, KeyError, OSError) as exc:
                if error_callback:
                    error_callback(f"Cannot read worktree {name}: {exc}")
    except (GitError, pygit2.GitError, OSError, ValueError) as exc:
        raise GitError(f"Cannot list worktrees: {exc}") from exc
    finally:
        primary.close()

    seen = {current}
    paths = []
    for candidate in candidates:
        path = Path(candidate)
        try:
            path = path.resolve()
            if path in seen or not (path / ".git").exists():
                continue
            seen.add(path)
            paths.append(path)
        except (OSError, ValueError) as exc:
            if error_callback:
                error_callback(f"Cannot read worktree {path}: {exc}")
    return paths


def find_branch_worktree(manager: RepositoryManager, branch_name: str) -> str | None:
    """Return another checkout using this local branch, whether clean or dirty.

    Only registration and HEAD are read; this does not scan or refresh indexes.
    The active checkout and detached HEADs never match a local branch.
    """
    def fail(message: str) -> None:
        raise GitError(message)

    return read_branch_worktrees(manager, fail).get(branch_name)


def read_branch_worktrees(
    manager: RepositoryManager,
    error_callback: Callable[[str], None] | None = None,
) -> dict[str, str]:
    """Map local branches to sibling checkout paths using HEAD, without status scans."""
    result = {}
    for path in _other_worktree_paths(manager, error_callback):
        sibling = RepositoryManager()
        try:
            sibling_identity(manager, path)
            sibling.open(str(path))
            if sibling.cli:
                _, branch = sibling.head_info()
                if branch and branch != "HEAD":
                    result[branch] = path.as_posix()
                continue
            target = sibling.repo.lookup_reference("HEAD").target
            if isinstance(target, str) and target.startswith("refs/heads/"):
                result[target[len("refs/heads/"):]] = path.as_posix()
        except (GitError, pygit2.GitError, OSError, ValueError, KeyError) as exc:
            if error_callback:
                error_callback(f"Cannot read worktree {path}: {exc}")
        finally:
            sibling.close()
    return result


def read_other_worktree_changes(
    manager: RepositoryManager,
    error_callback: Callable[[str], None] | None = None,
) -> list[WorktreeChanges]:
    """Read each sibling's HEAD and index, skipping clean or unavailable checkouts."""
    result = []
    for path in _other_worktree_paths(manager, error_callback):
        sibling = RepositoryManager()
        try:
            root_id, git_dir_id = sibling_identity(manager, path)
            sibling.open(str(path))
            snapshot = read_worktree_status(sibling, None, False, watch_line_stats=False)
            count = len(sibling.get_status_from_raw(snapshot.raw_status))
            if count:
                if sibling.cli:
                    head, branch = sibling.head_info()
                    if branch == "HEAD":
                        branch = None
                else:
                    repo = sibling.repo
                    head = None if repo.head_is_unborn else str(repo.head.target)
                    branch = None if repo.head_is_detached else repo.lookup_reference("HEAD").target
                    if branch and branch.startswith("refs/heads/"):
                        branch = branch[len("refs/heads/"):]
                result.append(WorktreeChanges(
                    path.as_posix(), branch, head, count, root_id, git_dir_id,
                ))
        except (GitError, pygit2.GitError, OSError, ValueError, KeyError) as exc:
            if error_callback:
                error_callback(f"Cannot read worktree {path}: {exc}")
        finally:
            sibling.close()
    return sorted(result, key=lambda entry: entry.path)


def read_conflict_state(
    manager: RepositoryManager, *, head_info: tuple[str | None, str | None] | None = None,
) -> dict | None:
    """Read operation context and index conflicts, including external Git work."""
    from src.core.operations import conflicting_paths, is_rebase_in_progress

    try:
        git_dir = Path(manager.storage.path)
        markers = {}
        for name in ("MERGE_HEAD", "REBASE_HEAD", "REVERT_HEAD", "CHERRY_PICK_HEAD",
                     "rebase-merge/msgnum", "rebase-apply/next"):
            try:
                markers[name] = (git_dir / name).read_text(encoding="utf-8").strip()
            except FileNotFoundError:
                pass
        paths = conflicting_paths(manager)
        context = {}
        if (git_dir / "rebase-apply").is_dir():
            from src.core.patch_series import read_patch_series

            # The apply backend is shared by git am and ordinary rebase.
            operation = "rebase"
            try:
                series = read_patch_series(manager)
                if series is not None:
                    operation = "am"
                    context["patch_series"] = series
                elif (git_dir / "rebase-apply" / "applying").exists():
                    operation = "am"
                    context["patch_series_error"] = (
                        "This series was started outside Git-Py. Finish it in the terminal."
                    )
            except GitError as exc:
                operation = "am"
                context["patch_series_error"] = str(exc)
        elif is_rebase_in_progress(manager):
            operation = "rebase"
            from src.core.interactive_rebase import read_interactive_rebase

            try:
                session = read_interactive_rebase(manager)
                if session is not None:
                    context["interactive_rebase"] = session
            except GitError as exc:
                # Never downgrade a damaged owned plan to plain 'rebase
                # --continue'. The sequencer still has an unverified todo.
                context["interactive_rebase_error"] = str(exc)
        elif markers.get("MERGE_HEAD"):
            operation = "merge"
            context["source"] = markers["MERGE_HEAD"].splitlines()[0]
        elif markers.get("REVERT_HEAD"):
            operation = "revert"
            context = {"sha": markers["REVERT_HEAD"], "auto_commit": True}
        elif markers.get("CHERRY_PICK_HEAD"):
            operation = "cherry-pick"
        elif paths:
            operation = "conflict"
        else:
            return None
        head, target = head_info or manager.head_info()
        if target == "HEAD":
            target = None
        if operation == "merge":
            context["target"] = target
        return {
            "operation": operation, "conflicting_paths": paths, "in_progress": True,
            "identity": (head, target, tuple(sorted(markers.items()))), **context,
        }
    except (pygit2.GitError, OSError, KeyError, ValueError) as exc:
        raise GitError(f"Cannot read Git operation state: {exc}") from exc


def _file_version(path: Path) -> tuple | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    return info.st_mtime_ns, info.st_ctime_ns, info.st_size, info.st_ino


def read_worktree_status(
    manager: RepositoryManager, selected_path: str | None, staged: bool, *,
    watch_line_stats: bool = True,
) -> WorktreeStatus:
    """Read status and the selected file's version without changing staged content."""
    try:
        repo = manager.storage
        head, branch = manager.head_info()
        if head and not (Path(repo.path) / "index").exists():
            raise GitError("Git index does not exist.")
        if not manager.cli:
            repo.index.read(force=True)
        raw_status = manager.get_raw_status()
        version = None
        if selected_path is not None:
            if manager.cli:
                indexed = manager.cli.git("ls-files", "--stage", "-z", "--", selected_path)
            else:
                try:
                    entry = repo.index[selected_path]
                    indexed = (str(entry.id), entry.mode)
                except KeyError:
                    indexed = None
            disk = None
            if not staged and repo.workdir:
                try:
                    stat = (Path(repo.workdir) / selected_path).stat()
                    disk = (stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino)
                except FileNotFoundError:
                    pass
            version = (selected_path, staged, head, indexed, disk)
        line_version = None
        if watch_line_stats and raw_status and repo.workdir:
            root = Path(repo.workdir)
            # A second edit can change the total without changing any status flag.
            files = tuple(
                (path, _file_version(root / path))
                for path, flag in raw_status.items() if flag & UNSTAGED_FLAGS
            )
            line_version = (head, _file_version(Path(repo.path) / "index"), files)
        return WorktreeStatus(raw_status, version, line_version, (head, branch))
    except (pygit2.GitError, OSError, KeyError, ValueError) as exc:
        raise GitError(f"Cannot read working-tree status: {exc}") from exc

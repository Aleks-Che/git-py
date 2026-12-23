"""Read-only inventory and per-checkout WIP previews for the worktree manager."""
from __future__ import annotations

import os
import stat
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from src.core.exceptions import GitError
from src.core.repository import RepositoryManager
from src.core.sha256_repository import _git

if TYPE_CHECKING:
    from src.core.worktree_status import WorktreeChanges

_Identity = tuple[int, int, int]
_OUTPUT_LIMIT = 4 * 1024 * 1024
_MAX_CHANGES = 50_000
_OPERATIONS = {
    "rebase-apply": "rebase/am", "rebase-merge": "rebase", "REBASE_HEAD": "rebase",
    "MERGE_HEAD": "merge", "CHERRY_PICK_HEAD": "cherry-pick", "REVERT_HEAD": "revert",
    "sequencer": "sequencer", "BISECT_LOG": "bisect", "BISECT_START": "bisect",
    "index.lock": "index locked", "HEAD.lock": "HEAD locked",
}


@dataclass(frozen=True)
class WorktreeInfo:
    path: str
    branch: str | None = None
    sha: str = ""
    is_main: bool = False
    is_current: bool = False
    locked: bool = False
    lock_reason: str = ""
    missing: bool = False
    prunable: bool = False
    prune_reason: str = ""
    error: str = ""
    git_dir: str = ""
    common_dir: str = ""
    root_id: _Identity | None = None
    git_dir_id: _Identity | None = None
    count: int = -1  # Uninspected is never clean.
    ignored: bool = False
    operation: str = ""

    @property
    def dirty(self) -> bool:
        return self.count > 0

    @property
    def detached(self) -> bool:
        return self.branch is None and bool(self.sha)

    @property
    def available(self) -> bool:
        return not (self.missing or self.prunable or self.error)

    @property
    def clean(self) -> bool:
        return self.available and self.count == 0 and not self.ignored and not self.operation


@dataclass(frozen=True)
class WorktreeBranch:
    name: str
    sha: str
    path: str | None = None


@dataclass(frozen=True)
class WorktreeInventory:
    worktrees: tuple[WorktreeInfo, ...]
    branches: tuple[WorktreeBranch, ...]
    common_dir: str


@dataclass(frozen=True)
class WorktreeFile:
    path: str
    staged: bool
    status: str
    root_id: _Identity | None = field(default=None, repr=False)
    git_dir_id: _Identity | None = field(default=None, repr=False)


def _read_pointer(file: Path, prefix: bytes = b"") -> Path:
    info = file.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > 64 * 1024:
        raise GitError(f"Invalid worktree metadata at {file}.")
    raw = file.read_bytes().rstrip(b"\r\n")
    if not raw.startswith(prefix) or raw == prefix or b"\0" in raw:
        raise GitError(f"Invalid worktree pointer at {file}.")
    return Path(os.path.abspath(file.parent / os.fsdecode(raw[len(prefix):])))


def _common_dir(admin: Path) -> Path:
    pointer = admin / "commondir"
    if pointer.exists():
        return _read_pointer(pointer).resolve(strict=True)
    return admin.resolve(strict=True)


def common_git_dir(manager: RepositoryManager) -> str:
    """Canonical shared directory, also when the active checkout is linked."""
    try:
        return str(_common_dir(Path(manager.storage.path)))
    except (OSError, ValueError, RuntimeError) as exc:
        raise GitError(f"Cannot locate the common Git directory: {exc}") from exc


def _identity(directory: Path) -> _Identity:
    info = directory.lstat()
    if (not stat.S_ISDIR(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise GitError(f"Expected a worktree directory without redirection: {directory}")
    # Unix ctime changes whenever a child is added or removed.
    birth = getattr(info, "st_birthtime_ns", info.st_ctime_ns if os.name == "nt" else 0)
    return info.st_dev, info.st_ino, birth


def _locate(row: WorktreeInfo, *, check_operation: bool = True) -> WorktreeInfo:
    """Check both directions of the Git registration before touching a checkout."""
    root = Path(row.path)
    common = Path(row.common_dir)
    root_id = _identity(root)
    dot_git = root / ".git"
    admin = dot_git if dot_git.is_dir() else _read_pointer(dot_git, b"gitdir: ")
    git_dir_id = _identity(admin)
    if row.is_main:
        valid = admin.resolve(strict=True) == common
    else:
        valid = (
            admin.resolve(strict=True).parent == common / "worktrees"
            and _read_pointer(admin / "gitdir") == dot_git
            and _common_dir(admin) == common
        )
    if not valid or not (admin / "HEAD").is_file():
        raise GitError(f"The registration for {root} does not match the repository.")
    operation = ""
    if check_operation:
        operation = next(
            (name for marker, name in _OPERATIONS.items() if (admin / marker).exists()), "",
        )
    return replace(
        row, git_dir=str(admin), root_id=root_id, git_dir_id=git_dir_id, operation=operation,
    )


def sibling_identity(manager: RepositoryManager, path: Path) -> tuple[_Identity, _Identity]:
    """Verify a graph/checkout candidate without a Git process or an index scan."""
    common = common_git_dir(manager)
    row = WorktreeInfo(path=str(path), common_dir=common, is_main=path / ".git" == Path(common))
    try:
        located = _locate(row, check_operation=False)
    except (OSError, RuntimeError, ValueError) as exc:
        raise GitError(f"Cannot identify worktree {path}: {exc}") from exc
    return located.root_id, located.git_dir_id


def _run(
    admin: str, root: str | None, *args: str, allowed: tuple[int, ...] = (0,),
) -> bytes:
    location = [f"--git-dir={admin}"]
    if root:
        location.append(f"--work-tree={root}")
    data = _git(
        root or admin, [
            *location, "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false", *args,
        ], allowed=allowed, timeout=20, output_limit=_OUTPUT_LIMIT, env={
            "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "", "GIT_TERMINAL_PROMPT": "0",
            "GIT_NO_REPLACE_OBJECTS": "1",
        },
    )
    if len(data) > _OUTPUT_LIMIT:
        raise GitError("Worktree output exceeds the 4 MiB preview limit.")
    return data


def _registrations(manager: RepositoryManager) -> list[WorktreeInfo]:
    repo = manager.storage
    common = common_git_dir(manager)
    current = Path(repo.workdir).resolve() if repo.workdir else None
    output = _run(repo.path, repo.workdir, "worktree", "list", "--porcelain", "-z")
    if not output.endswith(b"\0\0"):
        raise GitError("Incomplete worktree inventory.")
    rows = []
    for index, record in enumerate(output[:-2].split(b"\0\0")):
        props = {}
        for token in record.split(b"\0"):
            key, _, value = token.partition(b" ")
            props[key] = os.fsdecode(value)
        path = Path(props.get(b"worktree", ""))
        if not path.is_absolute():
            raise GitError("Invalid path in Git worktree inventory.")
        branch = props.get(b"branch", "").removeprefix("refs/heads/") or None
        sha = props.get(b"HEAD", "")
        row = WorktreeInfo(
            path=str(path), branch=branch, sha=sha if sha.strip("0") else "",
            is_main=index == 0, is_current=path == current, common_dir=common,
            locked=b"locked" in props, lock_reason=props.get(b"locked", ""),
            prunable=b"prunable" in props, prune_reason=props.get(b"prunable", ""),
        )
        try:
            if b"bare" in props:
                raise GitError("Bare repository without a checkout.")
            if not path.exists():
                row = replace(row, missing=True)
            else:
                row = _locate(row)
        except (GitError, OSError, ValueError, RuntimeError) as exc:
            row = replace(row, error=str(exc))
        rows.append(row)
    if current and not any(
        row.is_current and row.git_dir and Path(row.git_dir) == Path(repo.path) for row in rows
    ):
        raise GitError("The active worktree no longer matches the repository.")
    return rows


def _disable_filters(row: WorktreeInfo) -> list[str]:
    # Even status can otherwise launch an external clean/process filter.
    raw = _run(
        row.git_dir, row.path, "config", "-z", "--name-only", "--get-regexp",
        r"^filter\..*\.(clean|process)$", allowed=(0, 1),
    )
    args = []
    for driver in sorted({os.fsdecode(key).rsplit(".", 1)[0] for key in raw.split(b"\0") if key}):
        args.extend(("-c", f"{driver}.process=", "-c", f"{driver}.clean=",
                     "-c", f"{driver}.required=false"))
    return args


def _check_index(row: WorktreeInfo) -> None:
    try:
        info = (Path(row.git_dir) / "index").lstat()
    except FileNotFoundError as exc:
        if not row.sha:  # A new empty repository need not have an index yet.
            return
        raise GitError("Git index does not exist.") from exc
    except OSError as exc:
        raise GitError(f"Cannot read the Git index: {exc}") from exc
    if not stat.S_ISREG(info.st_mode):
        raise GitError("The Git index is not a regular file.")


def _files(row: WorktreeInfo, filters: list[str]) -> tuple[tuple[WorktreeFile, ...], bool]:
    _check_index(row)
    data = _run(
        row.git_dir, row.path, *filters, "status", "--porcelain=v1", "-z", "--no-renames",
        "--no-ahead-behind", "--untracked-files=all", "--ignored=matching",
        "--ignore-submodules=none",
    )
    if data and not data.endswith(b"\0"):
        raise GitError("Incomplete worktree status.")
    files = []
    ignored = False
    for record in data.split(b"\0")[:-1]:
        if len(record) < 4 or record[2:3] != b" ":
            raise GitError("Invalid worktree status entry.")
        xy = record[:2].decode("ascii")
        path = os.fsdecode(record[3:])
        if xy == "!!":
            ignored = True
            continue
        if xy == "??":
            xy = " ?"
        elif "U" in xy or xy in ("DD", "AA"):
            xy = " U"
        for staged, status in ((True, xy[0]), (False, xy[1])):
            if status == " ":
                continue
            if status not in "MADTU?":
                raise GitError(f"Unknown worktree status: {xy!r}.")
            files.append(WorktreeFile(path, staged, status, row.root_id, row.git_dir_id))
            if len(files) > _MAX_CHANGES:
                raise GitError("Too many worktree changes to inspect safely.")
    return tuple(files), ignored


def list_worktrees(
    manager: RepositoryManager, *, inspect: bool = True, inspect_path: str | None = None,
) -> list[WorktreeInfo]:
    """Include the main and active checkout, clean, locked and broken registrations."""
    try:
        rows = _registrations(manager)
        if not inspect:
            return rows
        for index, row in enumerate(rows):
            if not row.available or (inspect_path and Path(row.path) != Path(inspect_path)):
                continue
            try:
                files, ignored = _files(row, _disable_filters(row))
                if _locate(row) != row:
                    raise GitError("Worktree changed during inspection. Refresh and try again.")
                rows[index] = replace(row, count=len({f.path for f in files}), ignored=ignored)
            except (GitError, OSError, ValueError, RuntimeError) as exc:
                rows[index] = replace(row, error=str(exc))
        return rows
    except (OSError, ValueError, RuntimeError) as exc:
        raise GitError(f"Cannot list worktrees: {exc}") from exc


def read_worktree_inventory(manager: RepositoryManager) -> WorktreeInventory:
    """Snapshot all local branches, including occupancy by unavailable worktrees."""
    rows = list_worktrees(manager)
    occupied = {row.branch: row.path for row in rows if row.branch}
    repo = manager.storage
    raw = _run(
        repo.path, repo.workdir, "for-each-ref", "--sort=refname",
        "--format=%(refname:strip=2)%00%(objectname)", "refs/heads/",
    )
    branches = []
    for line in raw.splitlines():
        name, _, oid = line.partition(b"\0")
        if not oid:
            raise GitError("Incomplete local branch inventory.")
        branch = os.fsdecode(name)
        branches.append(WorktreeBranch(branch, os.fsdecode(oid), occupied.get(branch)))
    return WorktreeInventory(tuple(rows), tuple(branches), rows[0].common_dir)


def _checked(
    manager: RepositoryManager, expected: WorktreeInfo | WorktreeChanges,
) -> WorktreeInfo:
    matches = [
        row for row in list_worktrees(manager, inspect=False)
        if Path(row.path) == Path(expected.path)
    ]
    if len(matches) != 1 or not matches[0].available:
        raise GitError("This worktree is no longer available. Refresh and try again.")
    row = matches[0]
    if isinstance(expected, WorktreeInfo):
        matches_location = (
            expected.available and row.common_dir == expected.common_dir
            and row.git_dir == expected.git_dir and row.git_dir_id == expected.git_dir_id
            and row.root_id == expected.root_id
        )
        sha = expected.sha
    else:
        matches_location = (
            not row.is_current and row.root_id == expected.root_id
            and row.git_dir_id == expected.git_dir_id
        )
        sha = expected.head_sha or ""
    if not matches_location or expected.branch != row.branch or sha != row.sha:
        raise GitError("Worktree or HEAD changed. Refresh and try again.")
    _check_index(row)
    return row


def validate_worktree(
    manager: RepositoryManager, info: WorktreeInfo | WorktreeChanges,
) -> None:
    """Refuse replaced folders, a foreign Git directory or a stale branch snapshot."""
    _checked(manager, info)


def read_worktree_files(
    manager: RepositoryManager, info: WorktreeInfo | WorktreeChanges,
) -> tuple[WorktreeFile, ...]:
    """List each visible side separately, excluding ignored files."""
    row = _checked(manager, info)
    files, _ = _files(row, _disable_filters(row))
    validate_worktree(manager, row)
    return files


def read_worktree_diff(
    manager: RepositoryManager, info: WorktreeInfo | WorktreeChanges, file: WorktreeFile,
) -> str:
    """Compare HEAD to the index or the index to disk, scoped to a listed path."""
    row = _checked(manager, info)
    filters = _disable_filters(row)
    files, _ = _files(row, filters)
    if file not in files:
        raise GitError("The selected worktree file changed. Refresh and try again.")
    args = [
        *filters, "-c", "core.quotePath=false", "diff", "--no-ext-diff", "--no-textconv",
        "--no-color", "--no-renames", "--no-relative", "--submodule=short",
        "--ignore-submodules=none",
    ]
    allowed = (0,)
    if file.status == "?":
        entry = Path(row.path) / file.path
        try:
            if not stat.S_ISREG(entry.lstat().st_mode) or not entry.resolve().is_relative_to(
                Path(row.path).resolve(),
            ):
                raise GitError("Preview is unavailable for a nested repository or special file.")
        except (OSError, RuntimeError, ValueError) as exc:
            raise GitError(f"Cannot preview {file.path}: {exc}") from exc
        args.extend(("--no-index", "--", os.devnull, file.path))
        allowed = (0, 1)
    else:
        if file.staged:
            args.append("--cached")
        args.extend(("--", file.path))
    data = _run(row.git_dir, row.path, *args, allowed=allowed)
    validate_worktree(manager, row)
    if b"\0" in data:
        return f"Binary file {file.path} differs.\n"
    return data.decode("utf-8", "replace")

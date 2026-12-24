"""Verify an upstream fetch once and integrate only the reviewed pair of tips."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory

import pygit2

from src.core.exceptions import DirtyWorkTreeError, GitError, RebaseConflictError
from src.core.remote_targets import RemoteTargets, remote_targets
from src.core.repository import RepositoryManager
from src.core.worktree_inventory import WorktreeInfo, _locate, common_git_dir, list_worktrees
from src.core.worktree_operations import _verify_file, _windows_delete_check, common_worktree_lock

_STALE = "Pull preview is out of date. Review the current branch and upstream again."
_UNSUPPORTED = "Cannot safely rebase this history. Choose Merge."
_LOCAL_FILES = "Rebase may overwrite local files. Move them first."
_MARKER = "rebase-merge/git-py-pull"


@dataclass(frozen=True)
class PullPreview:
    repository: str
    branch: str
    remote: str
    upstream: str
    head: str
    fetched: str
    ahead: int
    behind: int
    rebase_error: str = ""
    # Do not expose configured URLs (possibly containing credentials) in repr.
    _targets: RemoteTargets | None = field(default=None, repr=False)
    _checkout: WorktreeInfo | None = field(default=None, repr=False)
    _previous_tracking: str = field(default="", repr=False)


@contextmanager
def _checkout(repo: RepositoryManager | pygit2.Repository):
    try:
        if isinstance(repo, RepositoryManager) and repo.cli:
            raise GitError("Pull is unavailable for SHA-256. Use the repository terminal.")
        if repo.is_bare:
            raise GitError("Pull requires a working directory.")
        manager = repo if isinstance(repo, RepositoryManager) else RepositoryManager(repo.workdir)
        try:
            with common_worktree_lock(manager):
                yield manager
        finally:
            if manager is not repo:
                manager.close()
                repo.index.read(force=True)
    except (OSError, KeyError, ValueError, TypeError, pygit2.GitError) as exc:
        raise GitError(f"Cannot verify or apply Pull: {exc}") from exc


def _local_context(manager: RepositoryManager) -> tuple[WorktreeInfo, str, str]:
    repo = manager.repo
    if repo.head_is_unborn or repo.head_is_detached:
        raise GitError("Check out a local branch with commits before pulling.")
    admin = Path(repo.path)
    common = Path(common_git_dir(manager))
    checkout = _locate(WorktreeInfo(
        str(Path(repo.workdir)), common_dir=str(common), is_main=admin == common,
    ), check_operation=False)
    if (Path(checkout.git_dir) != admin or repo.state() or any(
        os.path.lexists(admin / name) for name in (
            "index.lock", "HEAD.lock", "BISECT_LOG", "BISECT_START", "sequencer",
            "MERGE_AUTOSTASH", "AUTOSTASH",
        )
    )):
        raise GitError("Finish the current Git operation before pulling.")
    ref = repo.head.name
    if not ref.startswith("refs/heads/") or repo.lookup_reference("HEAD").target != ref:
        raise GitError("Check out a direct local branch before pulling.")
    if any(os.path.lexists(common / lock) for lock in (ref + ".lock", "packed-refs.lock")):
        raise GitError("Git has locked the branch. Finish the other operation first.")
    return checkout, str(repo.head.target), ref


def _context(manager: RepositoryManager) -> tuple[WorktreeInfo, str, RemoteTargets]:
    checkout, head, ref = _local_context(manager)
    target = remote_targets(manager)
    if ref != f"refs/heads/{target.branch}":
        raise GitError(_STALE)
    if not target.fetch or not target.upstream:
        raise GitError(
            f"No upstream branch configured for {target.branch}. Set upstream with git branch "
            "--set-upstream-to or configure remote tracking."
        )
    if (target.fetch.startswith("-") or not pygit2.reference_is_valid_name(_tracking(target))
            or not manager.repo.remotes[target.fetch].url):
        raise GitError("Configure a valid upstream remote before pulling.")
    return checkout, head, target


def _tracking(target: RemoteTargets) -> str:
    return f"refs/remotes/{target.fetch}/{target.upstream}"


def _tracking_tip(repo: pygit2.Repository, target: RemoteTargets) -> str:
    try:
        ref = repo.lookup_reference(_tracking(target))
    except KeyError:
        return ""
    if not isinstance(ref.target, pygit2.Oid) or not isinstance(repo[ref.target], pygit2.Commit):
        raise GitError("Pull requires a direct remote-tracking branch pointing to a commit.")
    return str(ref.target)


def _fetch_version(path: Path) -> tuple[int, int, int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
        raise GitError("Cannot verify a redirected FETCH_HEAD.")
    return info.st_ino, info.st_mtime_ns, info.st_ctime_ns


def _clean(repo: pygit2.Repository) -> None:
    from src.core.operations import _dirty_paths

    repo.index.read(force=True)
    if repo.index.conflicts or _dirty_paths(repo):
        raise DirtyWorkTreeError("Commit or stash staged and unstaged changes before pulling.")


def _hidden_entries(manager: RepositoryManager) -> bool:
    """Public IndexEntry omits libgit2's VALID, SKIP_WORKTREE and INTENT_TO_ADD."""
    index = manager.repo.index
    try:
        get_entry, null = pygit2.C.git_index_get_byindex, pygit2.ffi.NULL
        handle = index._index
    except AttributeError:
        # A build without the CFFI index bindings needs Git for this guard.
        from src.core.rebase_plan import _run

        flags = _run(manager, "ls-files", "-v", "-z")
        return any(entry and not entry.startswith(b"H ") for entry in flags.split(b"\0"))
    for i in range(len(index)):
        entry = get_entry(handle, i)
        if entry == null or entry.flags & 0x8000 or entry.flags_extended & 0x6000:
            return True
    return False


def _safe_update(manager: RepositoryManager, branch: str, target: str, action: str) -> None:
    from src.core.operations import ensure_safe_tree_update

    ensure_safe_tree_update(manager, target, action)
    if (Path(common_git_dir(manager)) / "worktrees").is_dir():
        for row in list_worktrees(manager, inspect=False):
            if (not row.is_current and row.branch
                    and os.path.normcase(f"refs/heads/{row.branch}") == os.path.normcase(branch)):
                raise GitError(f"Cannot {action}: branch is also in use at {row.path}.")
    # Status cannot guarantee cleanliness for assume-unchanged or skip-worktree.
    if _hidden_entries(manager):
        raise DirtyWorkTreeError(
            f"Cannot {action}: check conflicts, assume-unchanged or skip-worktree flags first."
        )


def restore_pull(
    repo: RepositoryManager, branch: str, expected: str, target: str, action: str,
) -> None:
    """Undo or redo only the reviewed checkout. Remotes may be offline or removed."""
    from src.core.operations import reset

    with _checkout(repo) as manager:
        before = _local_context(manager)
        if before[2] != branch:
            raise GitError(f"Cannot {action}: HEAD is on a different branch.")
        if before[1] != expected:
            raise GitError(f"Cannot {action}: HEAD has moved since the operation ran.")
        if (len(target) != 40
                or not isinstance(manager.repo[pygit2.Oid(hex=target)], pygit2.Commit)):
            raise GitError(f"Cannot {action}: the saved commit is unavailable.")
        _safe_update(manager, branch, target, action)
        if _local_context(manager) != before:
            raise GitError(_STALE)
        reset(manager, target, mode="hard")


def _replay_paths(manager: RepositoryManager, head: str, fetched: str) -> set[str]:
    """Include intermediate versions of paths that are absent from both tips."""
    from src.core.rebase_plan import _run

    flags = ("--raw", "-z", "--no-renames", "--no-ext-diff", "--no-textconv",
             "--ignore-submodules=none")
    changes = _run(manager, "diff", *flags, head, fetched, "--")
    changes += _run(
        manager, "log", "--format=", "--no-show-signature", *flags, f"{fetched}..{head}", "--",
    )
    paths = set()
    records = iter(changes.split(b"\0"))
    for header in records:
        if not header:
            continue
        name = next(records, b"")
        modes = header.removeprefix(b":").split()[:2]
        if (not name or len(modes) != 2 or not header.startswith(b":")
                or set(modes) - {b"000000", b"100644", b"100755"}):
            raise GitError(_UNSUPPORTED)
        paths.add(os.fsdecode(name))
    return paths


def _obstructed(repo: pygit2.Repository, paths: set[str]) -> bool:
    from src.core.operations import _untracked_tree_collision

    destinations = {os.path.normcase(name).replace("\\", "/") for name in paths}
    directories = {p[:i] for p in destinations for i, char in enumerate(p) if char == "/"}
    for path, status in repo.status(untracked_files="all", ignored=True).items():
        if status & (pygit2.GIT_STATUS_WT_NEW | pygit2.GIT_STATUS_IGNORED):
            if _untracked_tree_collision(repo, path, destinations, directories):
                return True
    return False


def _rebase_issue(manager: RepositoryManager, head: str, fetched: str, old: str, ahead: int) -> str:
    """Only replay unpublished linear work, including any intermediate checkout paths."""
    from src.core.rebase_plan import _run

    repo = manager.repo
    if not shutil.which("git"):
        return "Rebase requires Git in PATH. Choose Merge."
    if repo.is_shallow or (Path(common_git_dir(manager)) / "info/grafts").exists():
        return _UNSUPPORTED
    interval = f"{fetched}..{head}"
    if _run(manager, "rev-list", "--merges", "-1", interval, "--").strip():
        return "Rebase would flatten merge commits. Choose Merge."
    # A forced upstream update can hide a previously published local tip.
    private = _run(
        manager, "rev-list", "--count", interval, "--not", "--remotes", *([old] if old else []),
        "--",
    )
    if int(private) != ahead:
        return "Rebase would rewrite published commits. Choose Merge."
    paths = _replay_paths(manager, head, fetched)
    if _obstructed(repo, paths):
        return _LOCAL_FILES
    for row in _run(manager, "ls-files", "-v", "--stage", "-z").split(b"\0"):
        if not row:
            continue
        meta, name = row.split(b"\t", 1)
        flag, _, oid, stage = meta.split()
        if flag != b"H" or stage != b"0":
            return _LOCAL_FILES
        if os.fsdecode(name) in paths:
            path = Path(repo.workdir) / os.fsdecode(name)
            try:
                _windows_delete_check(path)
                _verify_file(path, oid)
            except (OSError, GitError):
                return _LOCAL_FILES
    return ""


def _preview(
    manager: RepositoryManager, checkout: WorktreeInfo, head: str, target: RemoteTargets,
    fetched: str, old: str,
) -> PullPreview:
    repo = manager.repo
    local, remote = pygit2.Oid(hex=head), pygit2.Oid(hex=fetched)
    ahead, behind = repo.ahead_behind(local, remote)
    if ahead and behind and repo.merge_base(local, remote) is None:
        raise GitError("Cannot pull histories without a common ancestor.")
    if behind:
        _safe_update(manager, f"refs/heads/{target.branch}", fetched, "pull")
    issue = ""
    if ahead and behind:
        try:
            issue = _rebase_issue(manager, head, fetched, old, ahead)
        except GitError:
            issue = _UNSUPPORTED
    return PullPreview(
        str(Path(repo.workdir).resolve()), target.branch, target.fetch, target.upstream,
        head, fetched, ahead, behind, issue, target, checkout, old,
    )


def prepare_pull(
    repo: RepositoryManager | pygit2.Repository,
    remote_name: str | None = None,
    refspec: str | None = None,
    callbacks: pygit2.RemoteCallbacks | None = None,
    ssh_key_path: str | None = None,
) -> PullPreview:
    """Fetch one configured upstream; leave local HEAD, index and worktree intact."""
    from src.core.operations import fetch

    with _checkout(repo) as manager:
        checkout, head, target = _context(manager)
        source = f"refs/heads/{target.upstream}"
        mapping = f"{source}:{_tracking(target)}"
        if (remote_name not in (None, target.fetch)
                or refspec not in (None, source, target.upstream, mapping, "+" + mapping)):
            raise GitError(
                f"Pull must fetch the configured upstream {target.fetch}/{target.upstream}."
            )
        _clean(manager.repo)
        old = _tracking_tip(manager.repo, target)
        path = Path(manager.repo.path) / "FETCH_HEAD"
        before = _fetch_version(path)
        fetch(repo, target.fetch, ["+" + mapping], callbacks=callbacks, ssh_key_path=ssh_key_path)
        current, tip, upstream = _context(manager)
        if current != checkout or head != tip:
            raise GitError("HEAD changed while fetching. Pull stopped before merging.")
        if upstream != target:
            raise GitError("Upstream changed while fetching. Pull stopped before merging.")
        oid = _tracking_tip(manager.repo, target)
        if not oid or _fetch_version(path) in (None, before):
            raise GitError(f"Fetch did not update {_tracking(target)}. Nothing was merged.")
        with path.open("rb") as stream:
            if stream.read(len(oid) + 1) != oid.encode("ascii") + b"\t":
                raise GitError(f"Cannot verify the fetched branch {_tracking(target)}.")
        _clean(manager.repo)
        return _preview(manager, checkout, head, target, oid, old)


def _check_strategy(strategy: str) -> None:
    if strategy not in ("ff-only", "merge", "rebase"):
        raise GitError("Choose a Pull strategy: ff-only, merge or rebase.")


def _check_preview(manager: RepositoryManager, preview: PullPreview) -> None:
    checkout, head, target = _context(manager)
    if ((checkout, head, target) != (preview._checkout, preview.head, preview._targets)
            or _tracking_tip(manager.repo, target) != preview.fetched):
        raise GitError(_STALE)


def apply_pull(
    repo: RepositoryManager | pygit2.Repository, preview: PullPreview, strategy: str,
) -> bool:
    """Integrate the inspected tips without fetching. True means a merge commit was made."""
    from src.core.operations import merge_branch

    _check_strategy(strategy)
    with _checkout(repo) as manager:
        _check_preview(manager, preview)
        _clean(manager.repo)
        current = _preview(
            manager, preview._checkout, preview.head, preview._targets, preview.fetched,
            preview._previous_tracking,
        )
        if current != preview:
            raise GitError(_STALE)
        if not preview.behind:
            return False
        if preview.ahead and strategy == "ff-only":
            raise GitError("Fast-forward only requires linear history. Choose Merge or Rebase.")
        if preview.ahead and strategy == "rebase":
            if preview.rebase_error:
                raise GitError(preview.rebase_error)
            _rebase(manager, preview)
            return False
        _check_preview(manager, preview)
        return merge_branch(
            repo, preview.fetched,
            message=f"Merge {preview.remote}/{preview.upstream} into {preview.branch}",
        )


def _pause_state(git, *, action: str = "") -> str:
    """Bind Continue/Abort to the original branch, todo, index and conflict set."""
    from src.core.interactive_rebase import _index, _read, _safe_info, _save

    marker = git.admin / _MARKER
    _safe_info(git.folder, directory=True)
    repo = git.repo.repo
    branch = _read(git.folder / "head-name").strip().decode()
    original = _read(git.folder / "orig-head").strip().decode("ascii")
    onto = _read(git.folder / "onto").strip().decode("ascii")
    stopped = _read(git.folder / "stopped-sha").strip().decode("ascii")
    if (not branch.startswith("refs/heads/") or not repo.head_is_detached
            or str(repo.lookup_reference(branch).target) != original):
        raise GitError(_STALE)
    # Rebase's control files can contain commands. Refuse newly inserted
    # steps and changed options before invoking Git, including after restart.
    digest = hashlib.sha256()
    for path in sorted(git.folder.iterdir()):
        if path != marker:
            digest.update(os.fsencode(path.name) + b"\0" + hashlib.sha256(_read(path)).digest())
    head = str(repo.head.target)
    if not action:
        files, index = _index(git)
        _save(marker, json.dumps([head, digest.hexdigest(), index, files]).encode())
        return stopped

    saved_head, control, saved_index, files = json.loads(_read(marker))
    if (head, digest.hexdigest()) != (saved_head, control):
        raise GitError("Pull rebase changed. Inspect it in the repository terminal.")
    remaining, index = _index(git, files)
    if remaining and action != "--abort":
        raise GitError("Resolve and stage all conflicts before continuing the pull.")
    if (index != saved_index or set(remaining).difference(files)
            or _obstructed(repo, _replay_paths(git.repo, original, onto))):
        raise DirtyWorkTreeError("Preserve edits outside the pull conflicts first.")
    unstaged = (pygit2.GIT_STATUS_WT_MODIFIED | pygit2.GIT_STATUS_WT_DELETED
                | pygit2.GIT_STATUS_WT_TYPECHANGE | pygit2.GIT_STATUS_WT_RENAMED)
    for name, status in repo.status().items():
        if status & unstaged and (action != "--abort" or name not in files):
            raise DirtyWorkTreeError("Preserve unstaged changes before resuming the pull.")
    return stopped


def _rebase_process(
    manager: RepositoryManager, args: list[str], preview: PullPreview | None = None,
) -> subprocess.CompletedProcess[str]:
    from src.core.interactive_rebase import _Git

    repo = manager.repo
    git = _Git(manager)
    options = []
    for name, default in (("user.name", "git-py"), ("user.email", "git-py@localhost")):
        if not any(repo.config.get_multivar(name)):
            options.extend(("-c", f"{name}={default}"))
    env = {**git.env, "GIT_EDITOR": "true", "GIT_MERGE_AUTOEDIT": "no"}
    with TemporaryDirectory(prefix="git-py-pull-") as hooks:
        options.extend(("-c", f"core.hooksPath={Path(hooks).as_posix()}"))
        if preview is not None:
            _check_preview(manager, preview)
            _clean(repo)
            stopped = ""
        else:
            stopped = _pause_state(git, action=args[0])
        try:
            result = git.run([*options, "rebase", *args], env=env, timeout=300)
        except subprocess.TimeoutExpired as exc:
            raise GitError("Pull rebase timed out. Check the current Git operation.") from exc
        finally:
            repo.index.read(force=True)
            if git.folder.is_dir():
                _pause_state(git)
        if stopped and not result.returncode and not git.folder.exists():
            git._cleanup_marker(stopped, options)
    return subprocess.CompletedProcess(
        result.args, result.returncode,
        result.stdout.decode("utf-8", "replace"), result.stderr.decode("utf-8", "replace"),
    )


def _rebase(manager: RepositoryManager, preview: PullPreview) -> None:
    from src.core.operations import conflicting_paths
    from src.core.rebase_plan import _head

    if _head(manager) != (preview.branch, preview.head):
        raise GitError(_STALE)
    marker = Path(manager.repo.path) / _MARKER
    result = _rebase_process(manager, [
        "--merge", "--no-autostash", "--no-autosquash", "--no-update-refs",
        "--no-rebase-merges", "--no-fork-point", "--no-gpg-sign", "--no-rerere-autoupdate",
        "--reapply-cherry-picks", "--keep-empty", "--empty=keep", preview.fetched,
    ], preview)
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        if marker.exists() and conflicting_paths(manager):
            raise RebaseConflictError(
                f"Pull rebase stopped with conflicts. Resolve or abort.\n{detail}"
            )
        raise GitError(f"Pull rebase failed: {detail}")


def is_pull_rebase(repo: RepositoryManager | pygit2.Repository) -> bool:
    storage = repo.storage if isinstance(repo, RepositoryManager) else repo
    return os.path.lexists(Path(storage.path) / _MARKER)


def resume_pull_rebase(
    repo: pygit2.Repository, action: str,
) -> subprocess.CompletedProcess[str] | None:
    if not is_pull_rebase(repo):
        return None
    with _checkout(repo) as manager:
        return _rebase_process(manager, [action])

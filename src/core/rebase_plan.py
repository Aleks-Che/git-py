"""Linear interactive rebase plans and local checkout preconditions."""
from __future__ import annotations

import os
import re
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryFile

import pygit2

from src.core.exceptions import DirtyWorkTreeError, GitError, GitNotInstalledError
from src.core.operations import _untracked_tree_collision
from src.core.reflog import _directories, _is_link, _valid_ref
from src.core.repository import RepositoryManager
from src.core.worktree_inventory import WorktreeInfo, _locate
from src.core.worktree_operations import _verify_file, _windows_delete_check

MAX_REBASE_STEPS = 500
_ACTIONS = ("pick", "reword", "drop", "squash", "fixup")
# Git may leave REBASE_HEAD after a successful --continue. Only the rebase
# directories denote an active rebase.
_OPERATIONS = (
    "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD", "MERGE_HEAD",
    "REVERT_HEAD", "sequencer", "BISECT_LOG", "BISECT_START", "MERGE_AUTOSTASH", "AUTOSTASH",
)
_STALE = "The branch or HEAD changed. Refresh the interactive rebase plan."
_DIRTY = "Commit, stash or move all staged, unstaged and untracked changes before rebasing."
_LIMIT = 32 * 1024 * 1024
_FLAGS = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


@dataclass(frozen=True)
class RebaseStep:
    sha: str
    message: str
    action: str = "pick"
    new_message: str = ""


@dataclass(frozen=True)
class RebasePlan:
    branch: str
    original_sha: str
    base_sha: str
    steps: tuple[RebaseStep, ...]
    published: bool = False


@contextmanager
def _errors():
    try:
        yield
    except (OSError, ValueError, RuntimeError, KeyError, pygit2.GitError) as exc:
        raise GitError(f"Cannot prepare interactive rebase: {exc}") from exc


def _check_id(sha: str, width: int | None = None) -> None:
    if (not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", sha)
            or not sha.strip("0") or (width and len(sha) != width)):
        raise GitError("Interactive rebase requires a full commit ID.")


def _check_branch(branch: str) -> None:
    if (not isinstance(branch, str) or not branch or branch in ("HEAD", "@")
            or branch.startswith("-") or not _valid_ref(f"refs/heads/{branch}")):
        raise GitError("Interactive rebase requires a local branch.")


def validate_rebase_plan(plan: RebasePlan) -> None:
    """Validate a saved/edited plan independently of the current Git operation."""
    with _errors():
        if not isinstance(plan, RebasePlan) or type(plan.published) is not bool:
            raise GitError("Invalid interactive rebase plan.")
        _check_branch(plan.branch)
        _check_id(plan.original_sha)
        width = len(plan.original_sha)
        _check_id(plan.base_sha, width)
        if not isinstance(plan.steps, tuple) or not 1 <= len(plan.steps) <= MAX_REBASE_STEPS:
            raise GitError(f"Choose between 1 and {MAX_REBASE_STEPS} commits to rebase.")
        seen = set()
        surviving = False
        for step in plan.steps:
            if not isinstance(step, RebaseStep) or step.action not in _ACTIONS:
                raise GitError("Choose pick, reword, drop, squash or fixup for each step.")
            _check_id(step.sha, width)
            if step.sha in seen or step.sha == plan.base_sha:
                raise GitError("The plan contains a duplicate commit or its base.")
            seen.add(step.sha)
            for value in (step.message, step.new_message):
                if not isinstance(value, str) or "\0" in value:
                    raise GitError("Commit messages must be text without NUL characters.")
                value.encode("utf-8")
            if step.action == "reword":
                if (not step.new_message.strip()
                        or step.new_message.rstrip("\n") == step.message.rstrip("\n")):
                    raise GitError("Enter a new non-empty message for Reword.")
            elif step.new_message:
                raise GitError("Only Reword can supply a replacement message.")
            if step.action in ("squash", "fixup") and not surviving:
                raise GitError("Squash and Fixup require a previous commit that is not dropped.")
            if step.action != "drop":
                surviving = True
        if not surviving:
            raise GitError("Cannot drop every commit in the plan.")
        if plan.original_sha not in seen:
            raise GitError("The plan must include the original HEAD.")


def rebase_git_env() -> dict[str, str]:
    """Do not inherit a different repository, index, editor or injected Git options."""
    return {
        **{key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")},
        "LC_ALL": "C", "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "",
        "GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1",
    }


def _command(repo: RepositoryManager, *args: str) -> list[str]:
    storage = repo.storage
    if not storage.workdir:
        raise GitError("Interactive rebase requires a non-bare checkout.")
    return [
        "git", "--no-pager", "--no-optional-locks", "--literal-pathspecs",
        f"--git-dir={storage.path}", f"--work-tree={storage.workdir}",
        "-c", "core.fsmonitor=false", *args,
    ]


def _run(
    repo: RepositoryManager, *args: str, allowed: tuple[int, ...] = (0,),
    index: Path | None = None, input_data: bytes = b"",
) -> bytes:
    env = rebase_git_env()
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    try:
        with TemporaryFile() as output:
            result = subprocess.run(
                _command(repo, *args), cwd=repo.storage.workdir, env=env, input=input_data,
                stdout=output, stderr=subprocess.PIPE, timeout=60, creationflags=_FLAGS,
            )
            output.seek(0)
            data = output.read(_LIMIT + 1)
    except FileNotFoundError as exc:
        raise GitNotInstalledError("This operation requires Git in PATH.") from exc
    except subprocess.TimeoutExpired as exc:
        raise GitError("Timed out waiting for Git to finish.") from exc
    if result.returncode not in allowed:
        raise GitError(result.stderr.decode("utf-8", "replace").strip()
                       or f"Git exited with code {result.returncode}.")
    if len(data) > _LIMIT:
        raise GitError("Too much Git data to verify this operation safely.")
    return data


def rebase_git_options(repo: RepositoryManager) -> list[str]:
    """Disable external filters. Git has no switch for configured custom merge drivers."""
    with _errors():
        keys = _run(
            repo, "config", "-z", "--name-only", "--get-regexp",
            r"^(filter\..*\.(process|clean|smudge)|merge\..*\.driver)$", allowed=(0, 1),
        )
        options = [
            "-c", "rebase.autoStash=false", "-c", "core.fsmonitor=false",
            "-c", "submodule.recurse=false", "-c", "core.untrackedCache=false",
        ]
        drivers = {key.rsplit(b".", 1)[0].decode() for key in keys.split(b"\0") if key}
        for driver in sorted(drivers):
            if driver.startswith("merge."):
                raise GitError("This operation cannot safely run custom merge drivers.")
            if "=" in driver or "\n" in driver:
                raise GitError("Cannot disable an invalid Git filter.")
            for option in ("process=", "clean=", "smudge=", "required=false"):
                options.extend(("-c", f"{driver}.{option}"))
        return options


def _head(repo: RepositoryManager, *, locked: bool = False) -> tuple[str, str]:
    admin, common = _directories(repo)
    if not repo.storage.workdir:
        raise GitError("Interactive rebase requires a non-bare checkout.")
    checkout = _locate(WorktreeInfo(
        str(Path(repo.storage.workdir)), common_dir=str(common), is_main=admin == common,
    ), check_operation=False)
    if Path(checkout.git_dir) != admin:
        raise GitError("The rebase worktree registration changed.")
    if any(os.path.lexists(admin / name) for name in _OPERATIONS):
        raise GitError("Finish the current Git operation before interactive rebase.")
    if (common / "info" / "grafts").exists():
        raise GitError("Cannot rebase history with grafted parents.")
    if _is_link((admin / "HEAD").lstat()):
        raise GitError("Cannot rebase a redirected HEAD.")
    ref = _run(repo, "symbolic-ref", "--no-recurse", "-q", "HEAD", allowed=(0, 1)).strip()
    if not ref.startswith(b"refs/heads/"):
        raise GitError("Check out a local branch before rebasing a detached HEAD.")
    name = ref.decode().removeprefix("refs/heads/")
    _check_branch(name)
    info = _run(repo, "for-each-ref", "--format=%(refname)%00%(objectname)%00%(symref)",
                ref.decode()).splitlines()
    if not info:
        raise GitError("Cannot rebase an unborn branch. Create a commit first.")
    actual, sha, symbolic = info[0].split(b"\0")
    if actual != ref or symbolic:
        raise GitError("Interactive rebase requires a direct local branch.")
    path = common
    for part in ref.decode().split("/"):
        path /= part
        if not os.path.lexists(path):
            break  # Packed refs need not have a loose branch file.
        if _is_link(path.lstat()):
            raise GitError("Cannot rebase a redirected local branch.")
    if not locked and any(os.path.lexists(path) for path in (
        admin / "index.lock", admin / "HEAD.lock", common / f"{ref.decode()}.lock",
    )):
        raise GitError("Git has locked the index or branch. Finish the other operation first.")
    if not (admin / "index").is_file() or _is_link((admin / "index").lstat()):
        raise GitError("Cannot verify the Git index.")
    return name, sha.decode("ascii")


def _clean(repo: RepositoryManager, options: list[str], paths: bytes) -> None:
    status = _run(
        repo, *options, "status", "--porcelain=v1", "--no-renames", "--no-ahead-behind",
        "--untracked-files=normal", "--ignored=matching", "--ignore-submodules=none", "-z",
    )
    ignored = []
    for row in status.split(b"\0"):
        if row.startswith(b"!! "):
            ignored.append(os.fsdecode(row[3:]))
        elif row:
            raise DirtyWorkTreeError(_DIRTY)
    destinations = {
        os.path.normcase(os.fsdecode(path)).replace("\\", "/")
        for path in paths.split(b"\0") if path
    }
    directories = {path[:i] for path in destinations for i, char in enumerate(path) if char == "/"}
    for name in ignored:
        if _untracked_tree_collision(repo.storage, name, destinations, directories):
            raise DirtyWorkTreeError(f"Move the ignored file or directory first: {name}")
    # Status can hide edits behind assume-unchanged or a stat-cache hit.
    root = Path(repo.storage.workdir)
    for entry in _run(repo, *options, "ls-files", "-v", "--stage", "-z").split(b"\0"):
        if not entry:
            continue
        header, name = entry.split(b"\t", 1)
        flag, mode, oid, stage = header.split()
        if flag != b"H" or stage != b"0":
            raise DirtyWorkTreeError("Resolve conflicts or special Git index flags first.")
        path = os.fsdecode(name)
        if os.path.normcase(path).replace("\\", "/") not in destinations:
            continue
        if mode not in (b"100644", b"100755") or _is_link((root / path).lstat()):
            raise GitError("This operation cannot safely replace submodules or links.")
        try:
            _windows_delete_check(root / path)
            _verify_file(root / path, oid)
        except GitError as exc:
            raise DirtyWorkTreeError(f"Check local contents or open handles for {path}.") from exc


def _history(
    repo: RepositoryManager, tip: str, first: str, count: int,
) -> tuple[str, tuple[RebaseStep, ...]]:
    data = _run(
        repo, "log", "--first-parent", "--no-notes", "--no-show-signature", "--no-patch",
        "--encoding=UTF-8", "-z", "--format=%H%x00%P%x00%B",
        f"-n{MAX_REBASE_STEPS if first else count}", tip, "--",
    )
    fields = data.removesuffix(b"\0").decode().split("\0")
    if len(fields) % 3:
        raise GitError("Incomplete commit metadata in the rebase range.")
    steps = []
    base = tip
    for i in range(0, len(fields), 3):
        sha, parents, message = fields[i:i + 3]
        if sha != base:
            raise GitError("The selected commits are not a linear history.")
        if len(parents.split()) != 1:
            if first or not steps:
                raise GitError("A linear rebase range cannot include a root or merge commit.")
            break
        steps.append(RebaseStep(sha, message))
        base = parents
        if sha == first:
            break
    if first and (not steps or steps[-1].sha != first):
        raise GitError(f"Choose a commit in the last {MAX_REBASE_STEPS} linear branch commits.")
    return base, tuple(reversed(steps))


def read_rebase_plan(
    repo: RepositoryManager, first_sha: str = "", *, count: int = 5,
) -> RebasePlan:
    """Select a tip range, inclusive of first_sha, stopping before a merge or root."""
    if type(count) is not int or not 1 <= count <= MAX_REBASE_STEPS:
        raise GitError(f"Choose between 1 and {MAX_REBASE_STEPS} commits.")
    with _errors():
        branch, tip = _head(repo)
        if first_sha != "":
            _check_id(first_sha, len(tip))
        base, steps = _history(repo, tip, first_sha, count)
        options = rebase_git_options(repo)
        paths = _run(
            repo, *options, "log", "--first-parent", "--name-only", "--format=", "-z",
            "--no-renames", "--no-textconv", "--no-ext-diff", "--no-show-signature",
            "--ignore-submodules=none", f"{base}..{tip}", "--",
        )
        _clean(repo, options, paths)
        published = bool(_run(
            repo, "for-each-ref", "--count=1", "--format=%(refname)",
            f"--contains={steps[0].sha}", "refs/remotes",
        ))
        if _head(repo) != (branch, tip):
            raise GitError(_STALE)
        plan = RebasePlan(branch, tip, base, steps, published)
        validate_rebase_plan(plan)
        return plan


def check_rebase_plan(repo: RepositoryManager, plan: RebasePlan) -> None:
    """Revalidate all original messages and IDs while allowing deliberate reordering."""
    validate_rebase_plan(plan)
    current = read_rebase_plan(repo, count=len(plan.steps))
    if (current.branch, current.original_sha) != (plan.branch, plan.original_sha):
        raise GitError(_STALE)
    if current.published != plan.published:
        raise GitError("Publication status changed. Review the interactive rebase again.")
    if (current.base_sha != plan.base_sha
            or {s.sha: s.message for s in current.steps} != {s.sha: s.message for s in plan.steps}):
        raise GitError("The original rebase range or messages changed. Refresh the plan.")


def restore_rebase_snapshot(
    repo: RepositoryManager, branch: str, expected_sha: str, target_sha: str,
) -> None:
    """Restore a finished rebase without replaying the todo or conflict resolutions."""
    from src.core.rebase_snapshot import restore_snapshot

    restore_snapshot(repo, branch, expected_sha, target_sha)

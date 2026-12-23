"""System Git sequencer for one reviewed linear rebase in this checkout."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat
import subprocess
import sys
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

from src.core import rebase_editor
from src.core.exceptions import GitError
from src.core.operations import _untracked_tree_collision
from src.core.rebase_plan import (
    RebasePlan,
    RebaseStep,
    check_rebase_plan,
    rebase_git_env,
    rebase_git_options,
    validate_rebase_plan,
)
from src.core.repository import RepositoryManager
from src.core.worktree_operations import common_worktree_lock

STATE_FILENAME = "rebase-merge/git-py-interactive-rebase.json"
_STATE = Path(STATE_FILENAME).name
_LOG = logging.getLogger(__name__)
_OWNER = rebase_editor.OWNER
_STALE = "Interactive rebase state changed. Review the current Git operation in the terminal."
_EXTRA = "There are edits outside the current conflict. Preserve them before proceeding."
_MAX_STATE = 32 * 1024 * 1024
_EDITOR_CODE = (b"" if getattr(sys, "frozen", False)
                else Path(rebase_editor.__file__).read_bytes())
_CONFIG = (
    "rebase.autoStash=false", "rebase.autoSquash=false", "rebase.updateRefs=false",
    "rebase.rebaseMerges=false", "rebase.abbreviateCommands=false", "rebase.instructionFormat=%s",
    "rebase.missingCommitsCheck=error", "rebase.rescheduleFailedExec=false",
    "rerere.enabled=false", "commit.gpgSign=false", "commit.cleanup=verbatim",
    "core.commentChar=#", "i18n.commitEncoding=UTF-8", "gc.auto=0", "maintenance.auto=false",
)
_START = (
    "-i", "--no-autostash", "--no-autosquash", "--no-update-refs", "--no-gpg-sign",
    "--no-rebase-merges", "--no-fork-point", "--no-rerere-autoupdate", "--reapply-cherry-picks",
    "--keep-empty", "--empty=keep",
)


@dataclass(frozen=True)
class InteractiveRebaseState:
    plan: RebasePlan
    step: int
    result_sha: str = ""
    head_sha: str = ""
    error: str = ""


@dataclass(frozen=True)
class _Checkpoint:
    state: InteractiveRebaseState
    files: tuple[str, ...]
    index: str
    control: str


@contextmanager
def _errors():
    try:
        yield
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, RuntimeError,
            subprocess.TimeoutExpired) as exc:
        raise GitError(f"Cannot verify or run interactive rebase: {exc}") from exc


def _safe_info(path: Path, *, directory: bool = False) -> os.stat_result:
    info = path.lstat()
    valid = (stat.S_ISDIR(info.st_mode) if directory else
             stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    if not valid or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise GitError(_STALE)
    return info


def _read(path: Path, limit: int = _MAX_STATE) -> bytes:
    if _safe_info(path).st_size > limit:
        raise GitError(_STALE)
    return path.read_bytes()


def _save(path: Path, value: bytes) -> None:
    if os.path.lexists(path):
        _safe_info(path)
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            os.replace(tmp, path)
        finally:
            stream.close()
            tmp.unlink(missing_ok=True)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json(data: dict) -> bytes:
    return json.dumps(data, ensure_ascii=True, separators=(",", ":")).encode("ascii")


class _Git:
    def __init__(self, repo: RepositoryManager) -> None:
        self.repo = repo
        self.root = repo.storage.workdir
        if not self.root:
            raise GitError("Interactive rebase requires a working directory.")
        self.admin = Path(repo.storage.path)
        _safe_info(self.admin, directory=True)
        self.folder = self.admin / "rebase-merge"
        self.args = [
            "git", "--no-pager", "--no-optional-locks", "--literal-pathspecs",
            f"--git-dir={self.admin}", f"--work-tree={self.root}", *rebase_git_options(repo),
            *(opt for value in _CONFIG for opt in ("-c", value)),
        ]
        self.env = rebase_git_env()

    def run(self, args, *, env=None, timeout=30):
        return subprocess.run(
            [*self.args, *args], cwd=self.root, env=env or self.env, timeout=timeout,
            stdin=subprocess.DEVNULL, capture_output=True, check=False,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )

    def query(self, *args: str) -> bytes:
        result = self.run(args)
        if result.returncode:
            raise GitError(result.stderr.decode("utf-8", "replace").strip() or _STALE)
        return result.stdout

    def branch_tip(self, plan: RebasePlan) -> str:
        ref = f"refs/heads/{plan.branch}"
        data = self.query("for-each-ref", "--format=%(refname)%00%(objectname)%00%(symref)", ref)
        name, sep, rest = data.removesuffix(b"\n").partition(b"\0")
        sha, zero, symbolic = rest.partition(b"\0")
        if (not sep or not zero or symbolic or name != os.fsencode(ref)
                or not re.fullmatch(rb"[0-9a-f]{40}(?:[0-9a-f]{24})?", sha)):
            raise GitError(_STALE)
        return sha.decode("ascii")

    def rebase(
        self, plan: RebasePlan, args: tuple[str, ...], owner: str,
        paused: InteractiveRebaseState | None, empty: bool,
    ) -> tuple[int, str]:
        # Git invokes editors through a shell. Both commands are constants.
        # Paths are quoted variables and commit messages only travel in JSON.
        interpreter = Path(sys.executable)
        if getattr(sys, "frozen", False) or not interpreter.is_absolute():
            raise GitError("Interactive rebase requires an isolated Python interpreter.")
        with TemporaryDirectory(prefix="git-py-ir-") as directory:
            helper = Path(directory) / "editor.py"
            helper.write_bytes(_EDITOR_CODE)
            helper.with_suffix(".json").write_bytes(_json({
                "git_dir": str(self.admin), "owner": owner, "steps": asdict(plan)["steps"],
                "branch": plan.branch, "tip": plan.original_sha, "base": plan.base_sha,
            }))
            hooks = Path(directory) / "no-hooks"
            hooks.mkdir()
            editor = '"$GIT_PY_PYTHON" -I -S "$GIT_PY_EDITOR"'
            env = {
                **self.env, "GIT_PY_PYTHON": interpreter.as_posix(),
                "GIT_PY_EDITOR": helper.as_posix(), "GIT_SEQUENCE_EDITOR": editor + " sequence",
                "GIT_EDITOR": editor + " message", "GIT_MERGE_AUTOEDIT": "no",
            }
            self.repo.release_handles()
            options = ["-c", f"core.hooksPath={hooks.as_posix()}"]
            if not paused:
                current = _read(self.admin / "HEAD").strip()
                if (current != f"ref: refs/heads/{plan.branch}".encode()
                        or self.branch_tip(plan) != plan.original_sha):
                    raise GitError(_STALE)
            elif _progress(self, plan) != (paused.step, paused.head_sha):
                raise GitError(_STALE)
            if empty and paused:
                # Git 2.39 ignores --empty=keep on --continue after choosing
                # the current tree. Keep the approved step and its authorship.
                step = plan.steps[paused.step - 1]
                commit = ["commit", "--allow-empty", "--allow-empty-message",
                          "--no-gpg-sign", "--cleanup=verbatim"]
                if step.action in ("pick", "reword"):
                    commit.extend(("-c", step.sha))
                else:
                    commit.extend(("--amend", "--edit"))
                result = self.run([*options, *commit], env=env)
                if result.returncode:
                    raise GitError(result.stderr.decode("utf-8", "replace") or _STALE)
                if _progress(self, plan)[0] != paused.step:
                    raise GitError(_STALE)
            result = self.run(
                [*options, "rebase", *args],
                env=env, timeout=300,
            )
            if paused and not result.returncode and not self.folder.exists():
                self._cleanup_marker(paused.plan.steps[paused.step - 1].sha, options)
        output = result.stderr or result.stdout
        return result.returncode, output.decode("utf-8", "replace").strip()

    def _cleanup_marker(self, stopped: str, options: list[str]) -> None:
        # Git for Windows 2.39 can leave this pseudoref after --continue.
        # Only remove the exact stopped commit belonging to our completed run.
        marker = self.admin / "REBASE_HEAD"
        try:
            if marker.exists() and _read(marker, 256).strip() == stopped.encode("ascii"):
                result = self.run([*options, "update-ref", "--no-deref", "-d",
                                   "REBASE_HEAD", stopped])
                if result.returncode:
                    _LOG.warning("Could not clear the completed rebase marker")
        except (OSError, GitError, subprocess.TimeoutExpired):
            _LOG.warning("Could not clear the completed rebase marker", exc_info=True)


def _controls(folder: Path) -> str:
    """Include sequencer command files, author data and Git's conflict message."""
    digest = hashlib.sha256()
    for path in sorted(folder.iterdir()):
        if path.name in (_STATE, _OWNER):
            continue
        if path.name in ("autostash", "update-refs", "strategy", "strategy_opts",
                         "gpg_sign_opt", "refs-to-delete") or path.name.endswith(".lock"):
            raise GitError(_STALE)
        info = _safe_info(path)
        digest.update(os.fsencode(path.name) + b"\0" + str(info.st_size).encode() + b"\0")
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(65536), b""):
                digest.update(block)
    return digest.hexdigest()


def _progress(git: _Git, plan: RebasePlan) -> tuple[int, str]:
    folder = git.folder
    _safe_info(folder, directory=True)
    for name, value in (("head-name", f"refs/heads/{plan.branch}"), ("onto", plan.base_sha),
                        ("orig-head", plan.original_sha)):
        if _read(folder / name).rstrip(b"\r\n") != value.encode():
            raise GitError(_STALE)
    if git.branch_tip(plan) != plan.original_sha:
        raise GitError(_STALE)
    head = _read(git.admin / "HEAD", 256).strip().decode("ascii")
    if not re.fullmatch(r"[a-f0-9]+", head) or len(head) != len(plan.original_sha):
        raise GitError(_STALE)

    def rows(name: str) -> list[bytes]:
        return [r.strip() for r in _read(folder / name).split(b"\n") if r.strip()]

    done, todo = rows("done"), rows("git-rebase-todo")
    expected = [f"{step.action} {step.sha}".encode("ascii") for step in plan.steps]
    if not done or done + todo != expected:
        raise GitError(_STALE)
    stopped = plan.steps[len(done) - 1].sha
    for marker in (folder / "stopped-sha", git.admin / "REBASE_HEAD"):
        if marker.exists() and _read(marker).strip().decode("ascii") != stopped:
            raise GitError(_STALE)
    return len(done), head


def _index(git: _Git, allowed: tuple[str, ...] | None = None) -> tuple[tuple[str, ...], str]:
    rows = git.query("ls-files", "-v", "--stage", "-z").split(b"\0")
    conflicts = set()
    digest = hashlib.sha256()
    excluded = set(allowed or ())
    for row in rows:
        if not row:
            continue
        meta, name = row.split(b"\t", 1)
        path = os.fsdecode(name)
        if not meta.endswith(b" 0"):
            conflicts.add(path)
        elif not meta.startswith(b"H "):
            raise GitError(_EXTRA)
        elif path not in excluded:
            digest.update(row + b"\0")
    return tuple(sorted(conflicts)), digest.hexdigest()


def _check_edits(git: _Git, saved: _Checkpoint, *, abort: bool) -> None:
    remaining, index = _index(git, saved.files)
    if index != saved.index or not set(remaining).issubset(saved.files):
        raise GitError(_EXTRA)
    if remaining and not abort:
        raise GitError("Resolve and stage all conflicts before continuing the rebase.")
    status = git.query("status", "--porcelain=v1", "--no-renames", "-z",
                       "--untracked-files=all", "--ignored=matching", "--ignore-submodules=none")
    ignored = []
    for row in status.split(b"\0"):
        if not row or row[1:2] == b" ":
            continue
        if row.startswith(b"!! "):
            ignored.append(os.fsdecode(row[3:]))
            continue
        if row.startswith(b"?? ") or not abort or os.fsdecode(row[3:]) not in saved.files:
            raise GitError(_EXTRA)
    if ignored:
        plan = saved.state.plan
        paths = git.query("log", "--first-parent", "--name-only", "--format=", "-z",
                          "--no-renames", "--no-textconv", "--no-ext-diff", "--no-show-signature",
                          f"{plan.base_sha}..{plan.original_sha}", "--")
        targets = {os.path.normcase(os.fsdecode(p)).replace("\\", "/")
                   for p in paths.split(b"\0") if p}
        directories = {p[:i] for p in targets for i, char in enumerate(p) if char == "/"}
        if any(_untracked_tree_collision(git.repo.storage, p, targets, directories)
               for p in ignored):
            raise GitError(_EXTRA)


def _checkpoint(git: _Git, plan: RebasePlan, error: str, owner: str) -> InteractiveRebaseState:
    step, head = _progress(git, plan)
    if _read(git.folder / _OWNER) != owner.encode("ascii"):
        raise GitError(_STALE)
    files, index = _index(git)
    state = InteractiveRebaseState(plan, step, head_sha=head, error="" if files else error)
    saved = _Checkpoint(state, files, index, _controls(git.folder))
    data = _json({"version": 1, "git_dir": str(git.admin), **asdict(saved)})
    if len(data) > _MAX_STATE:
        raise GitError("The rebase state exceeds the recovery size limit.")
    _save(git.folder / _STATE, data)
    _save(git.folder / _OWNER, _digest(data).encode("ascii"))
    return state


def _load(git: _Git) -> _Checkpoint:
    _safe_info(git.folder, directory=True)
    data = _read(git.folder / _STATE)
    if _read(git.folder / _OWNER) != _digest(data).encode("ascii"):
        raise GitError(_STALE)
    payload = json.loads(data)
    if payload["version"] != 1 or payload["git_dir"] != str(git.admin):
        raise GitError(_STALE)
    state_data = payload["state"]
    plan_data = state_data.pop("plan")
    steps = tuple(RebaseStep(**s) for s in plan_data.pop("steps"))
    plan = RebasePlan(steps=steps, **plan_data)
    validate_rebase_plan(plan)
    state = InteractiveRebaseState(plan=plan, **state_data)
    if (state.result_sha or (state.step, state.head_sha) != _progress(git, plan)
            or payload["control"] != _controls(git.folder)):
        raise GitError(_STALE)
    return _Checkpoint(state, tuple(payload["files"]), payload["index"], payload["control"])


def _finish(
    git: _Git, plan: RebasePlan, args: tuple[str, ...], owner: str, *, abort: bool = False,
    paused: InteractiveRebaseState | None = None, empty: bool = False,
) -> InteractiveRebaseState:
    code, error = git.rebase(plan, args, owner, paused, empty)
    if git.folder.exists() and not abort:
        return _checkpoint(git, plan, error or "Git stopped before completing the rebase.", owner)
    if code or git.folder.exists():
        raise GitError(error or "Git could not finish the interactive rebase.")
    head = _read(git.admin / "HEAD").rstrip(b"\r\n")
    if head != f"ref: refs/heads/{plan.branch}".encode():
        raise GitError(_STALE)
    tip = git.branch_tip(plan)
    if abort and tip != plan.original_sha:
        raise GitError(_STALE)
    return InteractiveRebaseState(plan, len(plan.steps), tip, tip)


def start_interactive_rebase(
    repo: RepositoryManager, plan: RebasePlan,
) -> InteractiveRebaseState:
    with _errors(), common_worktree_lock(repo):
        check_rebase_plan(repo, plan)
        git = _Git(repo)
        if os.path.lexists(git.folder):
            raise GitError("Finish the current rebase before starting another.")
        if len(_json(asdict(plan))) > _MAX_STATE // 2:
            raise GitError("The interactive rebase plan is too large to recover safely.")
        return _finish(git, plan, (*_START, plan.base_sha), uuid.uuid4().hex)


def read_interactive_rebase(repo: RepositoryManager) -> InteractiveRebaseState | None:
    with _errors():
        folder = Path(repo.storage.path) / "rebase-merge"
        if not any(os.path.lexists(folder / name) for name in (_STATE, _OWNER)):
            return None
        return _load(_Git(repo)).state


def _resume(
    repo: RepositoryManager, state: InteractiveRebaseState, *, abort: bool,
) -> InteractiveRebaseState:
    with _errors(), common_worktree_lock(repo):
        git = _Git(repo)
        saved = _load(git)
        if saved.state != state:
            raise GitError(_STALE)
        _check_edits(git, saved, abort=abort)
        empty = not abort and bool(saved.files) and not git.query(
            "diff", "--cached", "--name-only", "--no-ext-diff", "--no-textconv", "-z", "HEAD", "--",
        )
        if _load(git) != saved:
            raise GitError(_STALE)
        owner = _read(git.folder / _OWNER).decode("ascii")
        return _finish(git, state.plan, ("--abort" if abort else "--continue",), owner,
                       abort=abort, paused=state, empty=empty)


def continue_interactive_rebase(
    repo: RepositoryManager, state: InteractiveRebaseState,
) -> InteractiveRebaseState:
    return _resume(repo, state, abort=False)


def abort_interactive_rebase(repo: RepositoryManager, state: InteractiveRebaseState) -> None:
    _resume(repo, state, abort=True)

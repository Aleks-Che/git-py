"""Checked manual Git bisect with restartable state private to one worktree."""
from __future__ import annotations

import json
import logging
import os
import shlex
import subprocess
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory

import pygit2

from src.core.bisect_checkout import DIRTY, STALE, Checkout
from src.core.exceptions import DirtyWorkTreeError, GitError
from src.core.interactive_rebase import _digest, _json, _read, _safe_info, _save
from src.core.repository import RepositoryManager
from src.core.worktree_operations import common_worktree_lock

STATE_FILENAME = "git-py-bisect.json"
_VERDICTS = ("good", "bad", "skip")
_FILES = {"BISECT_LOG", "BISECT_TERMS", "BISECT_START", "BISECT_NAMES",
          "BISECT_EXPECTED_REV", "BISECT_ANCESTORS_OK"}
_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class BisectPlan:
    branch: str
    original_sha: str
    good_sha: str
    bad_sha: str
    good_subject: str = ""
    bad_subject: str = ""
    checkout: str = ""
    good_revision: str = ""
    bad_revision: str = ""


@dataclass(frozen=True)
class BisectState:
    plan: BisectPlan
    current_sha: str
    current_subject: str
    answers: tuple[tuple[str, str], ...]
    result_sha: str = ""
    candidates: tuple[str, ...] = ()
    remaining: int = -1
    dirty: bool = False
    result_subject: str = ""
    token: str = ""
    answer_subjects: tuple[str, ...] = ()


def has_bisect(repo: RepositoryManager) -> bool:
    """Cheap Git-native marker check. An external reset can leave just our old receipt."""
    if not repo.is_open:
        return False
    admin = Path(repo.storage.path)
    if any(admin.glob("BISECT_*")):
        return True
    refs = admin / "refs" / "bisect"
    if not os.path.lexists(refs):
        return False
    try:
        _safe_info(refs, directory=True)
        return any(refs.iterdir())
    except (OSError, GitError):
        return True


@contextmanager
def _session(repo: RepositoryManager):
    try:
        with common_worktree_lock(repo), TemporaryDirectory(prefix="git-py-bisect-") as hooks:
            yield Checkout(repo, hooks)
    except DirtyWorkTreeError:
        raise
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, RuntimeError,
            GitError, pygit2.GitError, subprocess.TimeoutExpired) as exc:
        if has_bisect(repo) and STALE not in str(exc):
            raise GitError(f"{exc} {STALE}") from exc
        if isinstance(exc, GitError):
            raise
        raise GitError(f"Cannot verify or run bisect: {exc}") from exc


def _prepare(git: Checkout, good: str, bad: str) -> BisectPlan:
    if has_bisect(git.repo):
        raise GitError("A bisect is already in progress.")
    path = git.admin / STATE_FILENAME
    if os.path.lexists(path):
        # A terminal reset removes Git's markers but not our previous receipt.
        # Never overwrite an unrelated file or follow a replaced receipt.
        try:
            _decode(_read(path))
        except (ValueError, KeyError, TypeError, GitError) as exc:
            raise GitError(f"Inspect and move the invalid bisect state file first: {path}") from exc
    head = git.head()
    branch = head.removeprefix("ref: refs/heads/") if head.startswith("ref: refs/heads/") else ""
    original = git.resolve("HEAD")
    if (not branch and head != original) or git.refs(branch, original):
        raise GitError(STALE)
    git.check_branch_free(branch)
    first, last = git.resolve(good), git.resolve(bad)
    base = git.query("merge-base", first, last, allowed=(0, 1)).strip()
    if first == last or base != first.encode():
        raise GitError("Choose different commits. Good must be an ancestor of Bad.")
    git.require_clean(original, first, last)
    subjects = git.subjects(first, last)
    return BisectPlan(branch, original, first, last, subjects[first], subjects[last],
                      git.identity, good, bad)


def prepare_bisect(repo: RepositoryManager, good: str, bad: str = "HEAD") -> BisectPlan:
    with _session(repo) as git:
        return _prepare(git, good, bad or "HEAD")


def _original_head(plan: BisectPlan) -> str:
    return f"ref: refs/heads/{plan.branch}" if plan.branch else plan.original_sha


def _markers(git: Checkout, state: BisectState) -> str:
    """Validate the native operation and pin its logs, terms and exact marker versions."""
    plan = state.plan
    if git.checkout_id() != plan.checkout:
        raise GitError(STALE)
    files, signature = {}, {}
    for path in git.admin.glob("BISECT_*"):
        if path.name not in _FILES:
            raise GitError(STALE)
        info = _safe_info(path)
        files[path.name] = _read(path)
        signature[path.name] = (info.st_ino, info.st_mtime_ns, _digest(files[path.name]))
    if (files["BISECT_START"].rstrip(b"\n").decode() != (plan.branch or plan.original_sha)
            or files["BISECT_TERMS"].splitlines() != [b"bad", b"good"]
            or files["BISECT_NAMES"].strip()):
        raise GitError(STALE)
    commands = [shlex.split(line.decode("ascii")) for line in files["BISECT_LOG"].split(b"\n")
                if line and not line.startswith(b"#")]
    expected = [["git", "bisect", "start", plan.bad_sha, plan.good_sha, "--"]]
    expected.extend(["git", "bisect", verdict, sha] for sha, verdict in state.answers)
    if commands != expected:
        raise GitError(STALE)
    if not state.answers and state.result_sha:
        head = _original_head(plan)  # adjacent boundaries do not cause a checkout
    else:
        head = state.current_sha
        if files["BISECT_EXPECTED_REV"].strip() != head.encode():
            raise GitError(STALE)
    if git.head() != head:
        raise GitError(STALE)
    info = _safe_info(git.admin / "HEAD")
    signature["HEAD"] = (info.st_ino, info.st_mtime_ns, head)
    return _digest(_json(dict(sorted(signature.items()))))


def _boundaries(
    git: Checkout, plan: BisectPlan, answers: tuple[tuple[str, str], ...],
) -> tuple[str, list[str], set[str]]:
    bad = git.oid(plan.bad_sha)
    good = [git.oid(plan.good_sha)]
    skipped = set()
    seen = set()
    for sha, verdict in answers:
        if git.oid(sha) in seen or verdict not in _VERDICTS:
            raise GitError(STALE)
        seen.add(sha)
        if verdict == "bad":
            bad = sha
        elif verdict == "good":
            good.append(sha)
        else:
            skipped.add(sha)
    expected = {"refs/bisect/bad": bad}
    expected.update({f"refs/bisect/good-{sha}": sha for sha in good})
    expected.update({f"refs/bisect/skip-{sha}": sha for sha in skipped})
    if git.refs(plan.branch, git.oid(plan.original_sha)) != expected:
        raise GitError(STALE)
    return bad, good, skipped


def _progress(
    git: Checkout, plan: BisectPlan, answers: tuple[tuple[str, str], ...], token: str,
) -> BisectState:
    """Resolve the result from the live graph, never translated bisect output."""
    bad, good, skipped = _boundaries(git, plan, answers)
    possible = tuple(git.query("rev-list", bad, "--not", *good, "--").decode().splitlines())
    if bad not in possible:
        raise GitError(STALE)
    remaining = set(possible).difference(skipped, {bad})
    result = bad if len(possible) == 1 else ""
    candidates = possible if not remaining and not result else ()
    if remaining:
        current = git.oid(git.head())
        if current not in remaining or any(current == sha for sha, _ in answers):
            raise GitError(STALE)
    else:
        current = answers[-1][0] if answers else plan.original_sha
    subjects = git.subjects(current, bad, *(sha for sha, _ in answers))
    return BisectState(
        plan, current, subjects[current], answers, result, candidates, len(remaining),
        result_subject=subjects.get(result, ""), token=token,
        answer_subjects=tuple(subjects[sha] for sha, _ in answers),
    )


def _receipt(state: BisectState, signature: str) -> bytes:
    body = {"version": 1, "state": asdict(state), "markers": signature}
    return _json({**body, "checksum": _digest(_json(body))})


def _decode(raw: bytes) -> dict:
    receipt = json.loads(raw)
    if not isinstance(receipt, dict) or receipt.get("version") != 1:
        raise GitError(STALE)
    checksum = receipt.pop("checksum", None)
    if checksum != _digest(_json(receipt)):
        raise GitError(STALE)
    return receipt


def _record(git: Checkout, plan: BisectPlan, answers: tuple, token: str) -> BisectState:
    state = _progress(git, plan, answers, token)
    signature = _markers(git, state)
    _save(git.admin / STATE_FILENAME, _receipt(state, signature))
    return _with_status(git, state)


def _with_status(git: Checkout, state: BisectState) -> BisectState:
    plan = state.plan
    try:
        git.require_clean(plan.original_sha, plan.good_sha, plan.bad_sha)
    except DirtyWorkTreeError:
        return replace(state, dirty=True)
    return state


def _load(
    git: Checkout, previous: BisectState | None = None,
) -> tuple[BisectState, bytes]:
    path = git.admin / STATE_FILENAME
    if not has_bisect(git.repo) or not path.is_file():
        raise GitError("No matching git-py bisect state. " + STALE)
    raw = _read(path)
    receipt = _decode(raw)
    if previous:
        unchanged = replace(previous, dirty=False)
        if raw == _receipt(unchanged, receipt["markers"]):
            _boundaries(git, unchanged.plan, unchanged.answers)
            if receipt["markers"] != _markers(git, unchanged):
                raise GitError(STALE)
            return previous, raw
    saved = receipt["state"]
    plan = BisectPlan(**saved["plan"])
    answers = tuple(tuple(row) for row in saved["answers"])
    actual = _progress(git, plan, answers, saved["token"])
    if raw != _receipt(actual, _markers(git, actual)):
        raise GitError(STALE)
    return actual, raw


def read_bisect_state(
    repo: RepositoryManager, previous: BisectState | None = None,
) -> BisectState | None:
    """Poll a previously verified state without replaying the graph on every refresh."""
    with common_worktree_lock(repo):
        if not has_bisect(repo):
            return None
        with _session(repo) as git:
            state, _ = _load(git, previous)
            if state is previous:
                status = git.query("status", "--porcelain=v1", "--no-renames", "-z",
                                   "--no-ahead-behind", "--untracked-files=normal",
                                   "--ignore-submodules=none")
                if status:
                    return replace(state, dirty=True)
                if not state.dirty:
                    return state
            return _with_status(git, replace(state, dirty=False))


def _check(git: Checkout, state: BisectState) -> bytes:
    current, raw = _load(git)
    if current != replace(state, dirty=False):
        raise GitError(STALE)
    if _with_status(git, current).dirty:
        raise DirtyWorkTreeError(DIRTY)
    git.check_branch_free(current.plan.branch)
    _boundaries(git, current.plan, current.answers)
    if (_receipt(current, _markers(git, current)) != raw
            or _read(git.admin / STATE_FILENAME) != raw):
        raise GitError(STALE)
    return raw


def start_bisect(repo: RepositoryManager, plan: BisectPlan) -> BisectState:
    with _session(repo) as git:
        if _prepare(git, plan.good_revision, plan.bad_revision) != plan:
            raise GitError("The bisect boundaries or original checkout changed. Preview again.")
        if (git.checkout_id() != plan.checkout or git.head() != _original_head(plan)
                or git.refs(plan.branch, plan.original_sha) or has_bisect(repo)):
            raise GitError(STALE)
        git.query("bisect", "start", plan.bad_sha, plan.good_sha, "--")
        return _record(git, plan, (), uuid.uuid4().hex)


def mark_bisect(repo: RepositoryManager, state: BisectState, verdict: str) -> BisectState:
    if verdict not in _VERDICTS:
        raise GitError("Choose Good, Bad or Skip.")
    with _session(repo) as git:
        if state.result_sha or state.candidates:
            raise GitError("Bisect is complete. Reset to return to the original checkout.")
        _check(git, state)
        # Git returns 2 when the only possible first bad revisions are skipped.
        git.query("bisect", verdict, state.current_sha, allowed=(0, 2))
        answers = (*state.answers, (state.current_sha, verdict))
        return _record(git, state.plan, answers, state.token)


def reset_bisect(repo: RepositoryManager, state: BisectState) -> None:
    with _session(repo) as git:
        plan = state.plan
        raw = _check(git, state)
        git.query("bisect", "reset", plan.branch or plan.original_sha)
        if (has_bisect(repo) or git.head() != _original_head(plan)
                or git.refs(plan.branch, plan.original_sha)):
            raise GitError(STALE)
        path = git.admin / STATE_FILENAME
        try:
            if _read(path) == raw:
                path.unlink()
        except (GitError, OSError):
            _LOG.warning("Completed bisect reset, but could not remove %s", path, exc_info=True)

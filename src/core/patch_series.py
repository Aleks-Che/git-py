"""Export and receive reviewed format-patch mailboxes using the local Git am sequencer."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from email.utils import parsedate_to_datetime
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

import pygit2

from src.core.exceptions import DirtyWorkTreeError, GitError
from src.core.interactive_rebase import _digest, _index, _json, _read, _safe_info, _save
from src.core.interactive_rebase import _Git as _Sequencer
from src.core.operations import _untracked_tree_collision
from src.core.patch_paths import patch_paths, safe_patch_path, validate_patch_path
from src.core.rebase_plan import _OPERATIONS, _check_branch, _check_id, _clean, _head
from src.core.repository import RepositoryManager
from src.core.worktree_inventory import common_git_dir, sibling_identity
from src.core.worktree_operations import common_worktree_lock

MAX_SERIES_BYTES = 32 * 1024 * 1024
MAX_SERIES_PATCHES = 500
STATE_FILENAME = "rebase-apply/git-py-series.json"
_STATE = Path(STATE_FILENAME).name
_OWNER = "git-py-series-owner"
_STALE = "Patch series or checkout changed. Review the current Git am operation."
_EXTRA = "There are edits outside the current patch. Preserve them before proceeding."
_FROM = re.compile(rb"From [0-9a-f]{40}(?:[0-9a-f]{24})? Mon Sep 17 00:00:00 2001\r?\n")
_AM = (
    "--3way", "--no-scissors", "--no-keep-cr", "--no-message-id", "--no-signoff",
    "--keep-non-patch", "--no-gpg-sign", "--no-rerere-autoupdate", "--utf8",
    "--patch-format=mbox", "--whitespace=nowarn",
)


@dataclass(frozen=True)
class SeriesPlan:
    branch: str
    original_sha: str
    subjects: tuple[str, ...]
    paths: tuple[str, ...]
    notice: str = ""
    digest: str = ""
    step_paths: tuple[tuple[str, ...], ...] = ()
    mail_hashes: tuple[str, ...] = ()
    patch_hashes: tuple[str, ...] = ()
    checkout: str = ""
    index: str = ""


@dataclass(frozen=True)
class PatchSeriesState:
    plan: SeriesPlan
    step: int
    result_sha: str = ""
    error: str = ""
    head_sha: str = ""
    token: str = ""


@dataclass(frozen=True)
class _Mail:
    subject: str
    paths: tuple[str, ...]
    digest: str
    patch: bytes


@dataclass(frozen=True)
class _Checkpoint:
    state: PatchSeriesState
    files: tuple[str, ...]
    index: str
    controls: str


class _Git(_Sequencer):
    """Keep the same isolated Git environment for validation, am and all resumptions."""

    def __init__(self, repo: RepositoryManager, directory: Path) -> None:
        super().__init__(repo)
        self.folder = self.admin / "rebase-apply"
        self.directory = directory
        hooks = directory / "hooks"
        hooks.mkdir()
        self.args.extend((
            "-c", f"core.hooksPath={hooks.as_posix()}", "-c", "core.splitIndex=false",
            "-c", "am.threeWay=true", "-c", "am.keepCR=false", "-c", "mailinfo.scissors=false",
            "-c", "apply.whitespace=nowarn", "-c", "apply.ignoreWhitespace=no",
            "-c", "merge.renames=false", "-c", "merge.directoryRenames=false",
        ))

    def send(
        self, *args: str, data: bytes = b"", env: dict | None = None, check: bool = True,
    ) -> tuple[int, bytes, str]:
        with TemporaryFile() as output:
            result = subprocess.run(
                [*self.args, *args], cwd=self.root, env=env or self.env, input=data,
                stdout=output, stderr=subprocess.PIPE, timeout=300, check=False,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            output.seek(0)
            raw = output.read(MAX_SERIES_BYTES + 1)
        message = result.stderr.decode("utf-8", "replace").strip()
        if check and result.returncode:
            raise GitError(message or "Git could not process the patch series.")
        if len(raw) > MAX_SERIES_BYTES:
            raise GitError("Patch series output exceeds the 32 MiB limit.")
        return result.returncode, raw, message

    def query(self, *args: str) -> bytes:
        return self.send(*args)[1]


@contextmanager
def _session(repo: RepositoryManager):
    try:
        with TemporaryDirectory(prefix="gp-mail-") as directory:
            yield _Git(repo, Path(directory))
    except DirtyWorkTreeError as exc:
        raise DirtyWorkTreeError(
            f"Cannot apply the patch series. {str(exc).replace('rebasing', 'applying patches')}",
        ) from exc
    except GitError as exc:
        if "rebase" in str(exc).lower():
            raise GitError(str(exc).replace("Interactive rebase", "Patch series")
                           .replace("interactive rebase", "applying patches")) from exc
        raise
    except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, RuntimeError,
            OverflowError,
            subprocess.TimeoutExpired, pygit2.GitError) as exc:
        raise GitError(f"Cannot process the patch series: {exc}") from exc


def _validate_size(data: bytes) -> None:
    if not isinstance(data, bytes) or not data or len(data) > MAX_SERIES_BYTES:
        raise GitError("Select a non-empty Git mailbox up to 32 MiB.")
    if not _FROM.match(data) or b"\0" in data:
        raise GitError("Expected an mbox series produced by git format-patch.")
    if data.count(b"\nFrom ") >= MAX_SERIES_PATCHES:
        raise GitError(f"Choose at most {MAX_SERIES_PATCHES} patches.")


def _mail_paths(data: bytes) -> tuple[str, ...]:
    # A regular format-patch email may include a diffstat. Never discard an
    # earlier diff or a raw path header to find a later, apparently safe diff.
    header = re.search(rb"(?m)^diff --git ", data)
    if not header:
        raise GitError("Empty patches, cover letters and non-Git diffs are unsupported.")
    prefix = data[:header.start()]
    if prefix and (not prefix.startswith(b"---\n")
                   or any(line and not line.startswith(b" ") for line in prefix.split(b"\n")[1:])):
        raise GitError("Unexpected content before the Git diff in the patch series.")
    return patch_paths(data[header.start():])


def _mails(git: _Git, data: bytes) -> tuple[_Mail, ...]:
    """Use Git's own mbox splitting, MIME decoder and subject cleanup."""
    _validate_size(data)
    folder = git.directory / "mail"
    folder.mkdir()
    _, raw, _ = git.send("mailsplit", "-d4", f"-o{folder}", data=data)
    count = int(raw)
    if not 1 <= count <= MAX_SERIES_PATCHES:
        raise GitError(f"Choose between 1 and {MAX_SERIES_PATCHES} patches.")
    messages = []
    for i in range(1, count + 1):
        mail = _read(folder / f"{i:04d}")
        if not _FROM.match(mail):
            raise GitError(f"Patch {i} is not a Git format-patch message.")
        patch = folder / "patch"
        _, info, _ = git.send(
            "mailinfo", "--no-scissors", "-b", "-u", str(folder / "msg"), str(patch), data=mail,
        )
        headers = {}
        for line in info.decode().splitlines():
            key, sep, value = line.partition(": ")
            if sep:
                headers[key] = value
        if not all(headers.get(key, "").strip() for key in ("Subject", "Author", "Email", "Date")):
            raise GitError(f"Patch {i} requires a subject, author and date.")
        try:
            parsedate_to_datetime(headers["Date"])
        except (ValueError, OverflowError) as exc:
            raise GitError(f"Patch {i} has an invalid author date.") from exc
        payload = _read(patch)
        messages.append(_Mail(headers["Subject"], _mail_paths(payload), _digest(mail), payload))
    return tuple(messages)


def export_patch_series(repo: RepositoryManager, first_sha: str, last_sha: str) -> bytes:
    """Export a consecutive first-parent range including both selected commits."""
    with _session(repo) as git:
        _check_id(first_sha, 64 if repo.cli else 40)
        _check_id(last_sha, len(first_sha))
        commits = git.query(
            "rev-list", "--parents", "--first-parent", f"-n{MAX_SERIES_PATCHES}", last_sha, "--",
        ).decode("ascii").splitlines()
        for index, record in enumerate(commits, 1):
            sha, *parents = record.split()
            if len(parents) > 1:
                raise GitError("A linear patch series cannot contain a merge commit.")
            if sha == first_sha:
                count = index
                break
        else:
            raise GitError("Choose a linear range of at most 500 commits, oldest first.")
        if commits[0].split()[0] != last_sha:
            raise GitError("Select a commit, not a tag object.")
        if not parents and b"\nparent " in git.query(
            "cat-file", "commit", first_sha,
        ).partition(b"\n\n")[0]:
            raise GitError("Cannot export a shallow boundary as a root commit.")
        revisions = [f"{parents[0]}..{last_sha}"] if parents else ["--root", last_sha]
        data = git.query(
            "format-patch", "--stdout", "--full-index", "--binary", "--no-stat", "--always",
            "--no-signature", "--no-signoff", "--no-cover-letter", "--no-thread", "--no-notes",
            "--no-attach", "--no-ext-diff", "--no-textconv", "--no-color", "--no-base",
            "--no-add-header", "--no-from", "--no-to", "--no-cc", "--numbered",
            "--subject-prefix=PATCH", "--src-prefix=a/", "--dst-prefix=b/", "--find-renames",
            *revisions, "--",
        )
        if len(_mails(git, data)) != count:
            raise GitError("Git did not export all selected commits.")
        return data


def _preview(git: _Git, head: str, messages: tuple[_Mail, ...]) -> str:
    # A private index is not enough: apply --cached also creates blob objects.
    # Write both into the temporary directory and only read the original ODB.
    objects = git.directory / "objects"
    objects.mkdir()
    env = {
        **git.env, "GIT_INDEX_FILE": str(git.directory / "index"),
        "GIT_OBJECT_DIRECTORY": str(objects),
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(Path(common_git_dir(git.repo)) / "objects"),
    }
    git.send("read-tree", head, env=env)
    for step, mail in enumerate(messages, 1):
        code, _, _ = git.send(
            "apply", "--cached", "--whitespace=nowarn", "-", data=mail.patch, env=env, check=False,
        )
        if code:
            return (f"Patch {step} does not apply cleanly. Git will try a three-way merge. "
                    "Conflict resolution may be required.")
    return ""


def _checkout(git: _Git) -> str:
    root = Path(git.root)
    return _digest(_json({
        "root": str(root), "admin": str(git.admin), "common": common_git_dir(git.repo),
        "identity": sibling_identity(git.repo, root),
    }))


def _prepare(git: _Git, data: bytes) -> SeriesPlan:
    branch, head = _head(git.repo)
    checkout = _checkout(git)
    messages = _mails(git, data)
    paths = tuple(dict.fromkeys(path for mail in messages for path in mail.paths))
    root = Path(git.root).resolve()
    for path in paths:
        safe_patch_path(root, path)
    notice = _preview(git, head, messages)
    _clean(git.repo, git.args[git.args.index("-c"):], b"\0".join(os.fsencode(p) for p in paths))
    _, index = _index(git)
    if _head(git.repo) != (branch, head) or _checkout(git) != checkout:
        raise GitError(_STALE)
    plan = SeriesPlan(
        branch, head, tuple(m.subject for m in messages), paths, notice, _digest(data),
        tuple(m.paths for m in messages), tuple(m.digest for m in messages),
        tuple(_digest(m.patch) for m in messages), checkout, index,
    )
    if len(_json(asdict(plan))) > MAX_SERIES_BYTES // 2:
        raise GitError("The patch series plan is too large to recover safely.")
    return plan


def check_patch_series(repo: RepositoryManager, data: bytes) -> SeriesPlan:
    """Verify every mail before starting Git am, without changing the checkout."""
    with _session(repo) as git:
        return _prepare(git, data)


def _controls(git: _Git) -> str:
    """Include the remaining emails, Git options and the pending author/message."""
    digest = hashlib.sha256()
    size = 0
    for i, path in enumerate(sorted(git.folder.iterdir())):
        if path.name in (_STATE, _OWNER):
            continue
        if (i > MAX_SERIES_PATCHES + 64 or path.name in ("autostash", "rebasing", "gpg_sign_opt")
                or path.name.endswith(".lock")):
            raise GitError(_STALE)
        info = _safe_info(path)
        size += info.st_size
        if size > 5 * MAX_SERIES_BYTES:
            raise GitError("The Git am state is too large to verify.")
        digest.update(os.fsencode(path.name) + b"\0" + str(info.st_size).encode() + b"\0")
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(65536), b""):
                digest.update(block)
    return digest.hexdigest()


def _tip(git: _Git, plan: SeriesPlan) -> str:
    if (_checkout(git) != plan.checkout
            or _read(git.admin / "HEAD").strip() != f"ref: refs/heads/{plan.branch}".encode()):
        raise GitError(_STALE)
    _safe_info(git.admin / "index")
    for name in (*_OPERATIONS, "index.lock", "HEAD.lock", "ORIG_HEAD.lock"):
        if name != "rebase-apply" and os.path.lexists(git.admin / name):
            raise GitError("Finish the concurrent Git operation before resuming the series.")
    path = Path(common_git_dir(git.repo))
    for part in ("refs", "heads", *plan.branch.split("/")):
        path /= part
        if os.path.lexists(path):
            _safe_info(path, directory=path.is_dir())
    if os.path.lexists(f"{path}.lock"):
        raise GitError("Git has locked the patch series branch.")
    return git.branch_tip(plan)


def _progress(git: _Git, plan: SeriesPlan) -> tuple[int, str]:
    folder = git.folder
    _safe_info(folder, directory=True)
    head = _tip(git, plan)
    step = int(_read(folder / "next", 16))
    if (not 1 <= step <= len(plan.subjects)
            or int(_read(folder / "last", 16)) != len(plan.subjects)
            or _read(folder / "applying", 16).strip()
            or _read(folder / "abort-safety", 128).strip() != head.encode()
            or _read(git.admin / "ORIG_HEAD", 128).strip() != plan.original_sha.encode()
            or _digest(_read(folder / "patch")) != plan.patch_hashes[step - 1]):
        raise GitError(_STALE)
    return step, head


def _checkpoint(git: _Git, plan: SeriesPlan, error: str) -> PatchSeriesState:
    step, head = _progress(git, plan)
    for i in range(step, len(plan.subjects) + 1):
        if _digest(_read(git.folder / f"{i:04d}")) != plan.mail_hashes[i - 1]:
            raise GitError(_STALE)
    conflicts, _ = _index(git)
    # Git may not have the old blob to produce unmerged index entries. In
    # that case an external editor can resolve just this patch's paths.
    paths = plan.step_paths[step - 1]
    if not set(conflicts).issubset(paths):
        raise GitError(_STALE)
    files = conflicts or paths
    _, index = _index(git, files)
    state = PatchSeriesState(
        plan, step, head_sha=head, token=uuid.uuid4().hex,
        error="" if conflicts else (error or "Resolve this patch and stage the changes."),
    )
    saved = _Checkpoint(state, files, index, _controls(git))
    data = _json({"version": 1, **asdict(saved)})
    if len(data) > MAX_SERIES_BYTES:
        raise GitError("The patch series state is too large to recover safely.")
    _save(git.folder / _STATE, data)
    _save(git.folder / _OWNER, _digest(data).encode("ascii"))
    return state


def _load(git: _Git) -> _Checkpoint:
    _safe_info(git.folder, directory=True)
    data = _read(git.folder / _STATE)
    if _read(git.folder / _OWNER, 64) != _digest(data).encode("ascii"):
        raise GitError(_STALE)
    payload = json.loads(data)
    state_data = payload["state"]
    values = state_data.pop("plan")
    for key in ("subjects", "paths", "mail_hashes", "patch_hashes"):
        values[key] = tuple(values[key])
    values["step_paths"] = tuple(tuple(paths) for paths in values["step_paths"])
    plan = SeriesPlan(**values)
    state = PatchSeriesState(plan=plan, **state_data)
    _check_branch(plan.branch)
    _check_id(plan.original_sha, 64 if git.repo.cli else 40)
    files = tuple(payload["files"])
    if (payload["version"] != 1 or state.result_sha
            or not 1 <= len(plan.subjects) <= MAX_SERIES_PATCHES
            or (state.step, state.head_sha) != _progress(git, plan)
            or not files or not set(files).issubset(plan.step_paths[state.step - 1])
            or not set(files).issubset(plan.paths)
            or payload["controls"] != _controls(git)):
        raise GitError(_STALE)
    for path in plan.paths:
        validate_patch_path(path)
    return _Checkpoint(state, files, payload["index"], payload["controls"])


def read_patch_series(repo: RepositoryManager) -> PatchSeriesState | None:
    """Only reconnect to our own Git am, never to an unrelated am or rebase."""
    folder = Path(repo.storage.path) / "rebase-apply"
    if not any(os.path.lexists(folder / name) for name in (_STATE, _OWNER)):
        return None
    with _session(repo) as git:
        return _load(git).state


def _check_edits(git: _Git, saved: _Checkpoint, *, abort: bool) -> None:
    remaining, index = _index(git, saved.files)
    if index != saved.index or not set(remaining).issubset(saved.files):
        raise GitError(_EXTRA)
    if remaining and not abort:
        raise GitError("Resolve and stage all conflicts before continuing the patch series.")
    root = Path(git.root).resolve()
    targets = set()
    for path in saved.state.plan.paths:
        safe_patch_path(root, path)
        targets.add(os.path.normcase(path).replace("\\", "/"))
    dirs = {p[:i] for p in targets for i, char in enumerate(p) if char == "/"}
    status = git.query("status", "--porcelain=v1", "--no-renames", "-z",
                       "--untracked-files=all", "--ignored=matching", "--ignore-submodules=none")
    for row in status.split(b"\0"):
        if not row or row[1:2] == b" ":
            continue
        name = os.fsdecode(row[3:])
        if row.startswith(b"!! "):
            if _untracked_tree_collision(git.repo.storage, name, targets, dirs):
                raise GitError(_EXTRA)
        elif row.startswith(b"?? ") or not abort or name not in remaining:
            raise GitError(_EXTRA)
    for row in git.query("ls-files", "--stage", "-z").split(b"\0"):
        mode, _, name = row.partition(b"\t")
        if os.fsdecode(name) in saved.files and not mode.startswith((b"100644 ", b"100755 ")):
            raise GitError("Only regular files are supported in patch resolutions.")


def _finish(
    git: _Git, plan: SeriesPlan, args: tuple[str, ...], data: bytes = b"", *, abort: bool = False,
) -> PatchSeriesState:
    git.repo.release_handles()
    code, output, error = git.send("am", *args, data=data, check=False)
    if git.folder.exists() and not abort:
        return _checkpoint(git, plan, error or output.decode("utf-8", "replace").strip())
    if code or git.folder.exists():
        raise GitError(error or "Git could not finish applying the patch series.")
    tip = _tip(git, plan)
    if abort and tip != plan.original_sha:
        raise GitError(_STALE)
    return PatchSeriesState(plan, len(plan.subjects), result_sha=tip, head_sha=tip)


def start_patch_series(
    repo: RepositoryManager, data: bytes, plan: SeriesPlan,
) -> PatchSeriesState:
    """Revalidate the approved bytes, checkout and index before starting Git am."""
    with _session(repo) as git, common_worktree_lock(repo):
        if _prepare(git, data) != plan:
            raise GitError(_STALE)
        if os.path.lexists(git.folder) or _tip(git, plan) != plan.original_sha:
            raise GitError(_STALE)
        return _finish(git, plan, _AM, data)


def _resume(
    repo: RepositoryManager, state: PatchSeriesState, *, abort: bool,
) -> PatchSeriesState:
    with _session(repo) as git, common_worktree_lock(repo):
        saved = _load(git)
        if saved.state != state:
            raise GitError(_STALE)
        _check_edits(git, saved, abort=abort)
        if not abort and not git.query(
            "diff", "--cached", "--name-only", "--no-ext-diff", "--no-textconv", "-z", "HEAD", "--",
        ):
            raise GitError(
                "The resolution is empty. Stage a different resolution or abort the patch series."
            )
        if _load(git) != saved:
            raise GitError(_STALE)
        args = ("--abort",) if abort else ("--continue", "--no-gpg-sign")
        return _finish(git, state.plan, args, abort=abort)


def continue_patch_series(repo: RepositoryManager, state: PatchSeriesState) -> PatchSeriesState:
    return _resume(repo, state, abort=False)


def abort_patch_series(repo: RepositoryManager, state: PatchSeriesState) -> None:
    _resume(repo, state, abort=True)

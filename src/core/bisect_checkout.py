"""Local, hook-free Git and checkout preconditions for manual bisect."""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from src.core.exceptions import DirtyWorkTreeError, GitError
from src.core.interactive_rebase import _digest, _json, _read, _safe_info
from src.core.patch_paths import validate_patch_path
from src.core.rebase_plan import _clean, _command, _run, rebase_git_env, rebase_git_options
from src.core.reflog import _directories, _valid_ref
from src.core.repository import RepositoryManager
from src.core.worktree_inventory import WorktreeInfo, _locate

STALE = ("Bisect or HEAD changed outside this session. Preserve your changes, then inspect "
         "git status and git bisect log. Use git bisect reset in the terminal if appropriate.")
DIRTY = ("Preserve staged, modified and untracked files before switching revisions. "
         "Stash or move your changes first, or start bisect in a separate clean worktree.")
_OTHER = ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD",
          "sequencer", "MERGE_AUTOSTASH", "AUTOSTASH", "HEAD.lock", "index.lock")
_DIFF = ("--raw", "-z", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-relative",
         "--ignore-submodules=none", "--submodule=short")


class Checkout:
    """One local checkout. The caller holds its common worktree lock."""

    def __init__(self, repo: RepositoryManager, hooks: str):
        if not repo.storage.workdir:
            raise GitError("Bisect requires a non-bare working directory.")
        self.repo = repo
        self.root = Path(repo.storage.workdir).resolve(strict=True)
        self.admin, self.common = _directories(repo)
        self.width = 64 if repo.cli else 40
        self.options = [
            *rebase_git_options(repo), "-c", f"core.hooksPath={Path(hooks).as_posix()}",
            "-c", "core.splitIndex=false", "-c", "gc.auto=0", "-c", "maintenance.auto=false",
            "-c", "log.showSignature=false", "-c", "checkout.guess=false",
            "-c", "core.warnAmbiguousRefs=true", "-c", "color.ui=false",
            "-c", "log.showNotes=false", "-c", "diff.ignoreSubmodules=none",
        ]
        self.identity = self.checkout_id()

    def query(self, *args: str, **kwargs) -> bytes:
        return _run(self.repo, *self.options, *args, **kwargs)

    def checkout_id(self) -> str:
        row = _locate(WorktreeInfo(
            path=str(self.root), common_dir=str(self.common), is_main=self.admin == self.common,
        ), check_operation=False)
        if Path(row.git_dir) != self.admin:
            raise GitError(STALE)
        if any(os.path.lexists(self.admin / name) for name in _OTHER):
            raise GitError("Finish the other Git operation before continuing bisect.")
        if os.path.lexists(self.common / "info" / "grafts"):
            raise GitError("Bisect cannot verify a repository with grafted history.")
        for folder in (self.admin / "refs", self.admin / "refs" / "bisect"):
            if os.path.lexists(folder):
                _safe_info(folder, directory=True)
        if not (self.admin / "index").is_file():
            raise GitError("Bisect requires an existing commit and working Git index.")
        _safe_info(self.admin / "HEAD")
        _safe_info(self.admin / "index")
        return _digest(_json({"root": row.path, "root_id": row.root_id, "admin": row.git_dir,
                              "admin_id": row.git_dir_id, "common": row.common_dir}))

    def oid(self, value: str) -> str:
        if (not isinstance(value, str) or len(value) != self.width or not value.strip("0")
                or not re.fullmatch("[0-9a-f]+", value)):
            raise GitError(STALE)
        return value

    def resolve(self, value: str) -> str:
        if (not isinstance(value, str) or not value or value.startswith("-")
                or any(c in value for c in "\0\r\n:") or ".." in value):
            raise GitError("Choose one local revision for each bisect boundary.")
        # rev-parse can succeed with an ambiguity warning (e.g. a branch and tag).
        result = subprocess.run(
            _command(self.repo, *self.options, "rev-parse", "--verify", "--end-of-options",
                     f"{value}^{{commit}}"),
            cwd=self.root, env=rebase_git_env(), timeout=30, stdin=subprocess.DEVNULL,
            capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if result.returncode or result.stderr:
            raise GitError(f"Unknown or ambiguous commit {value!r}. Choose a full commit ID.")
        return self.oid(result.stdout.decode("ascii").strip())

    def subjects(self, *commits: str) -> dict[str, str]:
        """One local read for the whole answer log, including skipped revisions."""
        ids = dict.fromkeys(self.oid(sha) for sha in commits)
        data = self.query(
            "log", "--no-walk=unsorted", "--no-patch", "--no-notes", "--no-show-signature",
            "--encoding=UTF-8", "--format=%H%x00%s", "--stdin",
            input_data="\n".join(ids).encode("ascii") + b"\n",
        )
        subjects = {}
        for line in data.rstrip(b"\n").split(b"\n"):
            sha, subject = line.split(b"\0", 1)
            subjects[sha.decode("ascii")] = subject.decode("utf-8", "replace")
        if subjects.keys() != ids.keys():
            raise GitError(STALE)
        return subjects

    def head(self) -> str:
        return _read(self.admin / "HEAD", 8192).decode("utf-8").rstrip("\n")

    def refs(self, branch: str, tip: str) -> dict[str, str]:
        prefixes = ["refs/bisect"]
        if branch:
            ref = f"refs/heads/{branch}"
            if (not _valid_ref(ref) or branch.startswith("-") or branch in ("HEAD", "@")
                    or re.fullmatch(r"[a-fA-F0-9]{40}(?:[a-fA-F0-9]{24})?", branch)):
                raise GitError("Cannot safely restore the original branch name.")
            if os.path.lexists(self.common / f"{ref}.lock"):
                raise GitError("Another process has locked the original branch.")
            path = self.common
            for component in ref.split("/"):
                path /= component
                if not os.path.lexists(path):
                    break  # Packed branches have no loose ref.
                _safe_info(path, directory=path != self.common / ref)
            prefixes.append(ref)
        rows = self.query("for-each-ref", "--format=%(refname)%00%(objectname)%00%(symref)",
                          *prefixes)
        refs = {}
        for row in rows.decode().splitlines():
            name, sha, symbolic = row.split("\0")
            if symbolic:
                raise GitError(STALE)
            if name.startswith("refs/bisect/") and os.path.lexists(self.admin / name):
                _safe_info(self.admin / name)
            refs[name] = self.oid(sha)
        if branch and refs.pop(f"refs/heads/{branch}", None) != tip:
            raise GitError("The original branch moved or was deleted. " + STALE)
        return refs

    def check_branch_free(self, branch: str) -> None:
        if not branch:
            return
        for record in self.query("worktree", "list", "--porcelain", "-z").split(b"\0\0"):
            fields = record.split(b"\0")
            if (f"branch refs/heads/{branch}".encode() in fields
                    and Path(os.fsdecode(fields[0][9:])).resolve() != self.root):
                raise GitError("The original branch is checked out in another worktree.")

    def require_clean(self, original: str, good: str, bad: str) -> None:
        # Include every intermediate version, not just the diff between endpoints.
        # Git checkout can otherwise silently replace ignored local files.
        history = self.query("log", "--format=", "--no-show-signature", "--no-notes",
                             "--root", "-m", *_DIFF, f"{good}..{bad}", "--")
        start = (self.query("diff", *_DIFF, original, bad, "--") if original != bad else b"")
        fields = (history + start).removesuffix(b"\0").split(b"\0") if history or start else []
        names = set()
        for meta, name in zip(fields[::2], fields[1::2], strict=True):
            old, new, *_ = meta.removeprefix(b":").split()
            if any(mode not in (b"000000", b"100644", b"100755") for mode in (old, new)):
                raise GitError("Bisect cannot safely switch links or submodules in this range.")
            validate_patch_path(os.fsdecode(name))
            names.add(name)
        try:
            _clean(self.repo, self.options, b"\0".join(names))
        except DirtyWorkTreeError as exc:
            raise DirtyWorkTreeError(DIRTY) from exc

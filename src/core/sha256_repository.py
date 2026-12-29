"""System Git backend for object formats unsupported by the pygit2 wheel."""
from __future__ import annotations

import os
import re
import subprocess
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryFile

from src.core.exceptions import GitError, GitNotInstalledError, InvalidRefError
from src.core.models import (
    BranchInfo,
    CommitInfo,
    FileChange,
    RemoteInfo,
    StashInfo,
    TagInfo,
)
from src.core.name_status import (
    file_pathspecs,
    parse_name_status,
    parse_raw_numstat,
    patch_pathspecs,
)


def _git(
    cwd: str, args: list[str], *, env: dict[str, str] | None = None,
    allowed: tuple[int, ...] = (0,), timeout: float = 60, output_limit: int | None = None,
    input_data: bytes | None = None,
) -> bytes:
    environment = os.environ.copy()
    environment.update(env or {})
    environment["LC_ALL"] = "C"
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
                "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE",
                "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS"):
        environment.pop(key, None)
    try:
        # A patch can contain a huge single line. Keep at most limit + 1 bytes
        # in Python so the caller can distinguish an exact fit from overflow.
        with (TemporaryFile() if output_limit is not None else nullcontext()) as output:
            result = subprocess.run(
                ["git", "--no-pager", "--no-optional-locks", "--literal-pathspecs", *args],
                cwd=cwd, env=environment, stdout=output or subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=timeout, check=False, input=input_data,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            if output is not None:
                output.seek(0)
                return_data = output.read(output_limit + 1)
            else:
                return_data = result.stdout
    except FileNotFoundError as exc:
        raise GitNotInstalledError("Opening SHA-256 repositories requires Git in PATH.") from exc
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitError(f"Git failed: {exc}") from exc
    if result.returncode not in allowed:
        raise GitError(result.stderr.decode("utf-8", "replace").strip() or
                       f"Git exited with code {result.returncode}.")
    return return_data


def _records(data: bytes, columns: int) -> list[list[str]]:
    """Fields and records are NUL-delimited so commit messages can contain newlines."""
    if not data:
        return []
    fields = data.removesuffix(b"\0").decode("utf-8", "replace").split("\0")
    if len(fields) % columns:
        raise GitError("Incomplete record in Git output.")
    return [fields[i:i + columns] for i in range(0, len(fields), columns)]


@dataclass(frozen=True)
class Sha256Repository:
    path: str  # per-worktree Git directory
    workdir: str | None

    @classmethod
    def open_if_supported(cls, directory: Path) -> Sha256Repository | None:
        if directory.name == ".git" and directory.is_file():
            directory = directory.parent
        data = _git(str(directory), [
            "rev-parse", "--show-object-format", "--is-bare-repository", "--absolute-git-dir",
        ])
        fmt, _, location = data.removesuffix(b"\n").partition(b"\n")
        if fmt != b"sha256":
            return None
        bare, _, raw_path = location.partition(b"\n")
        if not raw_path or bare not in (b"true", b"false"):
            raise GitError("System Git returned an incomplete SHA-256 repository location.")
        git_dir = os.fsdecode(raw_path)
        if bare == b"true":
            return cls(git_dir, None)
        if Path(git_dir).resolve() == directory.resolve():
            # Opening the administrative directory of a main or linked worktree.
            pointer = directory / "gitdir"
            if pointer.is_file():
                try:
                    directory = (directory / os.fsdecode(pointer.read_bytes()).strip()).parent
                except OSError as exc:
                    raise GitError(f"Cannot locate the linked working tree: {exc}") from exc
            else:
                directory = directory.parent
        root = _git(str(directory), ["rev-parse", "--show-toplevel"])
        return cls(git_dir, os.fsdecode(root.removesuffix(b"\n")))

    def git(self, *args: str, **kwargs) -> bytes:
        location = [f"--git-dir={self.path}"]
        if self.workdir:
            location.append(f"--work-tree={self.workdir}")
        return _git(self.workdir or self.path, [*location, *args], **kwargs)

    def text(self, *args: str) -> str:
        return self.git(*args).decode("utf-8", "replace")

    def resolve(self, revision: str) -> str:
        try:
            return self.text("rev-parse", "--verify", "--end-of-options",
                             f"{revision}^{{commit}}").strip()
        except GitError as exc:
            raise InvalidRefError(f"Cannot resolve {revision!r}: {exc}") from exc

    def head_info(self) -> tuple[str | None, str | None]:
        oid = self.git("rev-parse", "--verify", "--quiet", "HEAD", allowed=(0, 1)).strip()
        if not oid:
            return None, None
        ref = self.git("symbolic-ref", "-q", "HEAD", allowed=(0, 1)).decode().strip()
        return oid.decode(), ref.removeprefix("refs/heads/") or "HEAD"

    def history(self, tips: list[str], limit: int) -> list[CommitInfo]:
        if limit <= 0 or not tips:
            return []
        data = self.git("log", "--no-show-signature", "--no-notes", "--no-patch", "--date-order",
                        "--encoding=UTF-8", "-z", f"-n{limit}",
                        "--format=%H%x00%h%x00%B%x00%an%x00%ae%x00%at%x00%cn%x00%ce%x00%ct%x00%P",
                        "--stdin", "--", input_data="\n".join(tips).encode("ascii"))
        return [
            CommitInfo(sha, short, msg, author, email, int(at), committer, ce, int(ct),
                       parents.split())
            for sha, short, msg, author, email, at, committer, ce, ct, parents in _records(data, 10)
        ]

    def count_history(self, tips: list[str]) -> int:
        if not tips:
            return 0
        return int(self.git("rev-list", "--count", "--stdin", "--",
                            input_data="\n".join(tips).encode("ascii")))

    def all_tips(self, extra_tips: list[str] | None = None) -> list[str]:
        # Freeze the OIDs for both log and rev-list. Passing them via stdin
        # avoids exceeding the Windows command-line limit for large ref sets.
        tips = self.text("rev-parse", "--branches", "--remotes", "--tags").splitlines()
        head, _ = self.head_info()
        if head:
            tips.append(head)
        tips.extend(self.resolve(tip) for tip in extra_tips or ())
        return tips

    def branches(self) -> list[BranchInfo]:
        fields = "%(refname)%00%(objectname)%00%(HEAD)%00%(upstream)%00%(upstream:track)"
        records = [row.split("\0") for row in self.text(
            "for-each-ref", f"--format={fields}", "refs/heads", "refs/remotes",
        ).splitlines()]
        targets = {ref: sha for ref, sha, *_ in records}
        branches = []
        for ref, sha, head, upstream, track in records:
            name = ref.split("/", 2)[2]
            if ref.startswith("refs/remotes/"):
                branches.append(BranchInfo(name, is_remote=True, upstream=name, target_sha=sha))
                continue
            ahead = behind = None
            tip = targets.get(upstream)
            if tip:
                counts = dict(re.findall(r"(ahead|behind) (\d+)", track))
                ahead = int(counts.get("ahead", 0))
                behind = int(counts.get("behind", 0))
            tracking = upstream.split("/", 2)[2] if upstream else None
            branches.append(BranchInfo(name, head == "*", False, tracking, sha, tip,
                                       ahead, behind, upstream_ref=upstream or None))
        return branches

    def tags(self) -> list[TagInfo]:
        # Ref names and object IDs cannot contain LF. Tag messages can.
        fmt = ("%(refname:strip=2)%00%(objectname)%00%(*objectname)%00%(objecttype)%00"
               "%(contents)%00%(taggername)%00%(taggeremail:trim)%00")
        data = self.git("for-each-ref", f"--format={fmt}", "refs/tags")
        return [TagInfo(name.removeprefix("\n"), peeled or sha, kind == "tag",
                        message if kind == "tag" else None, tagger or None, email or None)
                for name, sha, peeled, kind, message, tagger, email in
                _records(data.removesuffix(b"\n"), 7)]

    def stashes(self) -> list[StashInfo]:
        rows = _records(self.git("stash", "list", "-z", "--format=%H%x00%P%x00%at%x00%gs"), 4)
        return [StashInfo(i, message, sha, parents.split()[0], int(timestamp))
                for i, (sha, parents, timestamp, message) in enumerate(rows)]

    def remotes(self) -> list[RemoteInfo]:
        def setting(name: str, key: str) -> str:
            return self.git("config", "--get-all", f"remote.{name}.{key}",
                            allowed=(0, 1)).decode().rstrip("\n")

        result = []
        for name in self.text("remote").splitlines():
            result.append(RemoteInfo(name, self.text("remote", "get-url", "--", name).strip(),
                                     setting(name, "fetch"), setting(name, "push")))
        return result

    def commit_diff(self, revision: str, options: list[str], paths: list[str]) -> bytes:
        sha = self.resolve(revision)
        show = (
            "-c", "core.quotePath=false", "show", "--format=", "--no-notes", "--no-show-signature",
            "--no-color", "--no-ext-diff", "--no-textconv", "--root", "--diff-merges=first-parent",
            "--find-renames",
        )
        if len(paths) == 1:
            # A pathspec on just one end of a rename turns it into a deletion
            # or addition. Inspect only names before requesting the selected patch.
            path = paths[0]
            if not isinstance(path, str) or not path or "\0" in path:
                raise GitError("Expected a file path relative to the repository.")
            names = self.git(*show, "--name-status", "-z", sha, "--")
            paths = patch_pathspecs(parse_name_status(names), path)
            if not paths:
                return b""
            show = ("--no-literal-pathspecs", *show)
        return self.git(*show, *options, sha, "--", *paths)

    def changes(self, revision: str, *, include_line_stats: bool = False) -> list[FileChange]:
        if include_line_stats:
            try:
                data = self.commit_diff(revision, ["--raw", "--numstat", "-z"], [])
                return parse_raw_numstat(data)
            except InvalidRefError:
                raise
            except GitError:
                # Missing blobs can prevent counting while tree names are still available.
                pass
        data = self.commit_diff(revision, ["--name-status", "-z"], [])
        return [FileChange(c.path, c.status) for c in parse_name_status(data)]

    def blob(self, revision: str | None, path: str, limit: int | None = None) -> bytes:
        """Read a regular file by immutable object ID, checking size before loading it."""
        if revision is None:
            data = self.git("--no-literal-pathspecs", "ls-files", "--stage", "-z", "--",
                            *file_pathspecs(path))
        else:
            data = self.git("ls-tree", "-z", revision, "--", path)
        header, _, filename = data.removesuffix(b"\0").partition(b"\t")
        if not header or header.startswith(b"040000 tree "):
            raise KeyError(path)
        if os.fsdecode(filename) != path:
            raise GitError(f"Expected a single regular file at {path!r}.")
        mode, second, third = header.split()
        if revision is None and third != b"0":
            raise GitError(f"Resolve the index conflict for {path!r} before previewing it.")
        if mode not in (b"100644", b"100755"):
            raise GitError("Preview supports regular files, not symlinks or submodules.")
        oid = (second if revision is None else third).decode("ascii")
        if limit is not None and int(self.text("cat-file", "-s", oid)) > limit:
            raise GitError(f"File exceeds the history preview limit ({limit} bytes).")
        return self.git("cat-file", "blob", oid)

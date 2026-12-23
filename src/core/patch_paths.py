"""Path checks shared by plain diffs and the individual diffs of a mail series."""
from __future__ import annotations

import os
import re
import stat
import subprocess
import unicodedata
from io import BytesIO
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory

from src.core.exceptions import GitError
from src.core.patches import MAX_PATCH_BYTES
from src.core.rebase_plan import rebase_git_env
from src.core.reflog import _is_link

_HUNK = re.compile(rb"@@ -[0-9]+(?:,([0-9]+))? \+[0-9]+(?:,([0-9]+))? @@")
_MODE = re.compile(rb"(?:new file mode|deleted file mode|old mode|new mode|index [a-fA-F0-9.]+)"
                   rb" ([0-7]+)$")


def validate_patch_path(path: str) -> str:
    """Reject absolute paths, traversal, ADS, device names and Git directory aliases."""
    if len(path) > 4096 or path.count("/") >= 256:
        raise GitError("A patch path is too long or too deeply nested.")
    for part in path.split("/"):
        key = unicodedata.normalize("NFKC", part).casefold()
        if (not key or key.endswith((".", " ")) or key in (".git", "..", ".")
                or re.fullmatch(r"\.?git~[0-9]+", key) or PureWindowsPath(key).is_reserved()
                or any(c in '\\/:*?"<>|' or unicodedata.category(c) in ("Cc", "Cf", "Cs")
                       for c in key)):
            raise GitError(f"Unsafe or unsupported patch path: {path!r}.")
    return path


def safe_patch_path(root: Path, path: str) -> Path:
    """Inspect every existing component, including junctions and nested repositories."""
    validate_patch_path(path)
    target = root
    try:
        parts = path.split("/")
        for i, part in enumerate(parts):
            target /= part
            try:
                info = target.lstat()
            except FileNotFoundError:
                continue
            if _is_link(info):
                raise GitError(f"A link or junction blocks patching {path!r}.")
            if i + 1 == len(parts):
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise GitError(f"Expected a regular file at {path!r}.")
            elif not stat.S_ISDIR(info.st_mode) or os.path.lexists(target / ".git"):
                raise GitError(f"A file or nested repository blocks patching {path!r}.")
        if target.resolve() != target:
            raise GitError(f"Redirected patch path: {path!r}.")
        return target
    except (OSError, RuntimeError, ValueError) as exc:
        raise GitError(f"Cannot inspect patch path {path!r}: {exc}") from exc


def isolated_git(folder: Path, *args: str, data: bytes = b"") -> bytes:
    """Use only the temporary repository, without user config, hooks or external drivers."""
    env = {
        **rebase_git_env(), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_ATTR_NOSYSTEM": "1", "GIT_CEILING_DIRECTORIES": str(folder.parent),
    }
    try:
        result = subprocess.run(
            ["git", "--no-pager", "--no-optional-locks", "--literal-pathspecs",
             "-c", "core.autocrlf=false", "-c", "core.fsmonitor=false",
             "-c", f"core.hooksPath={os.devnull}", *args],
            env=env, cwd=folder, input=data, capture_output=True, timeout=60, check=False,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitError(f"Cannot check the patch with Git: {exc}") from exc
    if result.returncode:
        raise GitError(result.stderr.decode("utf-8", "replace").strip() or "Invalid patch.")
    return result.stdout


def _headers(data: bytes) -> None:
    if not isinstance(data, bytes) or len(data) > MAX_PATCH_BYTES or not data.strip():
        raise GitError("Choose a non-empty patch up to 32 MiB.")
    if b"\0" in data or re.search(rb"(?m)^(GIT binary patch|Binary files )", data):
        raise GitError("Binary patches are not supported.")
    if not data.startswith((b"diff --git ", b"--- ")):
        raise GitError("Expected a unified diff. Use the mail series action for format-patch.")
    # Git -p1 would otherwise turn '/outside' or '../outside' into 'outside'.
    # Consume hunk ranges so deleted text starting '-- ' is not mistaken for a path.
    old = new = 0
    for raw in BytesIO(data):
        line = raw.removesuffix(b"\n").removesuffix(b"\r")
        if old or new:
            if line.startswith(b"\\ "):
                continue
            old -= line[:1] != b"+"
            new -= line[:1] != b"-"
            if old < 0 or new < 0:
                raise GitError("Invalid patch hunk.")
            continue
        if hunk := _HUNK.match(line):
            old, new = (int(value or 1) for value in hunk.groups())
        elif line.startswith(b"diff --git "):
            if not (line.startswith((b"diff --git a/", b'diff --git "a/'))
                    and (b" b/" in line or b' "b/' in line)):
                raise GitError("Expected safe Git paths with a/ and b/ prefixes.")
        elif line.startswith((b"--- ", b"+++ ")):
            prefix = b"a/" if line.startswith(b"--- ") else b"b/"
            name = line[4:].split(b"\t")[0]
            if name != b"/dev/null" and not name.startswith((prefix, b'"' + prefix)):
                raise GitError("Expected safe Git paths with a/ and b/ prefixes.")
            if name.startswith(prefix):
                validate_patch_path(name[2:].decode("utf-8"))
        elif line.startswith((b"copy from ", b"copy to ")):
            raise GitError("Copy patches are not supported. Export the new file separately.")
        elif mode := _MODE.fullmatch(line):
            if mode.group(1) not in (b"100644", b"100755"):
                raise GitError("Patches for symbolic links or submodules are not supported.")


def _names(folder: Path, data: bytes, *options: str) -> list[str]:
    output = isolated_git(folder, "apply", "-p1", "--numstat", "-z", *options, "-", data=data)
    paths = []
    for record in output.split(b"\0"):
        if not record:
            continue
        additions, deletions, name = record.split(b"\t", 2)
        if not additions.isdigit() or not deletions.isdigit():
            raise GitError("Binary patches are not supported.")
        paths.append(validate_patch_path(name.decode("utf-8")))
    return paths


def patch_parents(path: str):
    """Relative Git directory prefixes, from the immediate parent to the top."""
    while "/" in path:
        path = path.rpartition("/")[0]
        yield path


def patch_paths(data: bytes) -> tuple[str, ...]:
    """Ask Git for both sides, since --numstat alone omits rename sources."""
    try:
        _headers(data)
        with TemporaryDirectory(prefix="git-py-pp-") as directory:
            before = reversed(_names(Path(directory), data, "--reverse"))
            after = _names(Path(directory), data)
        paths = []
        seen = set()
        for old, new in zip(before, after, strict=True):
            for path in dict.fromkeys((old, new)):
                key = unicodedata.normalize("NFC", path).casefold()
                if key in seen:
                    raise GitError(f"Repeated or ambiguous patch destination: {path!r}.")
                seen.add(key)
                paths.append(path)
        if not paths:
            raise GitError("Git found no changes in this patch.")
        if any(parent in seen for path in seen for parent in patch_parents(path)):
            raise GitError("The patch would replace a file with a directory.")
        return tuple(paths)
    except (OSError, ValueError, RuntimeError) as exc:
        raise GitError(f"Invalid patch paths: {exc}") from exc

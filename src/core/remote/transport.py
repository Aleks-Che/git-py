"""Blocking Git transports. Call them on the session's worker, never the UI thread."""
from __future__ import annotations

import math
import os
import re
import secrets
import shlex
import stat
import subprocess
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from src.core.exceptions import (
    AuthError,
    GitError,
    GitNotInstalledError,
    MergeConflictError,
    NetworkError,
    RebaseConflictError,
    RemoteTransportError,
    RepositoryNotFoundError,
    SshConnectionError,
)
from src.core.remote.progress import stream_network
from src.core.remote.target import (
    GIT_ENV,
    SshTarget,
    check_urls,
    git_argv,
    ssh_directory,
    ssh_prefix,
)

_POSIX = os.name == "posix"
MARKERS = ("@worktree-markers",)
OPERATION_INFO = ("@operation-info",)
FILE_LIMIT = 16 * 1024 * 1024
_FILE_MARKERS = ("MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_START")
_DIR_MARKERS = ("rebase-merge", "rebase-apply", "sequencer")
# The resolver can inspect only these control files. Never accept a path
# from a caller, e.g. to read arbitrary admin data, config or credentials.
_CONTROL_FILES = (
    "MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "MERGE_AUTOSTASH",
    "rebase-merge/head-name", "rebase-merge/orig-head", "rebase-merge/onto",
    "rebase-merge/stopped-sha", "rebase-merge/msgnum", "rebase-merge/git-rebase-todo",
    "rebase-merge/autostash", "rebase-merge/update-refs", "rebase-merge/gpg_sign_opt",
    "rebase-merge/strategy", "rebase-merge/strategy_opts", "rebase-merge/refs-to-delete",
)
_CONTROL_LIMIT = 1024 * 1024
_READ_ENV = {
    "GIT_OPTIONAL_LOCKS": "0", "GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_EDITOR": "true", "GIT_SEQUENCE_EDITOR": "true", "GIT_MERGE_AUTOEDIT": "no",
}
_READ_OPTIONS = (
    "-c", "core.fsmonitor=false", "-c", "log.showSignature=false", "-c", "color.ui=false",
    "-c", "core.quotePath=false", "-c", "submodule.recurse=false", "-c", "diff.submodule=short",
    "-c", "protocol.allow=never",
)
_NETWORK_ENV = {
    "GIT_ALLOW_PROTOCOL": "file:git:ssh:http:https",
    "GIT_NO_LAZY_FETCH": "1", "GIT_NO_REPLACE_OBJECTS": "1",
}
_NETWORK_OPTIONS = (
    "--no-pager", "-c", "core.fsmonitor=false", "-c", "credential.helper=",
    "-c", "submodule.recurse=false", "-c", "push.autoSetupRemote=false",
    "-c", "push.gpgSign=false", "-c", "gc.auto=0", "-c", "fetch.writeCommitGraph=false",
)
_FILTER_KEYS = (
    "config", "-z", "--name-only", "--get-regexp", r"^filter\..*\.(process|clean|smudge|required)$",
)
_CREATE_FLAGS = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
_CONFLICT = re.compile(rb"^(?:(?:fatal|error): )?conflict\b", re.MULTILINE | re.IGNORECASE)
_CONNECTION_FAILURES = (
    b"connection reset", b"connection closed", b"closed by remote host", b"broken pipe",
    b"connection aborted", b"connection failed", b"failed to connect", b"no route to host",
    b"network is unreachable", b"network unreachable", b"host is down", b"host unreachable",
    b"network is down", b"disconnected from", b"lost connection",
)
_ENV_KEYS = {
    "PATH", "HOME", "USER", "LOGNAME", "USERPROFILE", "SYSTEMROOT", "COMSPEC",
    "WINDIR", "HOMEDRIVE", "HOMEPATH", "TEMP", "TMP", "TMPDIR", "LOCALAPPDATA",
    "APPDATA", "PROGRAMDATA", "SSH_AUTH_SOCK", "XDG_CONFIG_HOME",
}


def check_file_path(path: str) -> None:
    """Only literal, root-relative paths. Never cross into Git admin data."""
    if (not isinstance(path, str) or "\0" in path or "\\" in path
            or re.match(r"^[A-Za-z]:", path)
            or any(part.lower().rstrip(" .") in ("", ".git", "git~1")
                   for part in path.split("/"))):
        raise RemoteTransportError("Expected a file path relative to the repository.")


def _checked_file(data: bytes) -> bytes:
    if len(data) > FILE_LIMIT:
        raise RemoteTransportError("This file exceeds the 16 MiB preview limit.")
    return data


@dataclass(frozen=True)
class WorktreeFile:
    """Exact bytes and permission bits. None represents a missing file."""

    data: bytes = field(repr=False)
    mode: int

    def __post_init__(self) -> None:
        if (not isinstance(self.data, bytes) or type(self.mode) is not int
                or not 0 <= self.mode <= 0o777):
            raise RemoteTransportError("Only ordinary files can be changed.")
        _checked_file(self.data)


def _environment() -> dict[str, str]:
    # In particular don't inherit another checkout's GIT_DIR, SSH overrides,
    # credentials or unrelated variables matched by an alias's SendEnv.
    return {k: v for k, v in os.environ.items() if k.upper() in _ENV_KEYS} | GIT_ENV


@dataclass(frozen=True)
class CompletedRemoteCommand:
    stdout: bytes = field(repr=False)
    stderr: bytes = field(repr=False)
    returncode: int

    def raise_for_status(self, git_args: Sequence[str] = (), *, ssh: bool = True) -> None:
        raise_for_status(self, git_args, ssh=ssh)


def raise_for_status(
    result: CompletedRemoteCommand, git_args: Sequence[str] = (), *, ssh: bool = True,
) -> None:
    """Map diagnostics without interpolating remote output, URLs or arguments."""
    code = result.returncode
    if not code:
        return
    # Progress may precede the diagnostic. Avoid duplicating arbitrary blob output.
    error = result.stderr[-16384:].lower()
    if code == 127 or b"git: command not found" in error or b"git: not found" in error:
        where = "on the SSH server" if ssh else "locally"
        raise GitNotInstalledError(f"Git was not found {where}. Check the executable and PATH.")
    if b"host key verification failed" in error or b"host identification has changed" in error:
        raise AuthError("SSH host key verification failed. Verify the key in known_hosts.")
    if b"bad configuration option" in error:
        raise RemoteTransportError("Check your OpenSSH version and SSH configuration.")
    if b"fatal: cannot change to" in error or b"fatal: cannot chdir to" in error:
        raise RepositoryNotFoundError(
            "Cannot open the repository directory. Check the path and directory permissions."
        )
    if b"detected dubious ownership" in error:
        raise RepositoryNotFoundError(
            "Git refused to open the repository. Check its ownership on the Git host."
        )
    if b"destination path" in error and b"already exists" in error:
        raise RemoteTransportError("The destination is not empty. Choose another directory.")
    if b"could not create work tree" in error or b"could not create leading directories" in error:
        raise RemoteTransportError("Cannot create the destination. Check the path and permissions.")
    if (b"permission denied" in error or b"authentication failed" in error
            or b"could not read username" in error or b"terminal prompts disabled" in error
            or b"returned error: 401" in error or b"returned error: 403" in error
            or b"too many authentication failures" in error):
        if ssh and code == 255:
            raise AuthError("SSH authentication failed. Check the user, key and local SSH agent.")
        raise AuthError(
            "Git access denied. Check repository permissions and credentials on the Git host."
        )
    # Git on the server can itself invoke ssh to reach an upstream. Only a
    # connection diagnostic from the outer OpenSSH process warrants reconnect.
    timed_out = b"timed out" in error or b"connection timeout" in error
    unknown_host = b"could not resolve" in error or b"name resolution" in error
    refused = b"connection refused" in error
    disconnected = any(part in error for part in _CONNECTION_FAILURES)
    if ssh and code == 255:
        if timed_out:
            raise SshConnectionError("SSH connection timed out. Check the host, port and network.")
        if unknown_host:
            raise SshConnectionError("Cannot resolve the SSH host. Check the host name and DNS.")
        if refused:
            raise SshConnectionError("SSH connection refused. Check the port and SSH service.")
        if disconnected:
            raise SshConnectionError("SSH server unreachable. Check the network and reconnect.")
        raise RemoteTransportError("SSH command failed. Check your SSH settings and server access.")
    if timed_out:
        raise NetworkError("Git connection timed out. Check upstream availability.")
    if unknown_host or refused or disconnected or b"ssl certificate problem" in error:
        raise NetworkError("Git cannot reach the upstream. Check its URL and network access.")
    # A missing repository can itself be named "conflict". Match the diagnostic
    # prefix so clone failures never route the user to the merge resolver.
    if code in (1, 128) and (_CONFLICT.search(error) or _CONFLICT.search(result.stdout[-16384:])):
        if "rebase" in git_args or b"rebase" in error:
            raise RebaseConflictError("Rebase stopped due to conflicts.")
        raise MergeConflictError("Merge stopped due to conflicts.")
    if b"not a git repository" in error or b"repository not found" in error:
        raise RepositoryNotFoundError("Cannot open the repository. Check the path and access.")
    raise RemoteTransportError(f"Git command failed with exit code {code}.")


class CommandTransport(ABC):
    """Run Git with literal arguments and preserve binary stdin, stdout and stderr."""

    _ssh = False

    def __init__(self, path: str | os.PathLike[str] | None = None) -> None:
        self.path = os.fspath(path) if path is not None else None
        self._closed = False

    def __enter__(self):
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._closed = True

    @abstractmethod
    def _argv(self, git_args: Sequence[str], timeout: float) -> list[str]: ...

    def run(
        self, git_args: Sequence[str], *, timeout: float | None = None,
        stdin_bytes: bytes | None = None, check: bool = True,
    ) -> CompletedRemoteCommand:
        seconds = self._timeout(timeout)
        argv = self._argv(git_args, seconds)
        completed = self._execute(argv, seconds, stdin_bytes)
        if check:
            completed.raise_for_status(git_args, ssh=self._ssh)
        return completed

    def _timeout(self, timeout: float | None) -> float:
        if self._closed:
            raise RemoteTransportError("This Git session has closed.")
        seconds = 30 if timeout is None else timeout
        if type(seconds) not in (int, float) or not 0 < seconds <= 2_147_483:
            raise RemoteTransportError("Invalid Git command timeout.")
        return seconds

    def _execute(
        self, argv: list[str], seconds: float, stdin_bytes: bytes | None = None,
        *, read_only: bool = False,
    ) -> CompletedRemoteCommand:
        if stdin_bytes is not None and not isinstance(stdin_bytes, bytes):
            raise RemoteTransportError("Git input must be bytes.")
        env = _environment()
        if read_only:
            env.update(_READ_ENV)
        try:
            result = subprocess.run(
                argv, shell=False, env=env, timeout=seconds,
                check=False, capture_output=True, creationflags=_CREATE_FLAGS,
                stdin=subprocess.DEVNULL if stdin_bytes is None else None, input=stdin_bytes,
            )
        except subprocess.TimeoutExpired:
            if self._ssh:
                raise NetworkError(
                    f"SSH command timed out after {seconds:g} s. Check the server before retrying."
                ) from None
            raise RemoteTransportError(f"Git command timed out after {seconds:g} s.") from None
        except FileNotFoundError:
            if self._ssh:
                raise RemoteTransportError(
                    "OpenSSH client not found. Install ssh or check PATH."
                ) from None
            raise GitNotInstalledError("Git was not found locally. Check PATH.") from None
        except (OSError, ValueError):
            raise RemoteTransportError("Cannot start the command. Check permissions.") from None
        return CompletedRemoteCommand(result.stdout, result.stderr, result.returncode)

    def read(
        self, git_args: Sequence[str], *, timeout: float | None = None,
        stdin_bytes: bytes | None = None, check: bool = True,
    ) -> CompletedRemoteCommand:
        """Run an application read query without lazy fetches or external filters."""
        return self.run_guarded(git_args, timeout=timeout, stdin_bytes=stdin_bytes, check=check)

    def run_guarded(
        self, git_args: Sequence[str], *, timeout: float | None = None,
        stdin_bytes: bytes | None = None, check: bool = True,
    ) -> CompletedRemoteCommand:
        """Keep filters, hooks and network access disabled for repository writes too."""
        completed, = self._read_many([git_args], self._timeout(timeout), stdin_bytes)
        if check:
            completed.raise_for_status(git_args, ssh=self._ssh)
        return completed

    def run_network(
        self, git_args: Sequence[str], *, timeout: float | None = None,
        progress: Callable[[int], None] | None = None, check: bool = True,
    ) -> CompletedRemoteCommand:
        """Only explicit transfers can access upstreams. Stream Git's stderr as percentages."""
        seconds = self._timeout(timeout)
        check_urls(git_argv(git_args, self.path))
        if git_args[0] not in ("fetch", "push", "ls-remote"):
            raise RemoteTransportError("Expected an explicit Git network operation.")
        hooks = "/dev/null" if self._ssh else os.devnull
        args = [*_NETWORK_OPTIONS, "-c", f"core.hooksPath={hooks}", *git_args]
        argv = self._network_argv(args, seconds)
        try:
            result = CompletedRemoteCommand(*stream_network(
                argv, _environment() | _NETWORK_ENV, seconds, progress,
            ))
        except TimeoutError:
            raise NetworkError(
                f"Git transfer timed out after {seconds:g} s. Check the server before retrying."
            ) from None
        except FileNotFoundError:
            if self._ssh:
                raise RemoteTransportError(
                    "OpenSSH client not found. Install ssh or check PATH."
                ) from None
            raise GitNotInstalledError("Git was not found locally. Check PATH.") from None
        except (GitError, OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            raise RemoteTransportError("Cannot complete Git transfer. Check the server.") from None
        if check:
            result.raise_for_status(git_args, ssh=self._ssh)
        return result

    def _network_argv(self, args: list[str], seconds: float) -> list[str]:
        return self._argv(args, seconds)

    def run_batch(
        self, commands: Sequence[Sequence[str]], *, timeout: float | None = None,
    ) -> list[CompletedRemoteCommand]:
        """Run independent read queries. Callers handle each Git exit code separately."""
        seconds = self._timeout(timeout)
        return self._read_many(commands, seconds, None) if commands else []

    def _read_many(
        self, commands: Sequence[Sequence[str]], seconds: float, data: bytes | None,
    ) -> list[CompletedRemoteCommand]:
        raise RemoteTransportError("This transport does not support repository reads.")

    def read_worktree_file(self, path: str, *, timeout: float | None = None) -> bytes | None:
        """Return None only for a missing file, allowing a deleted-file fallback."""
        file = self.read_worktree_snapshot(path, timeout=timeout)
        return file.data if file is not None else None

    def read_worktree_snapshot(
        self, path: str, *, timeout: float | None = None,
    ) -> WorktreeFile | None:
        raise RemoteTransportError("This transport does not support working tree reads.")

    def replace_worktree_file(
        self, path: str, expected: WorktreeFile | None, desired: WorktreeFile | None, *,
        timeout: float | None = None,
    ) -> None:
        """Publish a checked replacement, an exclusive creation or a checked deletion."""
        raise RemoteTransportError("This transport does not support working tree writes.")


class LocalTransport(CommandTransport):
    def _argv(self, git_args: Sequence[str], timeout: float) -> list[str]:
        return git_argv(git_args, self.path)

    def read_worktree_snapshot(
        self, path: str, *, timeout: float | None = None,
    ) -> WorktreeFile | None:
        self._timeout(timeout)
        check_file_path(path)
        if not self.path or (os.name == "nt" and ":" in path):
            raise RemoteTransportError("Invalid working tree path.")
        try:
            root = Path(self.path).resolve(strict=True)
            file = root
            for name in path.split("/"):
                file /= name
                metadata = file.lstat()
                if stat.S_ISLNK(metadata.st_mode) or (
                    getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                ):
                    raise RemoteTransportError("Cannot read through a symbolic link.")
                if stat.S_ISDIR(metadata.st_mode) and (
                    (file / ".git").exists() or (file / ".git").is_symlink()
                ):
                    raise RemoteTransportError("Cannot read through a nested Git repository.")
            if not stat.S_ISREG(metadata.st_mode) or not file.resolve().is_relative_to(root):
                raise RemoteTransportError("Preview requires a regular working tree file.")
            with file.open("rb") as stream:
                if not os.path.samestat(metadata, os.fstat(stream.fileno())):
                    raise RemoteTransportError("The file changed while opening. Refresh to retry.")
                return WorktreeFile(stream.read(FILE_LIMIT + 1), stat.S_IMODE(metadata.st_mode))
        except FileNotFoundError:
            return None
        except (ValueError, OSError):
            raise RemoteTransportError("Cannot read the working tree file.") from None

    def replace_worktree_file(
        self, path: str, expected: WorktreeFile | None, desired: WorktreeFile | None, *,
        timeout: float | None = None,
    ) -> None:
        def verify() -> None:
            if self.read_worktree_snapshot(path, timeout=timeout) != expected:
                raise RemoteTransportError("The file changed on disk. Refresh and retry.")

        verify()
        try:
            parent = Path(self.path).resolve(strict=True)
            *folders, name = path.split("/")
            for folder in folders:
                parent /= folder
                if expected is None and desired is not None:
                    parent.mkdir(exist_ok=True)
                metadata = parent.lstat()
                attrs = getattr(metadata, "st_file_attributes", 0)
                if (not stat.S_ISDIR(metadata.st_mode) or attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT
                        or (parent / ".git").exists() or (parent / ".git").is_symlink()):
                    raise RemoteTransportError("Unsafe path or nested Git repository.")
            target = parent / name
            if desired is None:
                if expected is not None:
                    verify()
                    target.unlink()
                return
            with tempfile.TemporaryDirectory(dir=parent, prefix=".git-py-") as directory:
                candidate = Path(directory) / "next"
                with candidate.open("xb") as stream:
                    stream.write(desired.data)
                    stream.flush()
                    os.fsync(stream.fileno())
                candidate.chmod(desired.mode)
                verify()
                if expected is not None:
                    os.replace(candidate, target)
                elif os.name == "nt":
                    candidate.rename(target)
                else:
                    os.link(candidate, target)
        except (ValueError, OSError):
            raise RemoteTransportError("Cannot replace the working tree file.") from None

    def _read_many(
        self, commands: Sequence[Sequence[str]], seconds: float, data: bytes | None,
    ) -> list[CompletedRemoteCommand]:
        prefix = [*_READ_OPTIONS, "-c", f"core.hooksPath={os.devnull}"]

        def query(args: Sequence[str], stdin: bytes | None = None) -> CompletedRemoteCommand:
            argv = self._argv([*prefix, *args], seconds)
            return self._execute(argv, seconds, stdin, read_only=True)

        config = query(_FILTER_KEYS)
        if config.returncode not in (0, 1):
            config.raise_for_status(ssh=False)
        for key in set(config.stdout.split(b"\0")) - {b""}:
            if b"=" in key or b"\n" in key:
                raise RemoteTransportError("Cannot disable an invalid Git filter.")
            value = "false" if key.endswith(b".required") else ""
            try:
                prefix.extend(("-c", f"{key.decode()}={value}"))
            except UnicodeError:
                raise RemoteTransportError("Invalid Git filter name.") from None
        results = []
        for args in commands:
            git_argv(args)
            if tuple(args) in (MARKERS, OPERATION_INFO):
                result = query(["rev-parse", "--git-dir"])
                if not result.returncode:
                    root = Path(self.path or ".") / os.fsdecode(result.stdout.removesuffix(b"\n"))
                    if tuple(args) == OPERATION_INFO:
                        results.append(_control_files(root))
                        continue
                    marks = [name for name in _FILE_MARKERS if (root / name).is_file()]
                    marks.extend(name for name in _DIR_MARKERS if (root / name).is_dir())
                    names = "".join(name + "\n" for name in marks)
                    result = CompletedRemoteCommand(names.encode(), result.stderr, 0)
            else:
                result = query(args, data)
            results.append(result)
        return results


def _control_files(root: Path) -> CompletedRemoteCommand:
    """Mirror the fixed server-side operation metadata query for local tests."""
    data = bytearray()
    unsafe = CompletedRemoteCommand(b"", b"", 65)
    try:
        for name in ("rebase-merge", *_CONTROL_FILES):
            path = root / name
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if (stat.S_ISLNK(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                return unsafe
            if name == "rebase-merge":
                if not stat.S_ISDIR(info.st_mode):
                    return unsafe
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_size > _CONTROL_LIMIT:
                return unsafe
            with path.open("rb") as stream:
                if not os.path.samestat(info, os.fstat(stream.fileno())):
                    return unsafe
                value = stream.read(_CONTROL_LIMIT + 1)
            if len(value) != info.st_size or b"\0" in value:
                return unsafe
            data.extend(f"{name}\0{len(value)}\0".encode() + value)
    except (OSError, ValueError):
        return unsafe
    return CompletedRemoteCommand(bytes(data), b"", 0)


_ENTER_REPO = """
CDPATH=
unset GIT_DIR GIT_COMMON_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_OBJECT_DIRECTORY
unset GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_CONFIG_PARAMETERS GIT_CONFIG_COUNT GIT_EXTERNAL_DIFF
case "$1" in -*) dir="./$1" ;; *) dir="$1" ;; esac
shift
cd -P "$dir" 2>/dev/null || { echo 'fatal: cannot change to repository' >&2; exit 128; }
"""

# Only key names are inspected, on the host. Map embedded newlines to '='
# before splitting NUL records, reject them, and keep each option one literal
# argument. Neither filter commands nor the rest of the config go over SSH.
_FILTER_GUARD = r"""
set -f
command -v git >/dev/null || exit 127
keys=$(
    { git config -z --name-only --get-regexp '^filter\..*\.(process|clean|smudge|required)$' \
        </dev/null || { [ "$?" = 1 ] || printf '=error'; }; } | tr '\000\012' '\012='
) || exit 124
IFS='
'
for key in $keys; do
    case "$key" in
        *=*) exit 124 ;;
        filter.*.required) set -- "$@" -c "$key=false" ;;
        filter.*.process|filter.*.smudge|filter.*.clean) set -- "$@" -c "$key=" ;;
        *) exit 124 ;;
    esac
done
unset IFS
"""

_FILE_MODE = """
file_mode() {
    stat -c '%a' "$1" 2>/dev/null || stat -f '%Lp' "$1"
}
"""

_READ_FILE = _FILE_MODE + """
while [ "$#" -gt 1 ]; do
    [ ! -L "./$1" ] || exit 65
    [ -e "./$1" ] || exit 64
    expected="${PWD%/}/$1"
    cd -P "./$1" && [ "$PWD" = "$expected" ] || exit 65
    [ ! -e .git ] && [ ! -L .git ] || exit 65
    shift
done
[ ! -L "./$1" ] || exit 65
[ -e "./$1" ] || exit 64
[ -f "./$1" ] || exit 65
file_mode "./$1" || exit 65
dd if="./$1" bs=65536 count=257
"""

# stdin contains two byte strings with explicit lengths. A truncated channel
# must never publish a partial file. No contents are passed in command arguments.
_WRITE_FILE = _FILE_MODE + """
old_mode=$1 new_mode=$2 old_len=$3 new_len=$4
shift 4
while [ "$#" -gt 1 ]; do
    [ ! -L "./$1" ] || exit 65
    if [ ! -e "./$1" ]; then
        [ "$old_mode" = missing ] && [ "$new_mode" != missing ] || exit 66
        mkdir "./$1" || exit 65
    fi
    expected="${PWD%/}/$1"
    cd -P "./$1" && [ "$PWD" = "$expected" ] || exit 65
    [ ! -e .git ] && [ ! -L .git ] || exit 65
    shift
done
target="./$1"
[ ! -L "$target" ] || exit 65
prior_mask=$(umask)
umask 077
tmp=$(mktemp -d ./.git-py-XXXXXXXX) || exit 67
trap 'rm -f "$tmp/request" "$tmp/next"; rmdir "$tmp"' EXIT
trap 'exit 67' HUP INT TERM
cat > "$tmp/request" || exit 67
[ "$(wc -c < "$tmp/request")" -eq "$((old_len + new_len))" ] || exit 67
if [ "$new_mode" != missing ]; then
    tail -c "$new_len" "$tmp/request" > "$tmp/next" || exit 67
    [ "$(wc -c < "$tmp/next")" -eq "$new_len" ] || exit 67
    chmod "$new_mode" "$tmp/next" || exit 67
fi
umask "$prior_mask"
[ ! -L "$target" ] || exit 65
if [ "$old_mode" = missing ]; then
    [ ! -e "$target" ] || exit 66
    if [ "$new_mode" != missing ]; then ln "$tmp/next" "$target" || exit 67; fi
else
    [ -f "$target" ] && [ "$(file_mode "$target")" = "$old_mode" ] || exit 66
    [ "$(wc -c < "$target")" -eq "$old_len" ] || exit 66
    head -c "$old_len" "$tmp/request" | cmp -s - "$target" || exit 66
    if [ "$new_mode" = missing ]; then
        rm "$target" || exit 67
    else
        mv -f "$tmp/next" "$target" || exit 67
    fi
fi
"""


_READ_CONTROLS = r"""
(
    admin=$(git "$@" rev-parse --git-dir) || exit 65
    [ ! -L "$admin/rebase-merge" ] || exit 65
    for name in %s; do
        path="$admin/$name"
        [ ! -L "$path" ] || exit 65
        [ -e "$path" ] || continue
        [ -f "$path" ] || exit 65
        size=$(wc -c < "$path") && [ "$size" -le %d ] || exit 65
        printf '%%s\000%%d\000' "$name" "$size"
        head -c "$size" "$path" || exit 65
    done
)
""" % (shlex.join(_CONTROL_FILES), _CONTROL_LIMIT)


def _batch_script(commands: Sequence[Sequence[str]], token: str) -> str:
    """Build a fixed POSIX program with only quoted Git argv and a private delimiter."""
    options = shlex.join((*_READ_OPTIONS, "-c", "core.hooksPath=/dev/null"))
    pieces = [_FILTER_GUARD, f'set -- "$@" {options}']
    for args in commands:
        check_urls(git_argv(args))
        if tuple(args) == MARKERS:
            pieces.append('admin=$(git "$@" rev-parse --git-dir) && {')
            for kind, names in (("f", _FILE_MARKERS), ("d", _DIR_MARKERS)):
                for name in names:
                    pieces.append(f'if [ -{kind} "$admin/{name}" ]; then echo {name}; fi')
            pieces.append("}")
        elif tuple(args) == OPERATION_INFO:
            pieces.append(_READ_CONTROLS)
        else:
            pieces.append('git "$@" ' + shlex.join(args))
        pieces.append(f"""rc=$?
printf '\\000{token}:%d\\000' "$rc"
printf '\\000{token}\\000' >&2""")
    return "\n".join(pieces)


def _unpack_reads(
    result: CompletedRemoteCommand, token: bytes, count: int,
) -> list[CompletedRemoteCommand]:
    # Git paths, messages and blobs can contain arbitrary delimiters. Use
    # a per-request nonce, check the exact number of frames and fail closed.
    frames = re.split(b"\0" + token + b":([0-9]{1,3})\0", result.stdout)
    errors = result.stderr.split(b"\0" + token + b"\0")
    if len(frames) != 2 * count + 1 or frames[-1] or len(errors) != count + 1:
        raise RemoteTransportError("Incomplete SSH batch response. Refresh the repository.")
    return [
        CompletedRemoteCommand(frames[2 * i], errors[i], int(frames[2 * i + 1]))
        for i in range(count)
    ]


class SshTransport(CommandTransport):
    """One SSH destination, optionally multiplexed over a private POSIX socket."""

    _ssh = True

    def __init__(
        self, target: SshTarget, path: str | None = None, *, control_master: bool = _POSIX,
    ) -> None:
        super().__init__(path)
        target.validate()
        self._target = target
        self._control_master = _POSIX and control_master
        self._directory: tempfile.TemporaryDirectory | None = None

    @property
    def target(self) -> SshTarget:
        # A multiplexed socket is bound to the identity that opened it.
        return self._target

    def _socket_path(self) -> str | None:
        # OpenSSH can ignore a missing -i file and silently try other identities.
        if (key := self.target.identity_path) is not None:
            try:
                exists = key.is_file()
            except OSError:
                exists = False
            if not exists:
                raise AuthError("SSH private key not found. Check the selected file.")
        if self._control_master and self._directory is None:
            try:
                # Short, private (0700) and free of OpenSSH's %-expansion tokens.
                self._directory = tempfile.TemporaryDirectory(prefix="git-py-", dir="/tmp")
            except OSError:
                raise RemoteTransportError("Cannot create the SSH socket directory.") from None
        return f"{self._directory.name}/s" if self._directory else None

    def _argv(self, git_args: Sequence[str], timeout: float) -> list[str]:
        return self.target.argv(
            git_args, self.path, connect_timeout=min(10, math.ceil(timeout)),
            control_path=self._socket_path(),
        )

    def _network_argv(self, args: list[str], seconds: float) -> list[str]:
        prefix = ssh_prefix(
            self.target, connect_timeout=min(10, math.ceil(seconds)),
            control_path=self._socket_path(),
        )
        # Set the policy at the far end even when sshd accepts no environment.
        # Neither credentials nor repository arguments become shell source.
        env = GIT_ENV | _NETWORK_ENV
        script = _ENTER_REPO + 'unset GIT_PROXY_COMMAND\nexec git "$@"'
        return [*prefix, shlex.join([
            "env", *(f"{k}={v}" for k, v in env.items()),
            "sh", "-c", script, "git-py", ssh_directory(self.path) or ".", *args,
        ])]

    def _script(
        self, script: str, seconds: float, *, parts: Sequence[str] = (),
        data: bytes | None = None,
    ) -> CompletedRemoteCommand:
        directory = ssh_directory(self.path) if self.path is not None else "."
        if not directory or "\0" in directory:
            raise RemoteTransportError("A non-empty repository path is required.")
        check_urls([directory])
        prefix = ssh_prefix(
            self.target, connect_timeout=min(10, math.ceil(seconds)),
            control_path=self._socket_path(),
        )
        env = GIT_ENV | _READ_ENV
        command = shlex.join([
            "env", *(f"{k}={v}" for k, v in env.items()),
            "sh", "-c", _ENTER_REPO + script, "git-py", directory, *parts,
        ])
        return self._execute([*prefix, command], seconds, data)

    def _read_many(
        self, commands: Sequence[Sequence[str]], seconds: float, data: bytes | None,
    ) -> list[CompletedRemoteCommand]:
        token = "gp" + secrets.token_hex(16)
        result = self._script(_batch_script(commands, token), seconds, data=data)
        if result.returncode == 124:
            raise RemoteTransportError("Cannot safely disable external Git filters.")
        result.raise_for_status()
        return _unpack_reads(result, token.encode(), len(commands))

    def read_worktree_snapshot(
        self, path: str, *, timeout: float | None = None,
    ) -> WorktreeFile | None:
        check_file_path(path)
        if not self.path:
            raise RemoteTransportError("No working tree is open.")
        result = self._script(_READ_FILE, self._timeout(timeout), parts=path.split("/"))
        if result.returncode == 64:
            return None
        if result.returncode == 65:
            raise RemoteTransportError("Expected a regular file without symbolic links.")
        result.raise_for_status()
        mode, sep, data = result.stdout.partition(b"\n")
        if not sep or not re.fullmatch(rb"[0-7]{1,3}", mode):
            raise RemoteTransportError("Cannot determine ordinary file permissions.")
        return WorktreeFile(data, int(mode, 8))

    def replace_worktree_file(
        self, path: str, expected: WorktreeFile | None, desired: WorktreeFile | None, *,
        timeout: float | None = None,
    ) -> None:
        check_file_path(path)
        if not self.path:
            raise RemoteTransportError("No working tree is open.")
        before = expected.data if expected else b""
        after = desired.data if desired else b""
        parts = [
            f"{expected.mode:o}" if expected else "missing",
            f"{desired.mode:o}" if desired else "missing",
            str(len(before)), str(len(after)), *path.split("/"),
        ]
        result = self._script(_WRITE_FILE, self._timeout(timeout), parts=parts, data=before + after)
        if result.returncode == 65:
            raise RemoteTransportError("Unsafe path or nested Git repository.")
        if result.returncode == 66:
            raise RemoteTransportError("The file changed on disk. Refresh and retry.")
        if result.returncode == 67:
            raise RemoteTransportError("Cannot publish the complete file. Check permissions.")
        result.raise_for_status()

    def close(self) -> None:
        super().close()
        directory, self._directory = self._directory, None
        if directory is None:
            return
        # A failed cleanup must never turn a completed mutation into a retry.
        # ControlPersist also bounds the master's lifetime after an abnormal exit.
        try:
            socket = Path(directory.name) / "s"
            if socket.is_socket():
                subprocess.run(
                    ["ssh", "-F", "none", "-S", str(socket), "-O", "exit", "--", self.target.host],
                    env=_environment(), shell=False, stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3, check=False,
                )
        except (OSError, subprocess.TimeoutExpired):
            pass
        try:
            directory.cleanup()
        except OSError:
            pass


Transport = CommandTransport

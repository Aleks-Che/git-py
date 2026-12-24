"""Blocking Git transports. Call them on the session's worker, never the UI thread."""
from __future__ import annotations

import math
import os
import re
import subprocess
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from src.core.exceptions import (
    AuthError,
    GitNotInstalledError,
    MergeConflictError,
    NetworkError,
    RebaseConflictError,
    RemoteTransportError,
    RepositoryNotFoundError,
)
from src.core.remote.target import GIT_ENV, SshTarget, git_argv

_POSIX = os.name == "posix"
_CREATE_FLAGS = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
_CONFLICT = re.compile(rb"^(?:(?:fatal|error): )?conflict\b", re.MULTILINE | re.IGNORECASE)
_ENV_KEYS = {
    "PATH", "HOME", "USER", "LOGNAME", "USERPROFILE", "SYSTEMROOT", "COMSPEC",
    "WINDIR", "HOMEDRIVE", "HOMEPATH", "TEMP", "TMP", "TMPDIR", "LOCALAPPDATA",
    "APPDATA", "PROGRAMDATA", "SSH_AUTH_SOCK", "XDG_CONFIG_HOME",
}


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
    if b"timed out" in error or b"connection timeout" in error:
        raise NetworkError("Connection timed out. Check the host, port and network.")
    if (code == 255 and ssh) or any(part in error for part in (
        b"could not resolve", b"connection refused", b"connection reset",
        b"connection closed", b"no route to host", b"network is unreachable",
        b"failed to connect", b"connection aborted", b"ssl certificate problem",
    )):
        raise NetworkError("Connection failed. Check the host, port, SSH settings and network.")
    # A missing repository can itself be named "conflict". Match the diagnostic
    # prefix so clone failures never route the user to the merge resolver.
    if code in (1, 128) and (_CONFLICT.search(error) or _CONFLICT.search(result.stdout[-16384:])):
        if "rebase" in git_args or b"rebase" in error:
            raise RebaseConflictError("Rebase stopped due to conflicts.")
        raise MergeConflictError("Merge stopped due to conflicts.")
    if (b"not a git repository" in error or b"repository not found" in error
            or b"cannot change to" in error):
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
        if self._closed:
            raise RemoteTransportError("This Git session has closed.")
        seconds = 30 if timeout is None else timeout
        if type(seconds) not in (int, float) or not 0 < seconds <= 2_147_483:
            raise RemoteTransportError("Invalid Git command timeout.")
        if stdin_bytes is not None and not isinstance(stdin_bytes, bytes):
            raise RemoteTransportError("Git input must be bytes.")
        argv = self._argv(git_args, seconds)
        try:
            result = subprocess.run(
                argv, shell=False, env=_environment(), timeout=seconds,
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
        completed = CompletedRemoteCommand(result.stdout, result.stderr, result.returncode)
        if check:
            completed.raise_for_status(git_args, ssh=self._ssh)
        return completed


class LocalTransport(CommandTransport):
    def _argv(self, git_args: Sequence[str], timeout: float) -> list[str]:
        return git_argv(git_args, self.path)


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

    def _argv(self, git_args: Sequence[str], timeout: float) -> list[str]:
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
        return self.target.argv(
            git_args, self.path, connect_timeout=min(10, math.ceil(timeout)),
            control_path=f"{self._directory.name}/s" if self._directory else None,
        )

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

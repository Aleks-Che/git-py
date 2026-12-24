"""Validated SSH destinations and literal Git arguments for a POSIX server."""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Sequence
from dataclasses import dataclass, field
from ipaddress import IPv6Address
from pathlib import Path
from urllib.parse import urlsplit

from src.core.exceptions import AuthError, RemoteTransportError

_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_NESTED_SSH = (
    "ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o ForwardAgent=no "
    "-o ClearAllForwardings=yes -o ConnectTimeout=10"
)
# sshd need not accept *any* environment from the client. The command itself
# supplies a fixed locale and noninteractive policy on the server.
GIT_ENV = {
    "LC_ALL": "C", "LANG": "C", "LANGUAGE": "C", "GIT_TERMINAL_PROMPT": "0",
    "GIT_ASKPASS": "false", "SSH_ASKPASS_REQUIRE": "never", "GCM_INTERACTIVE": "Never",
    "GIT_SSH_COMMAND": _NESTED_SSH, "GIT_SSH_VARIANT": "ssh", "GIT_PAGER": "cat",
}


@dataclass(frozen=True)
class SshTarget:
    """A config alias is passed to OpenSSH unchanged, preserving its effective settings."""

    host: str
    user: str = ""
    port: int = 22
    identity_file: str = field(default="", repr=False)
    from_config: bool = field(default=False, kw_only=True)

    def __post_init__(self) -> None:
        if (isinstance(self.host, str) and self.host.startswith("[")
                and self.host.endswith("]") and ":" in self.host):
            object.__setattr__(self, "host", self.host[1:-1])
        self.validate()

    def validate(self) -> None:
        if not isinstance(self.host, str) or not self.host or len(self.host) > 255:
            raise RemoteTransportError("Enter an SSH host or config alias.")
        if ":" in self.host and "%" not in self.host:
            try:
                IPv6Address(self.host)
            except ValueError:
                raise RemoteTransportError("Invalid SSH host. Enter the port separately.") from None
        elif not _NAME.fullmatch(self.host):
            raise RemoteTransportError("Invalid SSH host. Enter the user and port separately.")
        if not isinstance(self.user, str) or (self.user and not _NAME.fullmatch(self.user)):
            raise RemoteTransportError("Enter a valid SSH user name.")
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise RemoteTransportError("The SSH port must be between 1 and 65535.")
        if type(self.from_config) is not bool:
            raise RemoteTransportError("Invalid SSH configuration mode.")
        if not isinstance(self.identity_file, str) or _CONTROL.search(self.identity_file):
            raise RemoteTransportError("Invalid SSH identity file path.")

    @property
    def destination(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{self.user}@{host}" if self.user else host

    @property
    def label(self) -> str:
        return self.destination if self.port == 22 else f"{self.destination}:{self.port}"

    @property
    def identity_path(self) -> Path | None:
        if self.from_config or not self.identity_file:
            return None
        try:
            return Path(self.identity_file).expanduser().absolute()
        except (ValueError, RuntimeError, OSError):
            raise AuthError("Check the SSH private key path.") from None

    def argv(
        self, git_args: Sequence[str], path: str | None = None, *,
        connect_timeout: int = 10, control_path: str | None = None,
    ) -> list[str]:
        return ssh_argv(
            self, git_args, path=path, connect_timeout=connect_timeout, control_path=control_path,
        )


def git_argv(git_args: Sequence[str], path: str | None = None) -> list[str]:
    """Build the same Git argv for local execution and the remote login shell."""
    if isinstance(git_args, str | bytes) or not isinstance(git_args, Sequence):
        raise RemoteTransportError("Git arguments must be a list of strings.")
    if path is not None and (not isinstance(path, str) or not path or "\0" in path):
        raise RemoteTransportError("A non-empty repository path is required.")
    args = list(git_args)
    if not args or any(not isinstance(arg, str) or "\0" in arg for arg in args):
        raise RemoteTransportError("Invalid Git arguments.")
    return ["git", *(["-C", path] if path is not None else []), *args]


def check_urls(args: Sequence[str]) -> None:
    for arg in args:
        if not arg.lower().startswith(("http://", "https://", "ssh://", "git+ssh://")):
            continue
        try:
            url = urlsplit(arg)
            if (url.password is not None or url.query or url.fragment
                    or (url.scheme in ("https", "http") and url.username is not None)):
                raise RemoteTransportError("Do not send credentials or tokens in a Git URL.")
        except ValueError:
            raise RemoteTransportError("Invalid Git URL.") from None


def ssh_directory(path: str | None) -> str | None:
    if isinstance(path, str) and path.startswith("~/"):
        # A quoted tilde wouldn't expand. SSH starts in the login directory.
        if path.startswith("~//"):
            raise RemoteTransportError("Invalid server path. Use ~/ followed by a relative path.")
        return path[2:] or "."
    return path


def ssh_prefix(
    target: SshTarget, *, connect_timeout: int = 10, control_path: str | None = None,
) -> list[str]:
    """Share the exact same connection and quoting policy across all SSH reads."""
    target.validate()
    if type(connect_timeout) is not int or connect_timeout < 1:
        raise RemoteTransportError("Invalid SSH connection timeout.")
    options = [
        "ssh", "-T", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={connect_timeout}",
        "-o", "StrictHostKeyChecking=yes", "-o", "ForwardAgent=no", "-o", "ForwardX11=no",
        "-o", "ClearAllForwardings=yes", "-o", "PermitLocalCommand=no",
        "-o", "RemoteCommand=none",
    ]
    if not target.from_config:
        options.extend(("-F", "none", "-p", str(target.port)))
        if target.user:
            options.extend(("-l", target.user))
        if (key := target.identity_path) is not None:
            options.extend(("-i", str(key), "-o", "IdentitiesOnly=yes"))
    if os.name == "posix":
        if control_path:
            options.extend(("-o", "ControlMaster=auto", "-o", "ControlPersist=60",
                            "-S", control_path))
        else:
            options.extend(("-o", "ControlMaster=no", "-S", "none"))
    return [*options, "--", target.host]


def ssh_argv(
    target: SshTarget, git_args: Sequence[str], path: str | None = None, *,
    connect_timeout: int = 10, control_path: str | None = None,
) -> list[str]:
    """One SSH command string, quoted once for the remote shell, never a local shell."""
    prefix = ssh_prefix(target, connect_timeout=connect_timeout, control_path=control_path)
    git = git_argv(git_args, ssh_directory(path))
    check_urls(git)
    command = shlex.join(["env", *(f"{k}={v}" for k, v in GIT_ENV.items()), *git])
    return [*prefix, command]

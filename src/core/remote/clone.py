"""Clone directly on the SSH server without opening a local working copy."""
from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit

from src.core.exceptions import GitError, GitNotInstalledError
from src.core.remote.transport import CommandTransport, raise_for_status

# The remote session's status format is porcelain v2.
_MIN_GIT = (2, 11)
_HOST = r"(?:[a-zA-Z0-9_][a-zA-Z0-9._-]*|\[[a-fA-F0-9:.]+\])"
_USER = r"[a-zA-Z0-9_][a-zA-Z0-9._-]*"
_SCP = re.compile(rf"(?:{_USER}@)?{_HOST}:([^:].*)")
_URL_ERROR = (
    "Use an HTTPS or SSH repository URL without embedded credentials or query parameters."
)


def _valid_source(url: str) -> bool:
    if (not url or any(c in '\\?#' or c.isspace() or not c.isprintable() for c in url)
            or re.match(r"^[A-Za-z]:", url)):
        return False
    if "://" not in url:
        match = _SCP.fullmatch(url)
        if not match or "@" in match[1].split("/")[0]:
            return False
        path = match[1]
    else:
        try:
            parts = urlsplit(url)
            if parts.scheme not in ("https", "ssh") or not parts.hostname or parts.port == 0:
                return False
        except ValueError:
            return False
        login = rf"(?:{_USER}@)?" if parts.scheme == "ssh" else ""
        if not re.fullmatch(rf"{login}{_HOST}(?::[0-9]+)?", parts.netloc):
            return False
        path = unquote(parts.path)
    path = path.lstrip("/")
    return bool(path and path.isprintable() and not path.startswith("-"))


def looks_like_remote_url(text: str) -> bool:
    """Recognize URLs and scp-style destinations pasted into a server field."""
    first = text.partition("/")[0]
    return bool(re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", text) or "@" in first and ":" in first)


def validate_remote_path(remote_path: str) -> None:
    """Validate a POSIX directory on the selected server, never a repository URL."""
    if (not isinstance(remote_path, str) or not remote_path.strip() or not remote_path.isprintable()
            or remote_path.startswith("~") and not remote_path.startswith("~/")
            or remote_path.startswith("~//") or looks_like_remote_url(remote_path)
            or re.match(r"^[A-Za-z]:", remote_path) or "\\" in remote_path):
        raise GitError("Enter a server directory, for example /srv/repos/project or ~/project.")


def validate_remote_clone(remote_path: str, url: str) -> None:
    """Check user input before either SSH call. Never echo a rejected URL."""
    if not _valid_source(url):
        raise GitError(_URL_ERROR)
    validate_remote_path(remote_path)
    if remote_path in ("~/", "/"):
        raise GitError("Enter a destination directory like /srv/repos/project or ~/project.")


def clone_on_server(
    transport: CommandTransport, remote_path: str, url: str, *, call_timeout: int, op_timeout: int,
) -> None:
    """Use the same SSH target for a short preflight and the long clone."""
    validate_remote_clone(remote_path, url)
    probe = transport.run(["--version"], timeout=call_timeout)
    raise_for_status(probe, ["--version"])
    version = re.search(rb"(?m)^git version (\d{1,4})\.(\d{1,4})\b", probe.stdout)
    if not version or (int(version[1]), int(version[2])) < _MIN_GIT:
        raise GitNotInstalledError("Git 2.11 or later is required on the SSH server.")

    # ssh starts in the login directory. Quoted '~' would create a literal '~'.
    destination = remote_path.removeprefix("~/")
    args = ["clone", "--", url, destination]
    result = transport.run(args, timeout=op_timeout)
    raise_for_status(result, args)

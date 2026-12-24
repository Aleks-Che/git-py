"""Discover SSH aliases for the server picker without running SSH or reading Include files.

OpenSSH still resolves the selected alias when connecting. These values describe
the first matching options in this file, not the complete effective configuration.
"""
from __future__ import annotations

import re
import shlex
import stat
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path

from src.core.exceptions import GitError


@dataclass(frozen=True)
class SshHostInfo:
    name: str
    host_name: str
    user: str = ""
    port: int = 22
    identity_file: str = field(default="", repr=False)


@dataclass(frozen=True)
class SshConfig:
    hosts: tuple[SshHostInfo, ...] = ()
    has_include: bool = False
    found: bool = True
    incomplete: bool = False


_OPTION = re.compile(r"^\s*([a-zA-Z]+)(?:\s*=\s*|\s+|$)(.*)$")
_FIELDS = {"hostname", "user", "port", "identityfile"}


def _words(value: str) -> list[str]:
    # Keep Windows separators in quoted IdentityFile paths. No interpolation
    # of environment variables, SSH tokens, commands or local key contents.
    lexer = shlex.shlex(value, posix=True)
    lexer.whitespace_split = True
    lexer.escape = ""
    return list(lexer)


def _glob(pattern: str) -> bool:
    return "*" in pattern or "?" in pattern


def _aliases(lines: list[str]) -> SshConfig:
    blocks: list[tuple[list[str], dict[str, str]]] = []
    options: dict[str, str] | None = {}
    blocks.append((["*"], options))
    aliases: dict[str, str] = {}
    has_include = incomplete = False
    for line in lines:
        match = _OPTION.match(line)
        if not match:
            continue
        key, value = match.groups()
        key = key.lower()
        if key == "include":
            has_include = True
        elif key == "match":
            # Match can contain exec. Do not evaluate it or leak conditional
            # defaults into the preceding or following Host section.
            options = None
        elif key == "host":
            try:
                patterns = _words(value)
            except ValueError:
                patterns = []
            if not patterns:
                incomplete = True
                options = None
                continue
            options = {}
            blocks.append(([p.lower() for p in patterns], options))
            excluded = [p[1:].lower() for p in patterns if p.startswith("!")]
            for name in patterns:
                if (name and not name.startswith("!") and not _glob(name)
                        and not any(fnmatchcase(name.lower(), p) for p in excluded)):
                    aliases.setdefault(name.lower(), name)
        elif options is not None and key in _FIELDS and key not in options:
            try:
                argument, = _words(value)
            except ValueError:
                argument = ""
            options[key] = argument

    # Only explicit names become choices. Wildcard sections can provide
    # defaults for them. Process in file order: the first value wins.
    values: dict[str, dict[str, str]] = {}
    for patterns, options in blocks:
        excluded = [p[1:] for p in patterns if p.startswith("!")]
        for pattern in patterns:
            if pattern.startswith("!") or not pattern:
                continue
            names = (
                (n for n in aliases if fnmatchcase(n, pattern)) if _glob(pattern) else (pattern,)
            )
            for name in names:
                if any(fnmatchcase(name, p) for p in excluded):
                    continue
                target = values.setdefault(name, {})
                for key, value in options.items():
                    target.setdefault(key, value)

    hosts = []
    for key, name in aliases.items():
        settings = values.get(key, {})
        port = settings.get("port", "22")
        if (not all(settings.values()) or len(port) > 5 or not port.isascii()
                or not port.isdecimal() or not 1 <= int(port) <= 65535):
            incomplete = True
            continue
        hosts.append(SshHostInfo(
            name, settings.get("hostname", name), settings.get("user", ""), int(port),
            settings.get("identityfile", ""),
        ))
    return SshConfig(tuple(hosts), has_include, incomplete=incomplete)


def read_ssh_config(path: str | Path | None = None) -> SshConfig:
    """Read one user config for a dialog, distinguishing absent and unreadable files."""
    try:
        source = Path(path).expanduser() if path is not None else Path.home() / ".ssh" / "config"
        if not stat.S_ISREG(source.stat().st_mode):
            raise GitError("Cannot read ~/.ssh/config. Expected a regular file.")
        text = source.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return SshConfig(found=False)
    except (OSError, RuntimeError, ValueError) as exc:
        raise GitError("Cannot read ~/.ssh/config. Check permissions and UTF-8 encoding.") from exc
    return _aliases(text.splitlines())


def parse_ssh_config(path: str | Path) -> list[SshHostInfo]:
    """Return explicit Host names in declaration order, or an empty list if absent."""
    return list(read_ssh_config(path).hosts)

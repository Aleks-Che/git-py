"""Pure decoders for the NUL-delimited records emitted by remote Git."""
from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator
from dataclasses import dataclass

import pygit2

from src.core.exceptions import GitError
from src.core.models import BranchInfo, CommitInfo, RemoteInfo, StashInfo, TagInfo
from src.core.submodules import display_url

LOG_FORMAT = "%H%x00%h%x00%B%x00%an%x00%ae%x00%at%x00%cn%x00%ce%x00%ct%x00%P"
STASH_FORMAT = LOG_FORMAT + "%x00%gs"
BRANCH_FORMAT = "%(refname)%00%(objectname)%00%(HEAD)%00%(upstream)%00%(upstream:track)%00"
TAG_FORMAT = (
    "%(refname)%00%(objectname)%00%(*objectname)%00%(objecttype)%00%(*objecttype)%00"
    "%(if)%(*objecttype)%(then)%(contents)%(end)%00%(taggername)%00%(taggeremail)%00"
)
_OID = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
_INVALID = "Incomplete or unexpected Git output from the server."


def _oid(value: str) -> str:
    if not _OID.fullmatch(value):
        raise GitError(_INVALID)
    return value


def _number(value: str) -> int:
    if not re.fullmatch(r"[0-9]{1,20}", value):
        raise GitError(_INVALID)
    return int(value)


def _records(data: bytes, columns: int, *, refs: bool = False) -> Iterator[list[str]]:
    if not data:
        return
    # for-each-ref adds LF after each record. Split using a fixed field count
    # because a tag message may itself start with LF after the preceding NUL.
    if refs:
        if not data.endswith(b"\n"):
            raise GitError(_INVALID)
        data = data[:-1]
    if not data.endswith(b"\0"):
        raise GitError(_INVALID)
    fields = data[:-1].decode("utf-8", "replace").split("\0")
    if len(fields) % columns:
        raise GitError(_INVALID)
    for i in range(0, len(fields), columns):
        if refs and i:
            if not fields[i].startswith("\n"):
                raise GitError(_INVALID)
            fields[i] = fields[i][1:]
        yield fields[i:i + columns]


def _commit(row: list[str]) -> CommitInfo:
    sha, short, message, author, email, at, committer, ce, ct, parents = row
    if not short or not sha.startswith(short):
        raise GitError(_INVALID)
    return CommitInfo(
        _oid(sha), short, message, author, email, _number(at), committer, ce, _number(ct),
        [_oid(parent) for parent in parents.split()],
    )


def parse_log(data: bytes) -> list[CommitInfo]:
    return [_commit(row) for row in _records(data, 10)]


def parse_stashes(data: bytes) -> tuple[list[StashInfo], list[CommitInfo]]:
    stashes, commits = [], []
    for index, row in enumerate(_records(data, 11)):
        commit = _commit(row[:-1])
        commits.append(commit)
        stashes.append(StashInfo(
            index, row[-1].strip(), commit.sha,
            commit.parents[0] if commit.parents else None, commit.author_time,
        ))
    return stashes, commits


def _branch_name(ref: str) -> str:
    if not ref.startswith(("refs/heads/", "refs/remotes/")) or ref.endswith("/"):
        raise GitError(_INVALID)
    return ref.split("/", 2)[2]


def parse_branches(data: bytes) -> list[BranchInfo]:
    rows = list(_records(data, 5, refs=True))
    targets = {ref: _oid(sha) for ref, sha, *_ in rows}
    branches = []
    for ref, sha, head, upstream, track in rows:
        name = _branch_name(ref)
        if head not in (" ", "*"):
            raise GitError(_INVALID)
        if ref.startswith("refs/remotes/"):
            branches.append(BranchInfo(name, is_remote=True, upstream=name, target_sha=sha))
            continue
        ahead = behind = None
        tip = targets.get(upstream)
        if upstream and track != "[gone]":
            counts = dict(re.findall(r"(ahead|behind) ([0-9]+)", track))
            ahead, behind = (_number(counts.get(k, "0")) for k in ("ahead", "behind"))
        # A custom fetch refspec may map an upstream to refs/mirrors/... .
        # Keep that full name even though we didn't enumerate those refs.
        upstream_ref = upstream or None
        if upstream.startswith(("refs/heads/", "refs/remotes/")):
            upstream = _branch_name(upstream)
        branches.append(BranchInfo(
            name, head == "*", False, upstream or None, sha, tip, ahead, behind,
            upstream_ref=upstream_ref,
        ))
    return branches


def parse_tags(data: bytes) -> list[TagInfo]:
    tags = []
    for ref, sha, peeled, kind, target, message, name, email in _records(data, 8, refs=True):
        if not ref.startswith("refs/tags/") or ref.endswith("/"):
            raise GitError(_INVALID)
        annotated = kind == "tag"
        # Only commit targets belong in graph navigation. A tag can legally
        # point at a tree, blob or another tag rather than directly at a commit.
        if (target if annotated else kind) != "commit":
            continue
        tags.append(TagInfo(
            ref.removeprefix("refs/tags/"), _oid(peeled if annotated else sha), annotated,
            message if annotated else None, name or None, email.strip("<>") or None,
        ))
    return tags


def _public_url(value: str) -> str:
    # Keep ordinary SSH logins useful for identifying hosts. Never hand a
    # credential-bearing URL from the server's config to a widget or log.
    if re.fullmatch(r"(?:ssh://)?[\w.-]+@[^@?#\s]+", value):
        return value
    return display_url(value)


def parse_remotes(data: bytes) -> list[RemoteInfo]:
    """Parse config --null --get-regexp with key LF value NUL records."""
    settings: dict[str, dict[str, list[str]]] = {}
    for (record,) in _records(data, 1):
        key, _, value = record.partition("\n")
        name, _, field = key.removeprefix("remote.").rpartition(".")
        if not key.startswith("remote.") or not name or field not in ("url", "fetch", "push"):
            raise GitError(_INVALID)
        if field != "url" and "://" in value:
            value = "[invalid refspec]"
        settings.setdefault(name, {}).setdefault(field, []).append(value)
    return [
        RemoteInfo(name, _public_url(values.get("url", [""])[0]),
                   "\n".join(values.get("fetch", ())), "\n".join(values.get("push", ())))
        for name, values in sorted(settings.items())
    ]


@dataclass(frozen=True)
class RemoteConfig:
    """Public settings plus opaque identities for detecting a changed endpoint."""

    remotes: list[RemoteInfo]
    values: dict[str, list[str]]
    signatures: dict[str, bytes]
    credentials: frozenset[str]
    rewrites: bytes


def parse_remote_config(data: bytes, verbose: bytes) -> RemoteConfig:
    """Combine the effective fetch URLs from remote -v with exact config refspecs."""
    if data and not data.endswith(b"\0"):
        raise GitError(_INVALID)
    values: dict[str, list[str]] = {}
    records: dict[str, list[bytes]] = {}
    credentials = set()
    rewrites = hashlib.sha256()
    visible = bytearray()
    for item in data.split(b"\0"):
        if not item:
            continue
        key, sep, raw = item.partition(b"\n")
        option = key.decode("utf-8", "replace")
        if option.startswith("url."):
            # The key itself may contain credentials. Never keep it in a snapshot.
            rewrites.update(item + b"\0")
            continue
        value = raw.decode("utf-8", "replace") if sep else "true"
        if option.startswith("remote.") and option != "remote.pushdefault":
            name, _, field = option[len("remote."):].rpartition(".")
            if not name or not name.isprintable():
                raise GitError(_INVALID)
            records.setdefault(name, []).append(item)
            if field in ("url", "fetch", "push"):
                visible.extend(item + b"\0")
            if field in ("url", "pushurl"):
                redacted = _public_url(value)
                if redacted != value:
                    credentials.add(name)
                value = redacted
            elif field not in ("fetch", "push", "mirror"):
                continue
        if "://" in value and not option.endswith((".url", ".pushurl")):
            value = "[invalid setting]"
        values.setdefault(option, []).append(value)
    remotes = {r.name: r for r in parse_remotes(bytes(visible))}
    for line in verbose.decode("utf-8", "replace").splitlines():
        name, sep, location = line.partition("\t")
        if not sep or name not in records:
            continue
        url, kind, _ = location.rpartition(" (fetch)")
        if not kind:
            url, _, _ = location.rpartition(" (push)")
        redacted = _public_url(url)
        if redacted != url:
            credentials.add(name)
        if kind:
            remotes.setdefault(name, RemoteInfo(name, "")).url = redacted
    # Removing a remote also removes the associated branch and push defaults.
    # A user changing those during confirmation must invalidate that request.
    for key, names in values.items():
        section, _, option = key.rpartition(".")
        if key == "remote.pushdefault" or (
            section.startswith("branch.") and option in ("remote", "pushremote")
        ):
            for name in names:
                if name in records:
                    records[name].append(f"{key}\n{name}".encode())
                    if option == "remote":
                        for ref in values.get(section + ".merge", ()):
                            records[name].append(f"{section}.merge\n{ref}".encode())
    signatures = {}
    for name, items in records.items():
        ordered = sorted(items, key=lambda x: x.partition(b"\n")[0])
        signatures[name] = hashlib.sha256(rewrites.digest() + b"\0".join(ordered)).digest()
    return RemoteConfig(
        [remotes[name] for name in sorted(remotes)], values, signatures,
        frozenset(credentials), rewrites.digest(),
    )


_INDEX = {
    ".": 0, "A": pygit2.GIT_STATUS_INDEX_NEW, "M": pygit2.GIT_STATUS_INDEX_MODIFIED,
    "D": pygit2.GIT_STATUS_INDEX_DELETED, "T": pygit2.GIT_STATUS_INDEX_TYPECHANGE,
    "R": pygit2.GIT_STATUS_INDEX_RENAMED, "C": pygit2.GIT_STATUS_INDEX_NEW,
}
_WORKTREE = {
    ".": 0, "A": pygit2.GIT_STATUS_WT_NEW, "M": pygit2.GIT_STATUS_WT_MODIFIED,
    "D": pygit2.GIT_STATUS_WT_DELETED, "T": pygit2.GIT_STATUS_WT_TYPECHANGE,
    "R": pygit2.GIT_STATUS_WT_RENAMED, "C": pygit2.GIT_STATUS_WT_NEW,
}


@dataclass(frozen=True)
class Status:
    raw: dict[str, int]
    head: str | None
    branch: str | None
    upstream: str | None
    ahead: int | None
    behind: int | None
    index_signature: tuple[bytes, ...] = ()


def _change(record: bytes, entries: Iterator[bytes]) -> tuple[bytes, int]:
    if record.startswith(b"? "):
        return record[2:], pygit2.GIT_STATUS_WT_NEW
    if record.startswith(b"! "):
        return record[2:], pygit2.GIT_STATUS_IGNORED
    kind = record[:1]
    columns = {b"1": 8, b"2": 9, b"u": 10}.get(kind)
    if not columns:
        raise GitError(_INVALID)
    parts = record.split(b" ", columns)
    if len(parts) != columns + 1 or parts[0] != kind or len(parts[1]) != 2:
        raise GitError(_INVALID)
    if kind == b"u":
        return parts[-1], pygit2.GIT_STATUS_CONFLICTED
    if kind == b"2" and not next(entries, None):  # consume original path (rename/copy)
        raise GitError(_INVALID)
    x, y = parts[1].decode("ascii", "replace")
    if x not in _INDEX or y not in _WORKTREE:
        raise GitError(_INVALID)
    return parts[-1], _INDEX[x] | _WORKTREE[y]


def parse_status(data: bytes) -> Status:
    """Decode status --porcelain=v2 --branch -z. Preserve both index and WIP bits."""
    if not data.endswith(b"\0"):
        raise GitError(_INVALID)
    entries = iter(data[:-1].split(b"\0"))
    headers: dict[bytes, str] = {}
    raw: dict[str, int] = {}
    staged = []
    for record in entries:
        if record.startswith(b"# "):
            key, _, value = record[2:].partition(b" ")
            headers[key] = value.decode("utf-8", "replace")
            continue
        filename, flags = _change(record, entries)
        if record[:1] in (b"1", b"2") and record[2:3] != b".":
            # porcelain v2 supplies exact index mode and blob. Do not include
            # working tree flags so editing an unstaged line is unrelated.
            parts = record.split(b" ", 8)
            staged.append(b" ".join((parts[4], parts[7], filename)))
        if not filename:
            raise GitError(_INVALID)
        path = filename.decode("utf-8", "surrogateescape")
        # A staged deletion followed by a new file gives two records.
        raw[path] = raw.get(path, 0) | int(flags)
    head = headers.get(b"branch.oid", "")
    branch = headers.get(b"branch.head")
    if not branch:
        raise GitError(_INVALID)
    ahead = behind = None
    counts = re.fullmatch(r"\+([0-9]+) -([0-9]+)", headers.get(b"branch.ab", ""))
    if counts:
        ahead, behind = map(_number, counts.groups())
    return Status(
        raw, None if head == "(initial)" else _oid(head),
        "HEAD" if branch == "(detached)" else branch,
        headers.get(b"branch.upstream"), ahead, behind, tuple(sorted(staged)),
    )

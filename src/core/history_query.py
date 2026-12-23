"""Bounded, read-only commit searches with stable pagination across ref moves."""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date
from pathlib import PureWindowsPath

import pygit2

from src.core.exceptions import GitError
from src.core.sha256_repository import _git, _records

DEFAULT_SEARCH_LIMIT = 10_000
MAX_SEARCH_LIMIT = 100_000
_ENV = {
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_TERMINAL_PROMPT": "0",
}


@dataclass(frozen=True)
class HistoryQuery:
    """Fields combine with AND. Dates include both local calendar days."""

    text: str = ""
    author: str = ""
    since: date | None = None
    until: date | None = None
    path: str = ""
    refs: tuple[str, ...] = ()
    limit: int = DEFAULT_SEARCH_LIMIT

    def __post_init__(self) -> None:
        if not isinstance(self.refs, tuple) or any(
            not isinstance(value, str) or "\0" in value
            for value in (self.text, self.author, self.path, *self.refs)
        ):
            raise GitError("Invalid history filter.")
        if any(day is not None and type(day) is not date for day in (self.since, self.until)):
            raise GitError("Choose valid calendar dates.")
        if self.since and self.until and self.since > self.until:
            raise GitError("From date must be on or before the To date.")
        if type(self.limit) is not int or not 1 <= self.limit <= MAX_SEARCH_LIMIT:
            raise GitError(f"Choose between 1 and {MAX_SEARCH_LIMIT:,} commits per page.")
        if self.path:
            path = PureWindowsPath(self.path)
            if path.anchor or ".." in path.parts or not path.parts:
                raise GitError("Use a repository-relative file or folder path.")
        for ref in self.refs:
            name = ref if ref.startswith("refs/") else f"refs/heads/{ref}"
            if ref.startswith("-") or not pygit2.reference_is_valid_name(name):
                raise GitError("Choose a branch or tag name, or HEAD.")

    @property
    def has_filters(self) -> bool:
        return bool(self.author or self.since or self.until or self.path or self.refs)

    def to_dict(self) -> dict:
        return {
            "text": self.text, "author": self.author, "path": self.path,
            "since": self.since.isoformat() if self.since else None,
            "until": self.until.isoformat() if self.until else None,
            "refs": list(self.refs), "limit": self.limit,
        }

    @classmethod
    def from_dict(cls, data: dict) -> HistoryQuery:
        if not isinstance(data, dict) or not isinstance(data.get("refs", []), list):
            raise GitError("Invalid history preset.")
        try:
            return cls(
                text=data.get("text", ""), author=data.get("author", ""),
                path=data.get("path", ""), refs=tuple(data.get("refs", [])),
                since=date.fromisoformat(data["since"]) if data.get("since") is not None else None,
                until=date.fromisoformat(data["until"]) if data.get("until") is not None else None,
                limit=data.get("limit", DEFAULT_SEARCH_LIMIT),
            )
        except (ValueError, TypeError) as exc:
            raise GitError("Invalid dates in history preset.") from exc


@dataclass(frozen=True)
class HistoryCursor:
    root: str
    query: HistoryQuery
    tips: tuple[str, ...]
    offset: int


@dataclass(frozen=True)
class HistoryPage:
    matches: tuple[str, ...]
    scanned: int
    next_cursor: HistoryCursor | None


def _tips(root: str, refs: tuple[str, ...]) -> tuple[str, ...]:
    """Pin commit IDs once. A fetch between pages cannot shift the next offset."""
    if refs:
        short_names: dict[str, list[str]] = {}
        if any(ref != "HEAD" and not ref.startswith("refs/") for ref in refs):
            names = _git(root, [
                "for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes", "refs/tags",
            ], env=_ENV)
            for name in names.decode("utf-8", "replace").splitlines():
                short_names.setdefault(name.split("/", 2)[2], []).append(name)
        revisions = []
        for ref in dict.fromkeys(refs):
            if ref != "HEAD" and not ref.startswith("refs/"):
                candidates = short_names.get(ref, [])
                if len(candidates) != 1:
                    raise GitError(f"Unknown or ambiguous name '{ref}'. Choose a full reference.")
                ref = candidates[0]
            revisions.append(f"{ref}^{{commit}}\n")
        data = _git(root, ["rev-list", "--no-walk=unsorted", "--stdin", "--"],
                    input_data="".join(revisions).encode("utf-8"), env=_ENV)
        return tuple(data.decode("ascii").splitlines())
    head = _git(root, ["rev-parse", "--verify", "-q", "HEAD^{commit}"],
                allowed=(0, 1), env=_ENV).strip()
    args = ["rev-list", "--no-walk=unsorted", "--branches", "--remotes", "--tags"]
    if head:
        args.append(head.decode("ascii"))
    return tuple(_git(root, [*args, "--"], env=_ENV).decode("ascii").splitlines())


def _matches(query: HistoryQuery, record: list[str]) -> bool:
    sha, timestamp, name, email, message = record
    if query.author and query.author.casefold() not in f"{name} <{email}>".casefold():
        return False
    if query.text and not any(
        query.text.casefold() in value.casefold() for value in (sha, name, email, message)
    ):
        return False
    if query.since or query.until:
        try:
            day = date.fromtimestamp(int(timestamp))
        except (ValueError, OSError, OverflowError) as exc:
            raise GitError(f"Cannot read author date for {sha}.") from exc
        if (query.since and day < query.since) or (query.until and day > query.until):
            return False
    return True


def search_history(
    root: str, query: HistoryQuery, cursor: HistoryCursor | None = None,
) -> HistoryPage:
    """Examine one page of the DAG, retaining its original parent relationships.

    Limit the input commits *before* applying filters, so an absent path
    cannot cause an unbounded walk. Only one extra record detects the end.
    """
    if cursor and (cursor.root != root or cursor.query != query):
        raise GitError("History changed. Start a new search.")
    tips = cursor.tips if cursor else _tips(root, query.refs)
    offset = cursor.offset if cursor else 0
    if not tips:
        return HistoryPage((), 0, None)
    data = _git(root, [
        "log", "--no-show-signature", "--no-notes", "--no-patch", "--date-order",
        "--encoding=UTF-8", "-z", "--format=%H%x00%at%x00%an%x00%ae%x00%B",
        f"--skip={offset}", f"--max-count={query.limit + 1}", "--stdin", "--",
    ], input_data=("\n".join(tips) + "\n").encode("ascii"), env=_ENV)
    rows = _records(data, 5)
    matches = tuple(row[0] for row in rows[:query.limit] if _matches(query, row))
    if query.path and matches:
        # Compare each candidate against its parents (including root and merges).
        # --literal-pathspecs is supplied by _git. Avoid argv limits on Windows.
        prefix = _git(root, ["rev-parse", "--show-prefix"], env=_ENV)
        worktree = os.path.abspath(os.path.join(root, *(".." for _ in range(prefix.count(b"/")))))
        changed = _git(worktree, [
            "diff-tree", "--stdin", "--root", "-r", "-m", "--no-renames",
            "--no-ext-diff", "--no-textconv", "--no-patch", "--format=%H",
            "--", PureWindowsPath(query.path).as_posix(),
        ], input_data=("\n".join(matches) + "\n").encode("ascii"), env=_ENV)
        changed_ids = set(changed.decode("ascii").splitlines())
        matches = tuple(sha for sha in matches if sha in changed_ids)
    scanned = offset + min(len(rows), query.limit)
    more = HistoryCursor(root, query, tips, scanned) if len(rows) > query.limit else None
    return HistoryPage(matches, scanned, more)

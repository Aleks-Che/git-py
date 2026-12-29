"""Three-way text comparison and immutable index snapshots; no UI dependencies."""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from tempfile import TemporaryDirectory

import pygit2

from src.core.exceptions import GitError
from src.core.file_deletion import pending_deletion, review_deletion
from src.core.file_edit import replace_text_file
from src.core.repository import RepositoryManager


def is_binary_blob(data: bytes) -> bool:
    return b"\0" in data[:8192]


def decode_text(data: bytes) -> tuple[str, str]:
    for encoding in ("utf-8", "cp1251"):
        try:
            return data.decode(encoding).replace("\r\n", "\n"), encoding
        except UnicodeDecodeError:
            pass
    raise GitError("The conflict contains text in an unsupported encoding.")


@dataclass(frozen=True)
class MergeRegion:
    ours: tuple[str, ...]
    theirs: tuple[str, ...]
    base: tuple[str, ...]
    automatic: tuple[str, ...] | None  # None means a choice is required.


@dataclass(frozen=True)
class ConflictSnapshot:
    path: str
    base: bytes
    ours: bytes
    theirs: bytes
    ours_label: str = "Target"
    theirs_label: str = "Incoming"
    identity: tuple[str, ...] = ()
    worktree: bytes | None = None
    ours_missing: bool = False
    theirs_missing: bool = False
    base_missing: bool = False

    @property
    def binary(self) -> bool:
        return any(is_binary_blob(data) for data in (self.base, self.ours, self.theirs))

    def text_regions(self) -> list[MergeRegion]:
        base, ours, theirs = (decode_text(data)[0] for data in (self.base, self.ours, self.theirs))
        if self.ours_missing or self.theirs_missing:
            # Deleting a path is a whole-file choice, even with an empty merge base.
            return [MergeRegion(
                tuple(ours.splitlines(keepends=True)), tuple(theirs.splitlines(keepends=True)),
                tuple(base.splitlines(keepends=True)), None,
            )]
        return compare_three_way(base, ours, theirs)

    def encode(self, text: str) -> bytes:
        original = self.ours or self.theirs or self.base
        _, encoding = decode_text(original)
        crlf = original.count(b"\r\n")
        if crlf > original.count(b"\n") - crlf:
            text = text.replace("\r\n", "\n").replace("\n", "\r\n")
        try:
            return text.encode(encoding)
        except UnicodeEncodeError as exc:
            raise GitError(f"The result cannot be saved using {encoding}.") from exc


def load_conflict(repo: RepositoryManager, path: str) -> ConflictSnapshot:
    """Read all stages afresh. Never silently replace missing blobs with empty text."""
    try:
        if repo.cli:
            return _load_cli_conflict(repo, path)
        r = repo.repo
        r.index.read(force=True)
        entries = next((entries for entries in (r.index.conflicts or [])
                        if any(e is not None and e.path == path for e in entries)), None)
        if entries is None:
            raise GitError("This file is no longer conflicted. Refresh the repository.")
        if any(e is not None and e.mode not in (0o100644, 0o100755) for e in entries):
            raise GitError("Resolve symbolic-link and submodule conflicts with an external tool.")
        if any(e is not None and e.path != path for e in entries):
            raise GitError("Resolve rename conflicts with an external tool.")
        target = _conflict_path(repo, path)
        worktree = target.read_bytes() if target.exists() else None
        data = [bytes(r[e.id].data) if e is not None else b"" for e in entries]
        ours_label = _commit_label(r, str(r.head.target),
                                   r.head.shorthand if not r.head_is_detached else "")
        theirs_label = "Incoming"
        operation = ""
        for name in ("MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD"):
            marker = Path(r.path) / name
            if marker.exists():
                oid = marker.read_text(encoding="ascii").strip().splitlines()[0]
                operation = f"{name}:{oid}"
                theirs_label = (
                    f"Before reverted changes ({oid[:7]})" if name == "REVERT_HEAD"
                    else _commit_label(r, oid)
                )
                break
        identity = (str(Path(r.path).resolve()), r.head.name, str(r.head.target), operation,
                    *(f"{e.id}:{e.mode}:{e.path}" if e else "" for e in entries))
        return ConflictSnapshot(
            path, *data, ours_label, theirs_label, identity, worktree,
            ours_missing=entries[1] is None, theirs_missing=entries[2] is None,
            base_missing=entries[0] is None,
        )
    except (pygit2.GitError, KeyError, ValueError, OSError) as exc:
        raise GitError(f"Cannot read conflict {path!r}: {exc}") from exc


def _load_cli_conflict(repo: RepositoryManager, path: str) -> ConflictSnapshot:
    """Read SHA-256 index stages with the same stale-draft checks as libgit2."""
    target = _conflict_path(repo, path)
    entries = repo.cli.git("ls-files", "--unmerged", "-z", "--", path)
    stages = [b"", b"", b""]
    ids = ["", "", ""]
    for record in entries.split(b"\0"):
        if not record:
            continue
        meta, _, raw_name = record.partition(b"\t")
        mode, sha, stage = meta.decode("ascii").split()
        if raw_name.decode("utf-8", "surrogateescape") != path or stage not in ("1", "2", "3"):
            raise GitError("Resolve rename conflicts with an external tool.")
        if mode not in ("100644", "100755"):
            raise GitError("Resolve symbolic-link and submodule conflicts with an external tool.")
        pos = int(stage) - 1
        stages[pos] = repo.cli.git("cat-file", "blob", sha, env={"GIT_NO_LAZY_FETCH": "1"})
        ids[pos] = f"{sha}:{mode}:{path}"
    if not any(ids):
        raise GitError("This file is no longer conflicted. Refresh the repository.")
    head, branch = repo.head_info()
    git_dir = Path(repo.cli.path)
    incoming = ""
    operation = ""
    for name in ("MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD"):
        marker = git_dir / name
        if marker.is_file():
            incoming = marker.read_text(encoding="ascii").strip().partition("\n")[0]
            operation = f"{name}:{incoming}"
            break
    identity = (str(git_dir.resolve()), branch or "", head or "", operation, *ids)
    return ConflictSnapshot(
        path, *stages, f"{branch or 'HEAD'} · {(head or '')[:12]}",
        f"Incoming · {incoming[:12]}" if incoming else "Incoming", identity,
        target.read_bytes() if target.exists() else None,
        ours_missing=not ids[1], theirs_missing=not ids[2], base_missing=not ids[0],
    )


def _commit_label(r: pygit2.Repository, oid: str, branch: str = "") -> str:
    commit = r[pygit2.Oid(hex=oid)]
    if not branch:
        names = []
        for name in r.references:
            if name.startswith(("refs/heads/", "refs/remotes/")):
                ref = r.references[name].resolve()
                if str(ref.target) == oid:
                    names.append(ref.shorthand)
        branch = ", ".join(names) or "commit"
    subject = commit.message.splitlines()[0] if commit.message else ""
    return f"{branch} · {oid[:8]} · {subject}"


def _conflict_path(repo: RepositoryManager, path: str) -> Path:
    root = Path(repo.path).resolve()
    relative = Path(path)
    target = root / relative
    if (relative.is_absolute() or any(p.lower() in ("..", ".git") for p in relative.parts)
            or target.is_symlink() or not target.resolve().is_relative_to(root)):
        raise GitError("Conflict path must be a regular file inside the working directory.")
    return target


def _stage_deletion(repo: RepositoryManager, snapshot: ConflictSnapshot) -> None:
    """Drop all unmerged stages of exactly one path, with no stage-zero blob."""
    path = snapshot.path
    current = load_conflict(repo, path)
    if current.identity != snapshot.identity or current.worktree is not None:
        raise GitError("The conflict changed during deletion. Reopen the file.")
    if repo.cli:
        from src.core.index_batch import run_index_git

        run_index_git(repo.cli, Path(repo.cli.path) / "index",
                      ["update-index", "--force-remove", "--", path])
        return
    index = repo.repo.index
    try:
        conflicts = index.conflicts
        if conflicts is None:
            raise GitError("The file is no longer conflicted.")
        del conflicts[path]
        index.write()
    except (pygit2.GitError, KeyError, ValueError, OSError) as exc:
        index.read(force=True)
        raise GitError(f"Cannot stage deletion of {path!r}: {exc}") from exc


def write_resolution(
    repo: RepositoryManager, snapshot: ConflictSnapshot, data: bytes | None,
) -> None:
    """None explicitly selects a missing stage. Empty bytes keep an empty file."""
    deletion = (review_deletion(repo, [snapshot.path])
                if data is None and snapshot.worktree is not None else None)
    current = load_conflict(repo, snapshot.path)
    if current.identity != snapshot.identity or current.worktree != snapshot.worktree:
        raise GitError("Конфликт или файл изменился на диске. "
                       "Откройте его заново; черновик сохранён.")
    if data is None:
        if not (current.ours_missing or current.theirs_missing):
            raise GitError("Neither side of this conflict deleted the file.")
        with pending_deletion(repo, deletion) if deletion else nullcontext():
            _stage_deletion(repo, snapshot)
        return
    target = _conflict_path(repo, snapshot.path)
    created = False
    try:
        if snapshot.worktree is None:
            target.parent.mkdir(parents=True, exist_ok=True)
            # Exclusive creation refuses a file created since the check above.
            with target.open("xb") as stream:
                stream.write(data)
            created = True
        else:
            replace_text_file(repo.path, snapshot.path, snapshot.worktree, data)
        if repo.cli:
            # Keep SHA-256 staging under the same editor, filter and hook
            # policy as the interactive sequencer. Stage only the exact path.
            from src.core.rebase_plan import _run, rebase_git_options

            with TemporaryDirectory(prefix="git-py-no-hooks-") as hooks:
                _run(repo, *rebase_git_options(repo), "-c", f"core.hooksPath={hooks}",
                     "add", "--", snapshot.path)
        else:
            repo.repo.index.read(force=True)
            repo.repo.index.add(snapshot.path)
            repo.repo.index.write()
    except (GitError, pygit2.GitError, KeyError, ValueError, OSError) as exc:
        # Keep the unresolved index and return the original working file if staging failed.
        if created and target.read_bytes() == data:
            target.unlink()
        elif snapshot.worktree is not None and target.exists() and target.read_bytes() == data:
            replace_text_file(repo.path, snapshot.path, data, snapshot.worktree)
        if not repo.cli:
            repo.repo.index.read(force=True)
        raise GitError(f"Cannot save resolution for {snapshot.path!r}: {exc}") from exc


def compare_three_way(base: str, ours: str, theirs: str) -> list[MergeRegion]:
    """Group overlapping base edits and keep independent changes automatically.

    Adjacent replacements do not conflict; insertions at a replacement boundary
    are grouped conservatively. Lines retain their endings, including EOF.
    """
    ancestor = base.splitlines(keepends=True)
    sides = [ours.splitlines(keepends=True), theirs.splitlines(keepends=True)]
    edits = []
    for side, lines in enumerate(sides):
        for tag, a, b, c, d in SequenceMatcher(None, ancestor, lines, autojunk=False).get_opcodes():
            if tag != "equal":
                edits.append((a, b, side, lines[c:d]))
    edits.sort(key=lambda edit: (edit[0], edit[1], edit[2]))
    regions = []
    cursor = 0
    index = 0
    while index < len(edits):
        start, end, _, _ = edits[index]
        group = [edits[index]]
        index += 1
        while index < len(edits):
            a, b, _, _ = edits[index]
            if a > end or (a == end and b > a and all(x[1] > x[0] for x in group)):
                break
            group.append(edits[index])
            end = max(end, b)
            index += 1
        if cursor < start:
            common = tuple(ancestor[cursor:start])
            regions.append(MergeRegion(common, common, common, common))
        versions = []
        for side in (0, 1):
            content = []
            pos = start
            for a, b, edited_side, replacement in group:
                if edited_side == side:
                    content.extend(ancestor[pos:a])
                    content.extend(replacement)
                    pos = b
            content.extend(ancestor[pos:end])
            versions.append(tuple(content))
        original = tuple(ancestor[start:end])
        left, right = versions
        automatic = (left if left == right or right == original
                     else right if left == original else None)
        regions.append(MergeRegion(left, right, original, automatic))
        cursor = end
    if cursor < len(ancestor):
        common = tuple(ancestor[cursor:])
        regions.append(MergeRegion(common, common, common, common))
    return regions

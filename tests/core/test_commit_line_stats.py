"""Commit details show first-parent line counts without reading the working copy."""
import subprocess

import pytest
from src.core.exceptions import GitError
from src.core.models import FileChange, FileStatus
from src.core.name_status import parse_raw_numstat
from src.core.repository import RepositoryManager
from src.core.sha256_repository import Sha256Repository


@pytest.mark.parametrize("repo_fixture", ["tmp_git_repo", "repo256"])
def test_commit_line_stats(request, repo_fixture):
    root = request.getfixturevalue(repo_fixture)

    def git(*args):
        command = [
            "git", "-C", str(root), "-c", "user.name=Tester", "-c", "user.email=t@example.org",
            "-c", "commit.gpgSign=false", "-c", "core.autocrlf=false", *args,
        ]
        return subprocess.check_output(command).strip().decode()

    content = b"".join(f"line {n}\n".encode() for n in range(30))
    (root / "old").write_bytes(content + b"before")
    (root / "remove").write_bytes(b"first\nsecond\n")
    (root / "image").write_bytes(b"\0binary\n")
    (root / "move.bin").write_bytes(b"\0unchanged")
    (root / "empty").touch()
    git("add", ".")
    git("commit", "-m", "root")
    initial = git("rev-parse", "HEAD")
    manager = RepositoryManager(str(root))

    def read(revision):
        changes = manager.get_commit_changes(revision, include_line_stats=True)
        return {c.path: (c.status, c.line_stats) for c in changes}

    assert read(initial) == {
        "old": (FileStatus.NEW, (31, 0)),
        "remove": (FileStatus.NEW, (2, 0)),
        "image": (FileStatus.NEW, None),
        "move.bin": (FileStatus.NEW, None),
        "empty": (FileStatus.NEW, (0, 0)),
    }

    name = "новый файл [1]"
    (root / "old").rename(root / name)
    (root / name).write_bytes(content + b"after\nmore")
    (root / "image").write_bytes(b"\0other")
    (root / "move.bin").rename(root / "moved.bin")
    (root / "remove").unlink()
    git("add", "-A")
    tree = git("write-tree")
    # The merge tree is identical to the second parent's tree.
    second = git("commit-tree", tree, "-m", "second")
    merge = git("commit-tree", tree, "-p", initial, "-p", second, "-m", "merge")
    (root / name).write_bytes(b"uncommitted")
    assert read(merge) == {
        name: (FileStatus.RENAMED, (2, 1)),
        "image": (FileStatus.MODIFIED, None),
        "moved.bin": (FileStatus.RENAMED, None),
        "remove": (FileStatus.DELETED, (0, 2)),
    }
    assert all(c.line_stats is None for c in manager.get_commit_changes(merge))
    manager.close()


def test_raw_numstat_keeps_tabs_newlines_and_rename_destination():
    data = (
        b":100644 100644 123 456 R097\0old\0new\tpath\n\0"
        b"12\t3\t\0old\0new\tpath\n\0"
    )
    assert parse_raw_numstat(data) == [FileChange("new\tpath\n", FileStatus.RENAMED, (12, 3))]
    assert parse_raw_numstat(b"") == []
    with pytest.raises(GitError):
        parse_raw_numstat(data[:-1])


def test_missing_stats_preserve_file_list(monkeypatch):
    repo = Sha256Repository("unused", None)
    calls = []

    def diff(self, revision, options, paths):
        calls.append(options)
        if "--numstat" in options:
            raise GitError("Missing blob")
        return b"M\0first\0D\0second\0"

    monkeypatch.setattr(Sha256Repository, "commit_diff", diff)
    assert repo.changes("HEAD", include_line_stats=True) == [
        FileChange("first", FileStatus.MODIFIED), FileChange("second", FileStatus.DELETED),
    ]
    assert calls == [["--raw", "--numstat", "-z"], ["--name-status", "-z"]]

"""Reflogs are local files. Their old values must survive gaps and expired objects."""
import os
import stat
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pygit2
import pytest
from src.core import reflog
from src.core.exceptions import GitError
from src.core.reflog import list_reflog_refs, read_reflog_page
from src.core.repository import RepositoryManager


def _git(path, *args):
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Author", "GIT_AUTHOR_EMAIL": "author@example.org",
        "GIT_COMMITTER_NAME": "Журнал Git", "GIT_COMMITTER_EMAIL": "git@example.org",
        "GIT_COMMITTER_DATE": "@1700000000 -0330",
    }
    return subprocess.check_output(
        ["git", "-C", str(path), *args], env=env, stderr=subprocess.PIPE,
    ).decode().strip()


def _state(manager):
    admin = Path(manager.storage.path)
    return tuple((admin / name).read_bytes() for name in ("HEAD", "index", "logs/HEAD"))


def _log(manager):
    return Path(manager.storage.path) / "logs" / "HEAD"


def _line(old, new, message="test", zone="+0545"):
    return f"{old} {new} A User <a@b.c> 1700000000 {zone}\t{message}\n".encode()


@pytest.mark.parametrize("detached", [False, True])
def test_external_soft_reset_preserves_local_state_across_reopen(committed_repo, detached):
    manager = committed_repo
    root = Path(manager.path)
    if detached:
        _git(root, "checkout", "--detach", "-q")
    lost = _git(root, "rev-parse", "HEAD")
    kept = _git(root, "rev-parse", "HEAD^")
    (root / "hello.txt").write_bytes(b"selected\n")
    _git(root, "add", "hello.txt")
    (root / "hello.txt").write_bytes(b"unstaged\n")
    _git(root, "reset", "--soft", kept)
    manager.close()
    manager.open(str(root))
    before = _state(manager)
    page = read_reflog_page(manager, limit=1)
    row, = page.entries
    assert row.ref == page.ref == "HEAD" and row.index == 0
    assert row.old_sha == lost and row.sha == kept and row.old_available and row.available
    assert row.timestamp == 1700000000 and row.offset_minutes == -210
    assert row.actor == "Журнал Git <git@example.org>" and "reset" in row.message
    assert page.next_cursor and not page.notice
    assert manager.repo.head_is_detached is detached
    assert _state(manager) == before and (root / "hello.txt").read_bytes() == b"unstaged\n"
    assert _git(root, "show", ":hello.txt") == "selected"


def test_linked_head_is_private_and_branch_remote_and_stash_logs_are_shared(
    committed_repo, linked_worktree,
):
    root = Path(committed_repo.path)
    linked = Path(linked_worktree.path)
    branch = "refs/heads/agents-ide/run/test-worktree"
    remote = "refs/remotes/origin/users/имя@example.org"
    _git(root, "update-ref", "--create-reflog", "-m", "remote tracking", remote, "HEAD")
    _git(root, "symbolic-ref", "refs/remotes/origin/HEAD", remote)
    _git(root, "tag", "hidden-tag")
    (root / "hello.txt").write_bytes(b"stash me")
    _git(root, "stash", "push", "-m", "stashed")
    _git(linked, "commit", "--allow-empty", "-m", "linked change")
    before = _state(committed_repo), _state(linked_worktree)
    refs = list_reflog_refs(linked_worktree)
    assert refs == list_reflog_refs(committed_repo)
    assert refs[0] == "HEAD" and set(refs[1:]) == {branch, "refs/heads/main", remote, "refs/stash"}
    main_head = read_reflog_page(committed_repo).entries[0]
    linked_head = read_reflog_page(linked_worktree).entries[0]
    assert main_head.sha != linked_head.sha and linked_head.message == "commit: linked change"
    for ref in refs[1:]:
        shared = read_reflog_page(committed_repo, ref)
        assert shared.entries and shared == read_reflog_page(linked_worktree, ref)
    assert read_reflog_page(linked_worktree, remote).entries[0].message == "remote tracking"
    assert (_state(committed_repo), _state(linked_worktree)) == before


def test_true_old_id_with_gaps_missing_objects_and_non_commit_values(committed_repo):
    r = committed_repo.repo
    sha = str(r.head.target)
    blob = str(r.index["hello.txt"].id)
    missing, zero = "d" * 40, "0" * 40
    _log(committed_repo).write_bytes(
        _line(zero, sha, "root") + _line(missing, sha, "gap\tdetails")
        + _line(sha, blob, "not a commit") + _line(sha, zero, "removed"),
    )
    page = read_reflog_page(committed_repo)
    removed, non_commit, gap, root = page.entries
    assert [entry.index for entry in page.entries] == [0, 1, 2, 3]
    assert not removed.sha and not removed.available and removed.old_available
    assert non_commit.sha == blob and not non_commit.available and non_commit.old_sha == sha
    assert gap.old_sha == missing != root.sha and not gap.old_available and gap.available
    assert gap.message == "gap\tdetails" and gap.offset_minutes == 345
    assert not root.old_sha and not root.old_available and root.index == 3
    assert page.next_cursor is None and not page.notice


def test_legacy_odb_without_read_header_checks_exact_types(committed_repo):
    repo = committed_repo.repo
    sha = str(repo.head.target)
    blob = str(repo.index["hello.txt"].id)
    missing = "d" * 40
    _log(committed_repo).write_bytes(_line(missing, sha) + _line(sha, blob))
    page = read_reflog_page(committed_repo)
    legacy_odb = SimpleNamespace(read=repo.odb.read)
    manager = SimpleNamespace(cli=None, repo=SimpleNamespace(odb=legacy_odb))
    assert reflog._available(manager, page.entries) == {sha}


def test_missing_loose_commit_does_not_hide_older_sha1_entries(committed_repo, monkeypatch):
    repo = committed_repo.repo
    tip = repo.head.peel(pygit2.Commit)
    repo.head.set_target(tip.parent_ids[0], message="external reset")

    def forbidden(*args, **kwargs):
        raise AssertionError("Native object lookup must not invoke filters or fetch missing data")

    monkeypatch.setattr(subprocess, "run", forbidden)
    assert read_reflog_page(committed_repo).entries[0].old_available
    oid = str(tip.id)
    obj = Path(repo.path) / "objects" / oid[:2] / oid[2:]
    obj.rename(Path(committed_repo.path) / "saved-object")
    page = read_reflog_page(committed_repo)
    assert page.entries[0].old_sha == oid and not page.entries[0].old_available
    assert page.entries[1].sha == oid and not page.entries[1].available
    assert page.entries[2].available


def test_sha256_linked_checkout_and_expired_object(repo256, tmp_path_factory, monkeypatch):
    _git(repo256, "commit", "--allow-empty", "-m", "initial")
    first = _git(repo256, "rev-parse", "HEAD")
    linked = tmp_path_factory.mktemp("reflog linked")
    _git(repo256, "worktree", "add", "-b", "topic", str(linked))
    _git(linked, "commit", "--allow-empty", "-m", "second")
    second = _git(linked, "rev-parse", "HEAD")
    _git(linked, "reset", "--soft", first)
    manager = RepositoryManager(str(linked))
    main = RepositoryManager(str(repo256))
    monkeypatch.setenv("GIT_DIR", str(repo256 / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(repo256))
    assert "refs/heads/topic" in list_reflog_refs(manager)
    before = _state(manager), _state(main)
    entry = read_reflog_page(manager, limit=1).entries[0]
    assert len(entry.old_sha) == 64 and entry.old_sha == second and entry.old_available
    assert entry.sha == first and entry.available
    assert entry.actor == "Журнал Git <git@example.org>" and entry.offset_minutes == -210
    obj = repo256 / ".git" / "objects" / second[:2] / second[2:]
    obj.rename(repo256 / "retained-outside-odb")
    expired = read_reflog_page(main, "refs/heads/topic").entries[0]
    assert expired.sha == first and expired.available
    assert expired.old_sha == second and not expired.old_available
    assert (_state(manager), _state(main)) == before


def test_missing_empty_malformed_and_no_message_records(committed_repo):
    manager = committed_repo
    sha = str(manager.repo.head.target)
    path = _log(manager)
    path.rename(path.with_suffix(".saved"))
    missing = read_reflog_page(manager)
    assert not missing.entries and missing.notice and not path.exists()
    path.touch()
    empty = read_reflog_page(manager)
    assert not empty.entries and empty.notice and empty.next_cursor is None
    row = _line(sha, sha).partition(b"\t")[0] + b"\n"
    path.write_bytes(
        row + b"broken\n" + _line(sha, sha, zone="+0259") + _line(sha, sha, zone="+0160")
        + _line(sha, sha, "incomplete").rstrip(b"\n"),
    )
    mixed = read_reflog_page(manager)
    assert len(mixed.entries) == 2 and mixed.notice
    assert mixed.entries[0].offset_minutes == 179 and mixed.entries[1].message == ""


def test_pages_cross_block_and_page_boundaries_in_reverse_order(committed_repo, monkeypatch):
    manager = committed_repo
    sha = str(manager.repo.head.target)
    records = [_line(sha, sha, f"шаг {n}") for n in range(37)]
    _log(manager).write_bytes(b"".join(records))
    monkeypatch.setattr(reflog, "_BLOCK", 19)
    monkeypatch.setattr(reflog, "_PAGE_BYTES", 450)
    cursor = None
    events = []
    while True:
        page = read_reflog_page(manager, cursor=cursor, limit=5)
        assert 1 <= len(page.entries) < 5 and not page.notice
        events.extend(page.entries)
        cursor = page.next_cursor
        if cursor is None:
            break
    assert [event.message for event in events] == [f"шаг {n}" for n in reversed(range(37))]
    assert [event.index for event in events] == list(range(37))


def test_long_reflog_only_reads_tail_for_first_page(committed_repo, monkeypatch):
    sha = str(committed_repo.repo.head.target)
    path = _log(committed_repo)
    path.write_bytes(_line(sha, sha) * 25_000)
    assert path.stat().st_size > reflog._PAGE_BYTES
    reads = []
    records = reflog._records

    class CountReads:
        def __init__(self, stream):
            self.seek = stream.seek
            self._stream = stream

        def read(self, length):
            reads.append(length)
            return self._stream.read(length)

    monkeypatch.setattr(reflog, "_records", lambda stream, end: records(CountReads(stream), end))
    page = read_reflog_page(committed_repo)
    assert len(page.entries) == 100 and page.next_cursor
    assert sum(reads) == reflog._BLOCK


def test_oversized_record_returns_explicit_notice(committed_repo):
    sha = str(committed_repo.repo.head.target)
    path = _log(committed_repo)
    path.write_bytes(_line(sha, sha, "x" * reflog._PAGE_BYTES))
    page = read_reflog_page(committed_repo)
    assert not page.entries and page.next_cursor is None and "limit" in page.notice


@pytest.mark.parametrize("change", ["append", "edit", "remove", "ref", "other-repo"])
def test_cursor_is_bound_to_ref_file_and_snapshot(committed_repo, linked_worktree, change):
    manager = committed_repo
    cursor = read_reflog_page(manager, limit=1).next_cursor
    assert cursor is not None
    path = _log(manager)
    ref = "HEAD"
    if change == "append":
        with path.open("ab") as stream:
            stream.write(path.read_bytes())
    elif change == "edit":
        stamp = path.stat()
        path.write_bytes(path.read_bytes().replace(b"world", b"WORLD"))
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    elif change == "remove":
        path.rename(path.with_suffix(".other"))
    elif change == "ref":
        ref = "refs/heads/main"
    else:
        manager = linked_worktree
    with pytest.raises(GitError, match="changed"):
        read_reflog_page(manager, ref, cursor=cursor)


def test_mutation_during_object_lookup_invalidates_page(committed_repo, monkeypatch):
    lookup = reflog._available

    def raced(manager, entries):
        available = lookup(manager, entries)
        with _log(manager).open("ab") as stream:
            stream.write(b"more\n")
        return available

    monkeypatch.setattr(reflog, "_available", raced)
    with pytest.raises(GitError, match="changed"):
        read_reflog_page(committed_repo)


def test_append_between_stat_and_open_cannot_skip_latest_record(committed_repo, monkeypatch):
    opener = reflog._open_log

    def raced(path, flags):
        with Path(path).open("ab") as stream:
            stream.write(b"changed\n")
        return opener(path, flags)

    monkeypatch.setattr(reflog, "_open_log", raced)
    with pytest.raises(GitError, match="changed"):
        read_reflog_page(committed_repo)


@pytest.mark.parametrize("ref", [
    "", "ORIG_HEAD", "HEAD@{0}", "../config", "refs/heads/../../config",
    "refs/heads/foo\\bar", "refs/stash/other", "refs/tags/a", "refs/heads/foo\0bar",
    "refs/heads/foo:stream", "refs/remotes/../config", "refs/heads/CON",
])
def test_only_literal_local_ref_names_are_allowed(committed_repo, ref):
    with pytest.raises(GitError):
        read_reflog_page(committed_repo, ref)


def test_rejects_hardlinks_and_redirected_parent_directories(committed_repo, monkeypatch):
    path = _log(committed_repo)
    path.with_name("refs").joinpath("heads", "linked").hardlink_to(path)
    with pytest.raises(GitError, match="regular"):
        read_reflog_page(committed_repo, "refs/heads/linked")
    original = Path.lstat

    def redirected(item):
        if item == path.parent:
            return SimpleNamespace(st_mode=stat.S_IFLNK)
        return original(item)

    monkeypatch.setattr(Path, "lstat", redirected)
    with pytest.raises(GitError, match="redirected"):
        read_reflog_page(committed_repo)


def test_page_size_cursor_and_unsupported_backend(committed_repo):
    for limit in (0, -1, 501, True):
        with pytest.raises(GitError):
            read_reflog_page(committed_repo, limit=limit)
    cursor = read_reflog_page(committed_repo, limit=1).next_cursor
    with pytest.raises(GitError):
        read_reflog_page(committed_repo, cursor=replace(cursor, position=-1))
    committed_repo.repo.config["extensions.refStorage"] = "reftable"
    with pytest.raises(GitError, match="reftable"):
        list_reflog_refs(committed_repo)
    with pytest.raises(GitError, match="reftable"):
        read_reflog_page(committed_repo)

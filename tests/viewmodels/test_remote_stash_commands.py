"""SSH stash command history with real worktrees and changes from another Git client."""
from __future__ import annotations

from copy import copy

import pytest
from src.core.exceptions import GitError, MergeConflictError, StashSaveError
from src.core.remote import stash
from src.core.remote.mutation import verify_snapshot
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.target import SshTarget
from src.core.remote.transport import LocalTransport, SshTransport
from src.viewmodels.commands import (
    CommandProcessor,
    StashApplyCommand,
    StashDropCommand,
    StashPopCommand,
    StashPushCommand,
    StashPushStagedCommand,
    StashSingleFileCommand,
)
from src.viewmodels.remote_stash_commands import RemoteStashCommand


@pytest.fixture
def checkout(interactive_history):
    root, git = interactive_history
    with RemoteRepositoryManager(LocalTransport(root)) as repo:
        repo.open()
        yield repo, CommandProcessor(), root, git


def _stash(root, git, name, data):
    (root / name).write_bytes(data)
    git("stash", "push", "--quiet", "-m", name, "--", name)
    return git("rev-parse", "refs/stash")


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
def test_push_round_trip_preserves_partial_index_and_untracked_bytes(checkout):
    repo, processor, root, git = checkout
    first, other, new = root / "one", root / "two", root / "misc" / "new data"
    first.write_bytes(b"staged\0content")
    git("add", "one")
    first.write_bytes(b"worktree\0content\r\n")
    other.unlink()
    new.parent.mkdir()
    new.write_bytes(b"new")
    before = git("ls-files", "-s")
    command = RemoteStashCommand(repo, "push", message="original")
    processor.execute(command)
    oid = git("rev-parse", "refs/stash")
    assert not git("status", "--short") and not new.exists()
    assert processor.undo() and not git("stash", "list")
    assert git("ls-files", "-s") == before
    assert first.read_bytes() == b"worktree\0content\r\n" and not other.exists()
    assert new.read_bytes() == b"new"
    assert processor.redo() and not git("status", "--short")
    assert git("rev-parse", "refs/stash") == oid and "original" in git("stash", "list")
    assert processor.undo() and git("ls-files", "-s") == before


@pytest.mark.parametrize("action", ["apply", "pop", "drop"])
def test_older_stash_cycle_preserves_other_entries_and_work(checkout, action):
    repo, processor, root, git = checkout
    oid = _stash(root, git, "one", b"first stash\n")
    other = _stash(root, git, "two", b"second stash\n")
    (root / "two").write_bytes(b"unrelated staged\n")
    git("add", "two")
    (root / "two").write_bytes(b"unrelated edit\n")
    repo.refresh()
    command_type = {"apply": StashApplyCommand, "pop": StashPopCommand, "drop": StashDropCommand}
    command = command_type[action](repo, index=1)
    processor.execute(command)
    expected = b"modify one\n" if action == "drop" else b"first stash\n"
    assert (root / "one").read_bytes() == expected
    assert [s.sha for s in repo.stash_list] == ([other, oid] if action == "apply" else [other])
    assert processor.undo() and (root / "one").read_bytes() == b"modify one\n"
    assert {s.sha for s in repo.stash_list} == {oid, other}
    assert processor.redo() and (root / "one").read_bytes() == expected
    assert [s.sha for s in repo.stash_list] == ([other, oid] if action == "apply" else [other])
    assert git("show", ":two") == "unrelated staged"
    assert (root / "two").read_bytes() == b"unrelated edit\n"


@pytest.mark.parametrize("action", ["staged", "single"])
def test_partial_push_leaves_unrelated_files_alone(checkout, action):
    repo, processor, root, git = checkout
    (root / "one").write_bytes(b"chosen\n")
    git("add", "one")
    if action == "single":
        (root / "one").write_bytes(b"unstaged\n")
        (root / "two").write_bytes(b"other staged\n")
        git("add", "two")
    (root / "two").write_bytes(b"other dirty\n")
    before = git("ls-files", "-s")
    command = (
        StashSingleFileCommand(repo, "one") if action == "single" else StashPushStagedCommand(repo)
    )
    processor.execute(command)
    assert (root / "one").read_bytes() == b"modify one\n"
    assert git("show", ":one") == "modify one"
    oid = git("rev-parse", "refs/stash")
    (root / "two").write_bytes(b"yet another edit\n")
    assert processor.undo() and git("ls-files", "-s") == before and not git("stash", "list")
    assert (root / "one").read_bytes() == (b"unstaged\n" if action == "single" else b"chosen\n")
    assert processor.redo() and git("rev-parse", "refs/stash") == oid
    assert (root / "two").read_bytes() == b"yet another edit\n"


def test_pop_index_only_change_preserves_unrelated_staged_entry(checkout):
    repo, processor, root, git = checkout
    (root / "one").write_bytes(b"index only\n")
    git("add", "one")
    (root / "one").write_bytes(b"modify one\n")
    processor.execute(RemoteStashCommand(repo, "push"))
    oid = git("rev-parse", "refs/stash")
    (root / "two").write_bytes(b"also staged\n")
    git("add", "two")
    (root / "two").write_bytes(b"also dirty\n")
    repo.refresh()
    processor.execute(RemoteStashCommand(repo, "pop"))
    assert git("show", ":one") == "index only" and (root / "one").read_bytes() == b"modify one\n"
    assert not repo.stash_list and git("show", ":two") == "also staged"
    assert (root / "two").read_bytes() == b"also dirty\n"
    assert processor.undo() and git("rev-parse", "refs/stash") == oid
    assert git("show", ":one") == "modify one" and git("show", ":two") == "also staged"
    assert processor.redo() and not repo.stash_list
    assert git("show", ":one") == "index only" and git("show", ":two") == "also staged"
    assert (root / "two").read_bytes() == b"also dirty\n"


def test_replay_checks_every_index_record_and_file_before_changing_any(checkout):
    repo, processor, root, git = checkout
    for name in ("one", "two"):
        (root / name).write_bytes(b"archive\n")
    git("stash", "push", "-m", "both")
    repo.refresh()
    entry = repo.stash_list[0]
    command = RemoteStashCommand(repo, "files", expected_oid=entry.sha, paths=["one", "two"])
    processor.execute(command)
    assert git("show", ":one") == git("show", ":two") == "archive"
    git("restore", "--staged", "two")
    assert not processor.undo() and processor.peek_undo_command() is command
    assert (root / "one").read_bytes() == b"archive\n" and git("show", ":two") == "modify two"
    git("add", "two")
    assert processor.undo() and not git("status", "--short")
    (root / "two").write_bytes(b"external")
    assert not processor.redo() and processor.peek_redo_command() is command
    assert (root / "one").read_bytes() == b"modify one\n"
    assert (root / "two").read_bytes() == b"external"
    git("restore", "two")
    assert processor.redo() and git("show", ":one") == "archive"
    assert git("rev-parse", "refs/stash") == entry.sha


def test_push_undo_refuses_changed_branch_or_index_and_follows_exact_oid(checkout):
    repo, processor, root, git = checkout
    (root / "one").write_bytes(b"archived\n")
    command = StashPushCommand(repo)
    processor.execute(command)
    oid = git("rev-parse", "refs/stash")
    other = _stash(root, git, "two", b"external\n")
    git("checkout", "-qb", "elsewhere")
    assert not processor.undo() and processor.peek_undo_command() is command
    git("checkout", "-q", "main")
    (root / "one").write_bytes(b"external staged\n")
    git("add", "one")
    (root / "one").write_bytes(b"modify one\n")
    assert not processor.undo() and git("show", ":one") == "external staged"
    git("restore", "--staged", "one")
    assert processor.undo() and git("rev-parse", "refs/stash") == other
    assert (root / "one").read_bytes() == b"archived\n"
    (root / "one").write_bytes(b"edited\n")
    assert not processor.redo() and processor.peek_redo_command() is command
    assert git("rev-parse", "refs/stash") == other
    (root / "one").write_bytes(b"archived\n")
    assert processor.redo() and git("rev-parse", "refs/stash") == oid


@pytest.mark.parametrize("action", ["drop", "pop", "apply"])
def test_execute_refuses_a_moved_selection(checkout, action):
    repo, processor, root, git = checkout
    first = _stash(root, git, "one", b"archive\n")
    repo.refresh()
    command = RemoteStashCommand(repo, action)
    second = _stash(root, git, "two", b"external\n")
    with pytest.raises(GitError, match="stash list changed"):
        processor.execute(command)
    assert [s.sha for s in repo.stash_list] == [second, first]
    assert not processor.can_undo and not git("status", "--short")


def test_noop_and_oversize_stash_do_not_modify_the_history(checkout):
    repo, processor, root, git = checkout
    processor.execute(RemoteStashCommand(repo, "push"))
    processor.execute(RemoteStashCommand(repo, "staged"))
    assert not processor.can_undo
    (root / "one").write_bytes(b"too big\n")
    with pytest.raises(GitError, match="limit"):
        processor.execute(RemoteStashCommand(repo, "push", max_backup_bytes=2))
    assert not processor.can_undo and not git("stash", "list")
    assert (root / "one").read_bytes() == b"too big\n"


def test_push_keeps_archive_if_contents_changed_before_git_started(checkout, monkeypatch):
    repo, processor, root, git = checkout
    (root / "one").write_bytes(b"old content\n")
    push = stash.stash_push

    def race(*args, **kwargs):
        (root / "one").write_bytes(b"new content\n")
        return push(*args, **kwargs)

    monkeypatch.setattr(stash, "stash_push", race)
    with pytest.raises(StashSaveError) as error:
        processor.execute(RemoteStashCommand(repo, "push"))
    assert error.value.saved_oid == git("rev-parse", "refs/stash")
    assert git("show", "refs/stash:one") == "new content"
    assert not processor.can_undo


def test_pop_keeps_archive_on_conflict(checkout):
    repo, processor, root, git = checkout
    oid = _stash(root, git, "one", b"archive\n")
    (root / "one").write_bytes(b"different edit\n")
    git("commit", "-qam", "new HEAD")
    repo.refresh()
    with pytest.raises(MergeConflictError) as error:
        processor.execute(RemoteStashCommand(repo, "pop"))
    assert error.value.source_oid == oid and error.value.conflicting_paths == ["one"]
    assert git("rev-parse", "refs/stash") == oid and not processor.can_undo


@pytest.mark.parametrize("reply_lost", [False, True])
def test_drop_failure_never_erases_both_archive_and_files(checkout, monkeypatch, reply_lost):
    repo, processor, root, git = checkout
    (root / "one").write_bytes(b"archive\n")
    command = RemoteStashCommand(repo, "push")
    processor.execute(command)
    oid = git("rev-parse", "refs/stash")
    drop = stash.stash_drop

    def fail_drop(*args, **kwargs):
        if reply_lost:
            drop(*args, **kwargs)
        raise GitError("could not drop")

    monkeypatch.setattr(stash, "stash_drop", fail_drop)
    assert not processor.undo() and processor.peek_undo_command() is command
    if reply_lost:
        assert not git("stash", "list") and (root / "one").read_bytes() == b"archive\n"
    else:
        assert git("rev-parse", "refs/stash") == oid and not git("status", "--short")


def test_worker_copies_replay_after_reconnecting(interactive_history, ssh_shell):
    root, git = interactive_history
    (root / "one").write_bytes(b"archive\n")
    (root / "fresh").write_bytes(b"untracked\n")
    target = SshTarget("example.invalid")
    with RemoteRepositoryManager(SshTransport(target, root, control_master=False)) as initial:
        initial.open()
        command = RemoteStashCommand(initial, "push", include_untracked=False)
    for undo in (False, True, False):
        item = copy(command)
        with RemoteRepositoryManager(SshTransport(target, root, control_master=False)) as repo:
            repo.open()
            verify_snapshot(repo)
            repo.defer_refresh = True
            item._repo = repo
            if undo:
                item.undo()
            else:
                item.execute()
            repo.defer_refresh = False
            repo.refresh()
            assert bool(repo.stash_list) != undo
            expected = b"archive\n" if undo else b"modify one\n"
            assert (root / "one").read_bytes() == expected
            assert (root / "fresh").read_bytes() == b"untracked\n"
            assert ssh_shell
        command = item

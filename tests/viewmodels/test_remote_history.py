"""Real SSH-session workflows over a local command transport."""
from __future__ import annotations

import subprocess
import threading

import pytest
from src.core.exceptions import DirtyWorkTreeError, MergeConflictError, SshConnectionError
from src.core.remote.repository import RemoteRepositoryManager
from src.core.remote.target import SshTarget
from src.core.remote.transport import LocalTransport
from src.utils.config import save_config
from src.viewmodels import remote_repository_viewmodel as remote
from src.viewmodels.commands import (
    CommandProcessor,
    DropCommitCommand,
    MergeCommand,
    SquashCommitsCommand,
)
from src.viewmodels.main_viewmodel import MainViewModel
from src.viewmodels.repo_tabs_viewmodel import RepoTab


def _wait(qtbot, main):
    qtbot.waitUntil(lambda: not (main.is_busy() or main.remote.busy), timeout=45000)


@pytest.fixture
def open_session(ssh_diverged, tmp_path, qtbot, monkeypatch):
    file, _ = ssh_diverged
    threads = []
    opened = []

    def transport(*args, **kwargs):
        threads.append(threading.get_ident())
        return LocalTransport(file.parent)

    monkeypatch.setattr("src.viewmodels.remote_repository_viewmodel.SshTransport", transport)

    def start():
        config = tmp_path / "settings.json"
        save_config(config, {"auto_fetch_enabled": False})
        main = MainViewModel(config_path=config)
        errors = []
        main.error_occurred.connect(errors.append)
        main.remote.activate(RepoTab("~/repo", SshTarget("example.invalid")))
        opened.append(main)
        _wait(qtbot, main)
        assert main.remote.snapshot and not errors
        return main, errors

    yield start
    for main in opened:
        _wait(qtbot, main)
        main.remote.deactivate()
    assert threads and threading.get_ident() not in threads


def test_direct_merge_conflict_undo_restores_dev(ssh_diverged):
    file, git = ssh_diverged
    git("checkout", "-q", "dev")
    dev, target, source = (git("rev-parse", ref) for ref in ("dev", "main", "feature"))
    with RemoteRepositoryManager(LocalTransport(file.parent)) as repo:
        repo.open()
        processor = CommandProcessor()
        with pytest.raises(MergeConflictError) as error:
            processor.execute(MergeCommand(repo, "feature", "main"))
        exc = error.value
        assert (exc.source_oid, exc.target_oid, exc.target_branch) == (source, target, "main")
        assert repo.head_info() == (target, "main") and exc.conflicting_paths == [file.name]
        assert processor.can_undo and processor.undo()
        assert repo.head_info() == (dev, "dev") and git("rev-parse", "main") == target
        assert not git("status", "--porcelain")


def test_merge_other_target_after_external_add_undo_and_redo(ssh_diverged, open_session, qtbot):
    file, git = ssh_diverged
    git("checkout", "-q", "dev")
    dev, target, source = (git("rev-parse", ref) for ref in ("dev", "main", "feature"))
    main, errors = open_session()
    changes = []
    main.conflict_state_changed.connect(changes.append)
    main.merge_branch("feature", target="main")
    _wait(qtbot, main)
    state = main.conflict_state()
    assert state and state["source_oid"] == source and state["target_oid"] == target, errors
    assert state["target_branch"] == "main" and changes[-1]["in_progress"]
    assert not main.remote.can_write and not main.command_processor().can_undo
    file.write_bytes(b"resolved by another client\n")
    git("add", file.name)
    main.complete_merge_after_conflict(source, parent_oid=dev, target="main")
    assert errors and "merge changed" in errors.pop() and not main.remote.busy
    main.complete_merge_after_conflict("feature", parent_oid=target, target="main")
    _wait(qtbot, main)
    merged = git("rev-parse", "HEAD")
    assert not main.conflict_state() and not changes[-1]["in_progress"], errors
    assert git("log", "-1", "--format=%P") == f"{target} {source}"
    assert git("rev-parse", "dev") == dev and git("rev-parse", "main") == merged
    main.undo()
    _wait(qtbot, main)
    assert main.remote.snapshot.head == (dev, "dev"), errors
    assert git("rev-parse", "main") == target
    main.redo()
    _wait(qtbot, main)
    assert main.remote.snapshot.head == (merged, "main"), errors
    assert file.read_bytes() == b"resolved by another client\n" and not errors


def test_stale_merge_ref_requires_review_and_clean_merge_clears_state(
    ssh_diverged, open_session, qtbot,
):
    file, git = ssh_diverged
    before = git("rev-parse", "HEAD")
    main, errors = open_session()
    git("branch", "-f", "feature", "main^")
    main.merge_branch("feature", no_ff=True)
    _wait(qtbot, main)
    assert "branch changed" in errors.pop() and not main.remote.can_write
    assert git("rev-parse", "HEAD") == before and not main.command_processor().can_undo
    git("checkout", "-q", "feature")
    (file.parent / "extra").write_bytes(b"added\n")
    git("add", "extra")
    git("commit", "-qm", "extra")
    git("checkout", "-q", "main")
    main.remote.refresh()
    _wait(qtbot, main)
    main.merge_branch("feature", no_ff=True)
    _wait(qtbot, main)
    assert main.remote.can_write and not main.conflict_state() and not errors
    assert git("log", "-1", "--format=%P") == f"{before} {git('rev-parse', 'feature')}"
    assert not (file.parent / ".git" / "MERGE_HEAD").exists()
    assert git("show", "HEAD:extra") == "added" and file.read_bytes() == b"main side\n"


def test_abort_conflicted_merge_restores_original_checkout(ssh_diverged, open_session, qtbot):
    file, git = ssh_diverged
    git("checkout", "-q", "dev")
    main, errors = open_session()
    main.merge_branch("feature", target="main")
    _wait(qtbot, main)
    assert main.remote.can_resume, errors
    main.abort_merge()
    _wait(qtbot, main)
    assert not errors and main.remote.can_write and file.read_bytes() == b"dev side\n"
    assert git("branch", "--show-current") == "dev" and not git("status", "--porcelain")
    assert not main.command_processor().can_undo


@pytest.mark.parametrize("operation", ["pick", "revert", "merge", "stash", "replaced"])
def test_reconnect_after_confirmed_conflict_keeps_its_context(
    ssh_diverged, open_session, qtbot, monkeypatch, operation,
):
    """SSH delivers the conflict, but the next graph request never comes back."""
    file, git = ssh_diverged
    if operation == "merge":
        git("checkout", "-q", "dev")
    elif operation == "stash":
        git("checkout", "-q", "feature")
        file.write_bytes(b"stash side\n")
        git("stash", "push", "-m", "from feature")
        git("checkout", "-q", "main")
    before = git("rev-parse", "HEAD")
    feature = git("rev-parse", "feature")
    main, errors = open_session()
    snapshot = remote._snapshot

    def disconnect(repo, limit):
        assert repo.write_blocker
        raise SshConnectionError("Connection lost.")

    monkeypatch.setattr(remote, "_snapshot", disconnect)
    if operation == "stash":
        main.stash_pop()
    elif operation == "merge":
        main.merge_branch("feature", target="main")
    elif operation == "revert":
        main.revert(feature)
    else:
        main.cherry_pick(feature)
    _wait(qtbot, main)
    assert main.remote.offline and "Conflict" in errors.pop()
    assert not main.remote.can_resume and not main.command_processor().can_undo
    if operation == "replaced":
        git("cherry-pick", "--abort")
        result = subprocess.run(
            ["git", "-C", str(file.parent), "cherry-pick", "dev"], capture_output=True,
        )
        assert result.returncode == 1
    monkeypatch.setattr(remote, "_snapshot", snapshot)
    main.remote.refresh()
    _wait(qtbot, main)
    assert main.remote.can_resume and not errors
    state = main.conflict_state()
    if operation == "replaced":
        assert state["source_oid"] == git("rev-parse", "dev") and state["auto_commit"]
        return
    if operation == "merge":
        assert state["source"] == "feature"
        main.abort_merge()
        _wait(qtbot, main)
        assert git("branch", "--show-current") == "dev"
    else:
        if operation == "stash":
            assert state["operation"] == "stash"
        else:
            assert not state["auto_commit"]
        main.resolve_conflict(file.name, "resolved\n")
        _wait(qtbot, main)
        assert git("show", ":story.txt") == "resolved"
        if operation == "stash":
            assert git("rev-parse", "refs/stash") == state["source_oid"]
            assert not main.command_processor().can_undo
        else:
            main.undo()
            _wait(qtbot, main)
            assert main.command_processor().can_redo and not git("diff", "--cached")
    assert git("rev-parse", "HEAD") == before and not main.conflict_state() and not errors


def test_reopened_merge_refuses_replaced_operation(ssh_diverged, open_session, qtbot):
    file, git = ssh_diverged

    def conflict(branch):
        result = subprocess.run(
            ["git", "-C", str(file.parent), "merge", branch], capture_output=True,
        )
        assert result.returncode == 1

    conflict("feature")
    main, errors = open_session()
    assert main.conflict_state()["operation"] == "merge"
    git("merge", "--abort")
    conflict("dev")
    before = file.read_bytes()
    main.abort_merge()
    _wait(qtbot, main)
    assert errors and main.conflict_state()["source_oid"] == git("rev-parse", "dev")
    assert file.read_bytes() == before and git("ls-files", "-u")
    main.continue_operation()
    _wait(qtbot, main)
    assert "Resolve all" in errors[-1] and main.remote.can_resume
    git("merge", "--abort")
    main.continue_operation()
    _wait(qtbot, main)
    assert not main.conflict_state() and main.remote.can_write


@pytest.mark.parametrize("auto", [False, True])
@pytest.mark.parametrize("operation", ["revert", "cherry-pick"])
def test_pick_and_revert_conflict_modes(ssh_diverged, open_session, qtbot, operation, auto):
    file, git = ssh_diverged
    before = git("rev-parse", "HEAD")
    feature = git("rev-parse", "feature")
    main, errors = open_session()
    if operation == "revert":
        (main.revert_commit if auto else main.revert)(feature)
    else:
        (main.cherry_pick_commit if auto else main.cherry_pick)(feature)
    _wait(qtbot, main)
    state = main.conflict_state()
    assert state and state["operation"] == operation and state["auto_commit"] == auto, errors
    main.resolve_conflict(file.name, "manual\n")
    _wait(qtbot, main)
    assert not errors and main.remote.can_write, errors
    assert file.read_bytes() == b"manual\n"
    after = git("rev-parse", "HEAD")
    assert (after != before) == auto and bool(git("diff", "--cached", "--name-only")) != auto
    main.undo()
    _wait(qtbot, main)
    assert main.command_processor().can_redo and before == git("rev-parse", "HEAD"), errors
    main.redo()
    _wait(qtbot, main)
    assert git("show", ":story.txt") == "manual" and git("rev-parse", "HEAD") == after, errors


def test_rebase_continues_across_two_stops(ssh_diverged, open_session, qtbot):
    file, git = ssh_diverged
    file.write_bytes(b"main again\n")
    git("commit", "-qam", "second")
    tip = git("rev-parse", "HEAD")
    main, errors = open_session()
    main.rebase_branch("feature")
    _wait(qtbot, main)
    first = main.conflict_state()
    assert first and first["operation"] == "rebase", errors
    main.resolve_conflict(file.name, "first result\n")
    _wait(qtbot, main)
    next_step = main.conflict_state()
    assert next_step and first["identity"] != next_step["identity"], errors
    assert main.remote.can_resume and not main.command_processor().can_undo
    main.resolve_conflict(file.name, "second result\n")
    _wait(qtbot, main)
    assert not errors and main.remote.can_write, (
        errors, main.conflict_state(), git("status"), main.remote.snapshot.operation,
    )
    assert git("rev-parse", "HEAD~2") == git("rev-parse", "feature")
    main.undo()
    _wait(qtbot, main)
    assert main.remote.snapshot.head == (tip, "main") and not errors


def test_remote_squash_excludes_pending_index_and_drop_checks_dirt(ssh_diverged):
    file, git = ssh_diverged
    file.write_bytes(b"main second\n")
    git("commit", "-qam", "second")
    before = git("rev-parse", "HEAD")
    extra = file.parent / "extra"
    extra.write_bytes(b"pending\n")
    git("add", extra.name)
    with RemoteRepositoryManager(LocalTransport(file.parent)) as repo:
        repo.open()
        processor = CommandProcessor()
        with pytest.raises(DirtyWorkTreeError):
            processor.execute(DropCommitCommand(repo, before))
        processor.execute(SquashCommitsCommand(
            repo, [before[:12], git("rev-parse", "HEAD~1")[:12]], "joined",
        ))
        assert git("ls-tree", "--name-only", "HEAD") == file.name
        assert git("diff", "--cached", "--name-only") == extra.name
        assert processor.undo() and repo.head_info()[0] == before
        assert git("diff", "--cached", "--name-only") == extra.name
        assert processor.redo() and git("log", "-1", "--format=%s") == "joined"

"""Local picks replay exact index entries and only the recorded branch movement."""
from contextlib import contextmanager
from pathlib import Path

import pygit2
import pytest
from src.core.exceptions import GitError
from src.core.operations import commit_changes, reset
from src.viewmodels.commands import (
    CherryPickCommand,
    CommandProcessor,
    CommitCommand,
    RevertCommand,
)
from src.viewmodels.main_viewmodel import MainViewModel


def _stage(manager, name, data):
    path = Path(manager.path) / name
    path.write_bytes(data)
    index = manager.repo.index
    index.read(force=True)
    index.add(name)
    index.write()
    return path


@pytest.fixture(params=["stage", "commit", "revert"])
def pick(committed_repo, request, qapp):
    repo = committed_repo
    original = repo.head_commit.sha
    _stage(repo, "added", b"feature\n")
    target = commit_changes(repo, "add a file").sha
    if request.param == "revert":
        command = RevertCommand(repo, target)
    else:
        reset(repo, original, "hard")
        command = CherryPickCommand(repo, target, auto_commit=request.param == "commit")
    history = CommandProcessor(max_undo=10)
    before = repo.head_info(), repo.repo.index.write_tree()
    history.execute(command)
    return repo, history, command, before


def test_round_trip_and_follow_up_commit(pick):
    repo, history, _, before = pick
    after = repo.head_info(), repo.repo.index.write_tree()
    assert after != before
    assert repo.repo.state() == pygit2.GIT_REPOSITORY_STATE_NONE
    assert history.undo()
    assert (repo.head_info(), repo.repo.index.write_tree()) == before
    assert history.redo()
    assert (repo.head_info(), repo.repo.index.write_tree()) == after
    _stage(repo, "later", b"new work")
    history.execute(CommitCommand(repo, "follow-up"))
    assert repo.head_commit.message.strip() == "follow-up"


@pytest.mark.parametrize("external_commit", [False, True])
def test_undo_rejects_another_branch_even_at_same_oid(pick, external_commit):
    repo, history, command, _ = pick
    if external_commit:
        _stage(repo, "outside", b"external commit")
        commit_changes(repo, "outside")
    native = repo.repo
    native.create_branch("other", native.head.peel())
    native.set_head("refs/heads/other")
    scratch = _stage(repo, "scratch", b"staged")
    scratch.write_bytes(b"unstaged")
    current = repo.head_info(), native.index.write_tree()
    assert not history.undo()
    assert history.peek_undo_command() is command
    assert (repo.head_info(), native.index.write_tree()) == current
    assert scratch.read_bytes() == b"unstaged"


@pytest.mark.parametrize("redo", [False, True])
def test_external_staging_of_affected_path_rejects_replay(pick, redo):
    repo, history, command, _ = pick
    if redo:
        assert history.undo()
    path = _stage(repo, "added", b"another staged version")
    path.write_bytes(b"working copy")
    current = repo.head_info(), repo.repo.index.write_tree()
    if redo:
        assert not history.redo()
        assert history.peek_redo_command() is command
    else:
        assert not history.undo()
        assert history.peek_undo_command() is command
    assert (repo.head_info(), repo.repo.index.write_tree()) == current
    assert path.read_bytes() == b"working copy"


def test_replay_preserves_unrelated_staging_and_later_worktree_edits(pick):
    repo, history, _, _ = pick
    scratch = _stage(repo, "scratch", b"staged")
    scratch.write_bytes(b"unstaged")
    affected = Path(repo.path) / "added"
    affected.write_bytes(b"later edit")
    for action in (history.undo, history.redo):
        assert action()
        assert repo.repo[repo.repo.index["scratch"].id].data == b"staged"
        assert scratch.read_bytes() == b"unstaged"
        assert affected.read_bytes() == b"later edit"


def test_unrelated_operation_is_never_cleared(committed_repo):
    repo = committed_repo
    current = repo.head_commit.sha
    marker = Path(repo.repo.path) / "CHERRY_PICK_HEAD"
    marker.write_text(current)
    with pytest.raises(GitError):
        RevertCommand(repo, current).execute()
    assert marker.read_text() == current
    assert repo.head_commit.sha == current


@pytest.mark.parametrize("inverse", [False, True])
@pytest.mark.parametrize("ignored", [False, True])
def test_pick_preserves_an_untracked_destination(committed_repo, inverse, ignored):
    repo = committed_repo
    original = repo.head_commit.sha
    file = _stage(repo, "added", b"feature")
    target = commit_changes(repo, "add a file").sha
    if inverse:
        file.unlink()
        command = RevertCommand(repo, commit_changes(repo, "remove a file").sha)
    else:
        reset(repo, original, "hard")
        command = CherryPickCommand(repo, target)
    if ignored:
        (Path(repo.path) / ".gitignore").write_bytes(b"added\n")
    file.write_bytes(b"private local data")
    previous = repo.head_info(), repo.repo.index.write_tree()
    with pytest.raises(GitError, match="added"):
        command.execute()
    assert file.read_bytes() == b"private local data"
    assert (repo.head_info(), repo.repo.index.write_tree()) == previous
    assert repo.repo.state() == pygit2.GIT_REPOSITORY_STATE_NONE


def _conflict(repo, tmp_path, inverse):
    base = repo.head_commit.sha
    _stage(repo, "hello.txt", b"feature\n")
    target = commit_changes(repo, "target").sha
    if not inverse:
        reset(repo, base, "hard")
    _stage(repo, "hello.txt", b"ours\n")
    commit_changes(repo, "ours")
    vm = MainViewModel(config_path=tmp_path / "settings.json")
    vm.set_repository(repo)
    if inverse:
        vm.revert(target)
    else:
        vm.cherry_pick(target)
    assert vm.conflict_state()["conflicting_paths"] == ["hello.txt"]
    assert not vm.command_processor().can_undo
    return vm


@pytest.mark.parametrize("inverse", [False, True])
@pytest.mark.parametrize("external", [False, True])
def test_resolved_pick_is_ready_for_commit_and_replays_its_resolution(
    committed_repo, tmp_path, qapp, inverse, external,
):
    repo = committed_repo
    vm = _conflict(repo, tmp_path, inverse)
    history = vm.command_processor()
    errors = []
    vm.error_occurred.connect(errors.append)
    if external:
        _stage(repo, "hello.txt", b"resolved\n")
        vm.continue_operation()
    else:
        vm.resolve_conflict("hello.txt", "resolved\n")
    assert not errors
    assert vm.conflict_state() is None
    assert repo.repo.state() == pygit2.GIT_REPOSITORY_STATE_NONE
    assert history.undo()
    assert repo.repo[repo.repo.index["hello.txt"].id].data == b"ours\n"
    assert history.redo()
    assert repo.repo[repo.repo.index["hello.txt"].id].data == b"resolved\n"
    history.execute(CommitCommand(repo, "resolved"))
    assert repo.head_commit.message.strip() == "resolved"


@pytest.mark.parametrize("external", [False, True])
def test_replaced_operation_is_not_finished(committed_repo, tmp_path, qapp, external):
    repo = committed_repo
    vm = _conflict(repo, tmp_path, inverse=False)
    if external:
        _stage(repo, "hello.txt", b"resolved\n")
    path = Path(repo.path) / "hello.txt"
    initial = path.read_bytes()
    marker = Path(repo.repo.path) / "CHERRY_PICK_HEAD"
    replacement = repo.head_commit.sha
    marker.write_text(replacement)
    errors = []
    vm.error_occurred.connect(errors.append)
    if external:
        vm.continue_operation()
    else:
        vm.resolve_conflict("hello.txt", "wrong operation\n")
    assert path.read_bytes() == initial
    assert errors and vm.conflict_state() is not None
    assert marker.read_text() == replacement
    assert not vm.command_processor().can_undo


def test_locked_index_is_kept_until_retry(pick):
    repo, history, command, _ = pick
    lock = Path(repo.repo.path) / "index.lock"
    lock.write_bytes(b"external lock")
    current = repo.head_info(), repo.repo.index.write_tree()
    assert not history.undo()
    assert history.peek_undo_command() is command
    assert (repo.head_info(), repo.repo.index.write_tree()) == current
    assert lock.read_bytes() == b"external lock"
    lock.unlink()
    assert history.undo()


def test_failed_ref_publication_restores_the_original_index(committed_repo, monkeypatch):
    from src.core import pick

    @contextmanager
    def failed(*args, **kwargs):
        yield
        raise GitError("reference transaction failed")

    repo = committed_repo
    original = repo.head_commit.sha
    _stage(repo, "added", b"feature")
    target = commit_changes(repo, "target").sha
    reset(repo, original, "hard")
    history = CommandProcessor(max_undo=10)
    history.execute(CherryPickCommand(repo, target, auto_commit=True))
    result = repo.head_info()
    index = Path(repo.repo.path) / "index"
    saved = index.read_bytes()
    monkeypatch.setattr(pick, "prepared_head_update", failed)
    assert not history.undo()
    assert history.can_undo and not history.can_redo
    assert repo.head_info() == result and index.read_bytes() == saved


def test_async_pick_conflict_resolution_and_replay(committed_repo, tmp_path, qtbot):
    repo = committed_repo
    base = repo.head_commit.sha
    _stage(repo, "hello.txt", b"feature\n")
    target = commit_changes(repo, "target").sha
    reset(repo, base, "hard")
    _stage(repo, "hello.txt", b"ours\n")
    commit_changes(repo, "ours")
    vm = MainViewModel(
        config_path=tmp_path / "settings.json", auto_fetch_enabled=False, async_enabled=True,
    )
    errors = []
    vm.error_occurred.connect(errors.append)
    vm.set_repository(repo)
    try:
        vm.cherry_pick_commit(target)
        assert vm.is_busy()
        qtbot.waitUntil(lambda: not vm.is_busy())
        assert vm.conflict_state()["operation"] == "cherry-pick"
        vm.resolve_conflict("hello.txt", "resolved\n")
        qtbot.waitUntil(lambda: not vm.is_busy())
        assert not errors and vm.conflict_state() is None
        assert vm.command_processor().can_undo
        for action, expected in ((vm.undo, b"ours\n"), (vm.redo, b"resolved\n")):
            action()
            assert vm.is_busy()
            qtbot.waitUntil(lambda: not vm.is_busy())
            assert not errors
            assert repo.repo[repo.repo.index["hello.txt"].id].data == expected
    finally:
        vm.stop_worktree_refresh()
        qtbot.waitUntil(lambda: not vm.session_workers_running(), timeout=10000)
        vm.set_repository(None)

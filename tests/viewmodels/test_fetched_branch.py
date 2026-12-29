"""A remote checkout may discard only the tracked versions explicitly confirmed."""
from pathlib import Path
from threading import get_ident

import pygit2
import pytest
from src.core.exceptions import GitError
from src.viewmodels import commands
from src.viewmodels.commands import CommandProcessor, FetchAndCheckoutCommand
from src.viewmodels.main_viewmodel import MainViewModel


@pytest.fixture
def checkout(committed_repo, tmp_path, qapp):
    repo = committed_repo.repo
    origin = pygit2.init_repository(str(tmp_path / "origin.git"), bare=True)
    remote = repo.remotes.create("origin", origin.path)
    head = repo.head.peel()
    tree = repo.TreeBuilder(head.tree)
    tree.insert("hello.txt", repo.create_blob(b"published\n"), pygit2.GIT_FILEMODE_BLOB)
    tip = repo.create_commit(
        "refs/heads/feature", head.author, head.author, "publish", tree.write(), [head.id],
    )
    remote.push(["refs/heads/feature", "refs/heads/main"])
    repo.lookup_branch("feature").set_target(head.id)
    repo.lookup_branch("feature").upstream = repo.branches.remote["origin/main"]
    try:
        yield committed_repo, Path(repo.workdir) / "hello.txt", tip
    finally:
        origin.free()


def _edit(repo, path, staged=b"staged\n", working=b"working\n"):
    path.write_bytes(staged)
    repo.index.add(path.name)
    repo.index.write()
    path.write_bytes(working)


def _state(repo, path):
    branch = repo.lookup_branch("feature")
    repo.index.read(force=True)
    return (
        repo.head.name, repo.head.target, branch.target, branch.upstream.shorthand,
        repo[repo.index[path.name].id].data, path.read_bytes(),
    )


@pytest.mark.parametrize("force", [True, False])
def test_occupied_target_does_not_change_either_checkout(checkout, tmp_path, force):
    manager, path, _ = checkout
    repo = manager.repo
    linked = tmp_path / "linked"
    worktree = repo.add_worktree("linked", str(linked), repo.lookup_branch("feature"))
    sibling = pygit2.Repository(worktree.path)
    try:
        before = _state(repo, path)
        history = CommandProcessor()
        with pytest.raises(GitError, match="another worktree"):
            history.execute(FetchAndCheckoutCommand(manager, "origin/feature", force=force))
        assert _state(repo, path) == before
        assert not repo.status() and not sibling.status()
        assert not history.can_undo
    finally:
        sibling.free()


@pytest.mark.parametrize("stale", ["file", "index", "head", "target", "upstream"])
def test_reset_rechecks_selection_after_fetch(checkout, monkeypatch, stale):
    manager, path, _ = checkout
    repo = manager.repo
    _edit(repo, path)
    fetch = commands.fetch
    expected = []

    def external(*args, **kwargs):
        fetch(*args, **kwargs)
        if stale == "file":
            path.write_bytes(b"altered\n")
        elif stale == "index":
            _edit(repo, path, staged=b"second\n")
        elif stale == "head":
            repo.set_head(repo.head.target)
        elif stale == "target":
            repo.lookup_branch("feature").set_target(repo.head.peel().parent_ids[0])
        else:
            repo.lookup_branch("feature").upstream = repo.branches.remote["origin/feature"]
        expected.append(_state(repo, path))

    monkeypatch.setattr(commands, "fetch", external)
    history = CommandProcessor()
    with pytest.raises(GitError, match="changed"):
        history.execute(FetchAndCheckoutCommand(manager, "origin/feature", force=True))
    assert _state(repo, path) == expected[0]
    assert not history.can_undo


def test_reset_approval_is_used_once_and_redo_requires_clean_state(checkout):
    manager, path, published = checkout
    repo = manager.repo
    before = _state(repo, path)
    _edit(repo, path)
    history = CommandProcessor()
    history.execute(FetchAndCheckoutCommand(manager, "origin/feature", force=True))
    assert repo.head.target == published
    assert path.read_bytes() == b"published\n"
    assert history.undo()
    assert _state(repo, path) == before
    _edit(repo, path)
    edited = _state(repo, path)
    assert not history.redo()
    assert history.can_redo and _state(repo, path) == edited
    repo.checkout_head(strategy=pygit2.GIT_CHECKOUT_FORCE)
    assert history.redo()
    assert repo.head.target == published and not repo.status()


@pytest.mark.parametrize("dirty", [True, False])
def test_late_checkout_failure_restores_tip_upstream_files_and_index(checkout, monkeypatch, dirty):
    manager, path, _ = checkout
    repo = manager.repo
    if dirty:
        _edit(repo, path)
    before = _state(repo, path)
    set_head = repo.set_head

    def fail(ref):
        if ref == "refs/heads/feature":
            raise pygit2.GitError("late failure")
        set_head(ref)

    monkeypatch.setattr(repo, "set_head", fail)
    history = CommandProcessor()
    with pytest.raises(GitError, match="late failure"):
        history.execute(FetchAndCheckoutCommand(manager, "origin/feature", force=True))
    assert _state(repo, path) == before
    assert not history.can_undo


def test_late_checkout_failure_preserves_a_concurrent_save(checkout, monkeypatch):
    manager, path, _ = checkout
    repo = manager.repo
    before = _state(repo, path)
    set_head = repo.set_head

    def fail(ref):
        if ref == "refs/heads/feature":
            path.write_bytes(b"external save\n")
            raise pygit2.GitError("late failure")
        set_head(ref)

    monkeypatch.setattr(repo, "set_head", fail)
    with pytest.raises(GitError, match="late failure"):
        CommandProcessor().execute(FetchAndCheckoutCommand(manager, "origin/feature"))
    assert _state(repo, path) == (*before[:-1], b"external save\n")


def test_merge_undo_checks_original_branch_before_moving_target(checkout, tmp_path):
    manager, path, tip = checkout
    repo = manager.repo
    history = CommandProcessor()
    command = commands.MergeCommand(manager, str(tip), target="feature")
    history.execute(command)
    assert repo.head.shorthand == "feature" and repo.head.target == tip
    repo.add_worktree("linked", str(tmp_path / "other"), repo.lookup_branch("main"))
    assert not history.undo()
    assert history.peek_undo_command() is command
    assert repo.head.shorthand == "feature" and repo.head.target == tip
    assert path.read_bytes() == b"published\n" and not repo.status()


def test_reset_undo_refuses_occupied_original_branch(checkout, tmp_path):
    manager, path, _ = checkout
    repo = manager.repo
    history = CommandProcessor()
    history.execute(FetchAndCheckoutCommand(manager, "origin/feature", force=True))
    repo.add_worktree("linked", str(tmp_path / "linked"), repo.lookup_branch("main"))
    before = _state(repo, path)
    assert not history.undo()
    assert history.can_undo and _state(repo, path) == before


@pytest.mark.parametrize("force", [True, False])
def test_target_becoming_occupied_during_fetch_is_rechecked(checkout, tmp_path, monkeypatch, force):
    manager, path, _ = checkout
    repo = manager.repo
    before = _state(repo, path)
    fetch = commands.fetch

    def occupy(*args, **kwargs):
        fetch(*args, **kwargs)
        repo.add_worktree("linked", str(tmp_path / "linked"), repo.lookup_branch("feature"))

    monkeypatch.setattr(commands, "fetch", occupy)
    with pytest.raises(GitError, match="another worktree"):
        CommandProcessor().execute(FetchAndCheckoutCommand(manager, "origin/feature", force=force))
    assert _state(repo, path) == before


def test_undo_checks_its_branch_settings_and_retains_history(checkout):
    manager, path, _ = checkout
    repo = manager.repo
    history = CommandProcessor()
    history.execute(FetchAndCheckoutCommand(manager, "origin/feature", force=True))
    repo.lookup_branch("feature").upstream = repo.branches.remote["origin/main"]
    before = _state(repo, path)
    assert not history.undo()
    assert history.can_undo and _state(repo, path) == before


def test_reset_review_precedes_confirmation_off_gui(checkout, qtbot, tmp_path, monkeypatch):
    from src.viewmodels import session_branches

    manager, path, _ = checkout
    repo = manager.repo
    _edit(repo, path)
    original = session_branches.review_checkout
    threads = []

    def observe(*args, **kwargs):
        threads.append(get_ident())
        return original(*args, **kwargs)

    monkeypatch.setattr(session_branches, "review_checkout", observe)
    vm = MainViewModel(async_enabled=True, config_path=tmp_path / "config.json")
    vm.set_repository(manager)
    vm.stop_worktree_refresh()
    errors = []
    vm.error_occurred.connect(errors.append)
    with qtbot.waitSignal(vm.reset_review_ready, timeout=5000) as completed:
        vm.request_remote_reset("origin/feature")
    path.write_bytes(b"edited in the dialog\n")
    before = _state(repo, path)
    vm.confirm_remote_reset(*completed.args)
    qtbot.waitUntil(lambda: not vm.session_workers_running(), timeout=10000)
    assert threads and get_ident() not in threads
    assert errors and _state(repo, path) == before
    assert not vm.command_processor().can_undo
    vm.dispose_session()


def test_remote_merge_uses_fetched_parent_even_when_local_diverged(checkout, qtbot, tmp_path):
    manager, path, published = checkout
    repo = manager.repo
    head = repo.head.peel()
    local = repo.create_commit(
        "refs/heads/feature", head.author, head.author, "local", head.tree.id, [head.id],
    )
    vm = MainViewModel(async_enabled=True, config_path=tmp_path / "config.json")
    vm.set_repository(manager)
    vm.stop_worktree_refresh()
    vm.merge_remote_branch("origin/feature", "main")
    qtbot.waitUntil(lambda: not vm.session_workers_running(), timeout=10000)
    merged = repo.head.peel()
    assert merged.parent_ids == [head.id, published]
    assert repo.lookup_branch("feature").target == local
    assert path.read_bytes() == b"published\n"
    vm.undo()
    qtbot.waitUntil(lambda: not vm.session_workers_running())
    assert repo.head.target == head.id and not vm.command_processor().can_undo
    repo.lookup_reference("refs/remotes/origin/feature").set_target(local)
    vm.redo()
    qtbot.waitUntil(lambda: not vm.session_workers_running())
    assert repo.head.target == merged.id and repo.head.peel().parent_ids[1] == published
    vm.dispose_session()


def test_ambiguous_remote_name_does_not_fetch(checkout, monkeypatch):
    manager, _, _ = checkout
    remotes = manager.repo.remotes
    remotes.create("origin/team", remotes["origin"].url)
    monkeypatch.setattr(commands, "fetch", lambda *a, **k: pytest.fail("Ambiguous fetch"))
    command = commands.MergeFetchedBranchCommand(
        manager, "origin/team/feature", "main", ssh_key_path=None,
    )
    with pytest.raises(GitError, match="unambiguously"):
        CommandProcessor().execute(command)


@pytest.mark.parametrize("race", ["target", "tracking", "head"])
def test_remote_merge_refuses_ambiguous_source_or_changed_target(checkout, monkeypatch, race):
    manager, path, _ = checkout
    repo = manager.repo
    initial = repo.head.target
    repo.create_branch("topic", repo.head.peel())
    fetch = commands.fetch

    def concurrent(*args, **kwargs):
        fetch(*args, **kwargs)
        if race == "target":
            repo.lookup_branch("topic").set_target(repo.head.peel().parent_ids[0])
        elif race == "tracking":
            repo.lookup_reference("refs/remotes/origin/feature").set_target(initial)
        else:
            repo.set_head("refs/heads/topic")

    monkeypatch.setattr(commands, "fetch", concurrent)
    command = commands.MergeFetchedBranchCommand(
        manager, "origin/feature", "topic", ssh_key_path=None,
    )
    with pytest.raises(GitError):
        CommandProcessor().execute(command)
    assert repo.head.target == initial and not repo.status()
    assert repo.head.shorthand == ("topic" if race == "head" else "main")


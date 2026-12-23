"""F13 catalog, navigation and command dispatch on real, isolated submodules."""
from pathlib import Path
from threading import Event, get_ident

import pytest
from src.core import submodule_operations
from src.core.repository import RepositoryManager
from src.viewmodels import submodule_viewmodel
from src.viewmodels.main_viewmodel import MainViewModel
from src.viewmodels.revision_compare_viewmodel import RevisionCompareViewModel
from src.viewmodels.submodule_commands import InitSubmoduleCommand, UpdateSubmoduleCommand


@pytest.fixture
def session(qtbot, tmp_path, submodule_history, monkeypatch, request):
    root, git, bare, first, second = submodule_history
    monkeypatch.setattr(submodule_operations, "_ALLOW_FILE_TRANSPORT", True)
    main = MainViewModel(
        config_path=tmp_path / "cfg.json", async_enabled=getattr(request, "param", False),
        auto_fetch_enabled=False,
    )
    errors = []
    main.error_occurred.connect(errors.append)
    repo = RepositoryManager(str(root))
    main.set_repository(repo)
    main.stop_worktree_refresh()
    main.submodules.open()
    _idle(qtbot, main)
    assert len(main.submodules.items) == 1, errors
    yield main, git, root / "deps/lib", first, second, errors
    _idle(qtbot, main)
    main.set_repository(None)
    repo.close()


def _idle(qtbot, main):
    qtbot.waitUntil(
        lambda: not main.submodules.busy and not main._activity_count, timeout=45000,
    )


@pytest.mark.parametrize("submodule_history", ["sha1", "sha256"], indirect=True)
def test_pin_index_then_open_and_compare_without_parent_history(session, monkeypatch):
    main, git, child, first, second, errors = session
    vm = main.submodules
    history = main.command_processor()
    ran = []
    execute = history.execute

    def track(command):
        ran.append(command)
        execute(command)

    monkeypatch.setattr(history, "execute", track)
    assert vm.can_init and not vm.can_open and not vm.can_update
    original = git("rev-parse", "HEAD")
    assert vm.init_submodule(vm.selected), errors
    assert vm.can_update and not vm.can_init and not child.joinpath(".git").exists()
    assert vm.update_submodule(vm.selected), errors
    assert vm.can_open and not vm.can_update and not vm.can_compare
    assert vm.selected.detached and vm.selected.child_sha == first
    assert child.joinpath("lib.txt").read_text() == "one\n"
    assert git("rev-parse", "HEAD") == original and not git("status", "--porcelain")
    assert [type(command) for command in ran] == [InitSubmoduleCommand, UpdateSubmoduleCommand]
    assert all(command.is_noop for command in ran)
    assert not history.can_undo and not history.can_redo
    git("update-index", "--cacheinfo", "160000", second, "deps/lib")
    vm.refresh()
    item = vm.selected
    assert item.staged and vm.can_update and vm.can_compare
    assert vm.pairs[0] == ("HEAD → Index", first, second)
    compared, opened = [], []
    vm.compared.connect(lambda *args: compared.append(args))
    vm.opened.connect(opened.append)
    vm.compare_submodule(item, first, second)
    assert compared == [(item.child_path, first, second)]
    vm.open_submodule(item)
    assert Path(opened[0]) == child and not vm.is_open(item)
    vm.set_open_paths(opened)
    assert vm.is_open(item)
    assert vm.update_submodule(item), errors
    assert vm.selected.child_sha == second and not vm.can_update
    assert vm.selected.head_sha == first and vm.selected.index_sha == second
    assert git("rev-parse", "HEAD") == original and git("rev-parse", ":deps/lib") == second
    assert not errors


def test_dirty_and_replaced_review_cannot_mutate_checkout(session):
    main, git, child, first, second, errors = session
    vm = main.submodules
    stale = vm.selected
    vm.refresh()
    assert not vm.init_submodule(stale) and "selection" in errors.pop()
    assert vm.init_submodule(vm.selected)
    git("update-index", "--cacheinfo", "160000", second, "deps/lib")
    assert not vm.update_submodule(vm.selected)
    assert errors.pop() and not child.joinpath(".git").exists()
    assert vm.selected.index_sha == second and vm.can_update
    assert vm.update_submodule(vm.selected)
    git("update-index", "--cacheinfo", "160000", first, "deps/lib")
    vm.refresh()
    reviewed = vm.selected
    path = child / "lib.txt"
    path.write_bytes(b"private edits\n")
    assert not vm.update_submodule(reviewed)
    assert errors.pop() and vm.selected.dirty and vm.can_open and vm.can_compare
    assert not vm.can_update and not vm.update_submodule(vm.selected)
    assert path.read_bytes() == b"private edits\n"
    assert git("-C", str(child), "rev-parse", "HEAD") == second
    vm.open_submodule(reviewed)
    assert "selection" in errors.pop()
    assert not errors


@pytest.mark.parametrize("session", [True], indirect=True)
def test_worker_uses_new_handle_blocks_reentry_and_recovers(qtbot, session, monkeypatch):
    main, _, _, first, _, errors = session
    vm = main.submodules
    release = Event()
    calls = []
    init = submodule_operations.init_submodule

    def delayed(repo, item):
        calls.append((repo, get_ident()))
        assert release.wait(10)
        init(repo, item)

    monkeypatch.setattr(submodule_operations, "init_submodule", delayed)
    try:
        assert vm.init_submodule(vm.selected)
        qtbot.waitUntil(lambda: bool(calls))
        assert vm.busy and vm.mutating and main.is_busy()
        assert calls[0][0] is not main.repository_manager() and calls[0][1] != get_ident()
        assert not vm.init_submodule(vm.selected) and not vm.update_submodule(vm.selected)
        main.set_repository(None)
        assert main.repository_manager() and "progress" in errors.pop()
    finally:
        release.set()
    _idle(qtbot, main)
    assert len(calls) == 1 and not calls[0][0].is_open and vm.can_update, errors
    assert vm.update_submodule(vm.selected)
    _idle(qtbot, main)
    assert not vm.mutating and vm.selected.child_sha == first and not errors


@pytest.mark.parametrize("session", [True], indirect=True)
def test_late_catalog_cannot_populate_another_tab(qtbot, session, committed_repo, monkeypatch):
    main, _, _, _, _, errors = session
    vm = main.submodules
    started, release = Event(), Event()
    read = submodule_viewmodel.read_submodules
    parent = main.repository_manager()

    def delayed(repo):
        if repo.path == parent.path:
            started.set()
            assert release.wait(10)
        return read(repo)

    monkeypatch.setattr(submodule_viewmodel, "read_submodules", delayed)
    try:
        vm.refresh()
        qtbot.waitUntil(started.is_set)
        main.set_repository(committed_repo)
        main.stop_worktree_refresh()
        vm.open()
        _idle(qtbot, main)
        assert not vm.items and vm.selected is None
    finally:
        release.set()
    qtbot.waitUntil(lambda: not vm._loader._workers, timeout=10000)
    assert not vm.items and not vm.can_open and not errors
    main.set_repository(parent)
    main.stop_worktree_refresh()


def test_refuse_mutation_during_bisect(session):
    main, _, _, _, _, errors = session
    vm = main.submodules
    main.command_processor().set_bisect_active(True)
    assert vm.blocked_reason and not vm.can_init and not vm.init_submodule(vm.selected)
    main.command_processor().set_bisect_active(False)
    assert vm.can_init and not errors


def test_gitlink_history_pairs_follow_the_selected_occurrence(submodule_history):
    root, git, _, first, second = submodule_history
    commits = []
    for sha in (second, first):
        git("update-index", "--cacheinfo", "160000", sha, "deps/lib")
        git("commit", "-qm", "Pin " + sha)
        commits.insert(0, git("rev-parse", "HEAD"))

    comparison = RevisionCompareViewModel(async_enabled=False)
    comparison.set_repository(str(root))
    comparison.compare_series(commits, touched=True)
    assert comparison.selected_gitlink == ("deps/lib", second, first)
    comparison.select_occurrence(1)
    assert comparison.selected_gitlink == ("deps/lib", first, second)
    comparison.set_mode("summary")
    assert not comparison.files and not comparison.selected_gitlink and not comparison.error


def test_divergent_child_commits_can_have_identical_trees(submodule_history):
    _, git, bare, first, second = submodule_history
    tree = git("-C", str(bare), "rev-parse", second + "^{tree}")
    other = git("-C", str(bare), "-c", "user.name=Test", "-c", "user.email=t@example.org",
                "commit-tree", tree, "-p", first, "-m", "Другой коммит")
    comparison = RevisionCompareViewModel(async_enabled=False, submodule=True)
    comparison.set_repository(str(bare))
    comparison.select_first(other)
    comparison.compare_with(second)
    assert not comparison.files and not comparison.error
    assert set(comparison.commits) == {("A", other, "Другой коммит"), ("B", second, "two")}
    comparison.set_mode("base")
    assert comparison.base == first
    assert set(comparison.commits) == {("A", other, "Другой коммит"), ("B", second, "two")}
    assert "+two" in comparison.patch


@pytest.mark.parametrize("session", [True], indirect=True)
def test_sidebar_refresh_does_not_replace_an_inflight_comparison(qtbot, session):
    main, git, child, first, second, errors = session
    vm = main.submodules
    vm.close()
    git("-c", "protocol.file.allow=always", "submodule", "update", "--init", "--", "deps/lib")
    compared = []
    vm.compared.connect(lambda *args: compared.append(args))
    vm.compare_gitlink("deps/lib", first, second)
    vm.set_expanded(True)
    _idle(qtbot, main)
    assert len(compared) == 1 and Path(compared[0][0]) == child
    assert vm.items[0].child_sha == first and not errors

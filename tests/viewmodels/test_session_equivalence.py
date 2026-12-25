"""Run identical GitCommand workflows through both kinds of repository session."""
from __future__ import annotations

import pytest
from src.core.remote.target import SshTarget
from src.core.remote.transport import LocalTransport
from src.core.repository import RepositoryManager
from src.utils.config import save_config
from src.viewmodels.main_viewmodel import MainViewModel
from src.viewmodels.repo_tabs_viewmodel import RepoTab


@pytest.fixture
def open_session(repo_backend, qtbot, tmp_path, monkeypatch):
    """Only session setup varies. The tests use MainViewModel and verify Git on disk."""
    settings = tmp_path / "options.json"
    save_config(settings, {
        "auto_fetch_enabled": False, "use_default_git_credentials": False,
        "author_name": "Reviewer", "author_email": "review@example.org",
    })
    vm = MainViewModel(config_path=settings, async_enabled=True)
    errors = []
    vm.error_occurred.connect(errors.append)

    def wait():
        qtbot.waitUntil(lambda: not (vm.is_busy() or vm.remote.busy), timeout=60000)
        assert not errors

    def open_repo(root):
        if repo_backend == "remote":
            monkeypatch.setattr(
                "src.viewmodels.remote_repository_viewmodel.SshTransport",
                lambda *args, **kwargs: LocalTransport(root),
            )
            vm.remote.activate(RepoTab("~/project", SshTarget("example.invalid")))
            wait()
            assert vm.remote.can_write and vm.repository_manager() is None
        else:
            vm.set_repository(RepositoryManager(str(root)))
            vm.stop_worktree_refresh()
            wait()
            assert vm.remote.tab is None and vm.repository_manager().is_open
        return vm, wait

    yield open_repo
    vm.dispose_session()


def test_branch_checkout_undo_redo_and_detach(open_session, interactive_history):
    root, git = interactive_history
    tip, parent = git("rev-parse", "HEAD"), git("rev-parse", "HEAD~1")
    vm, wait = open_session(root)
    vm.create_branch("topic", parent)
    wait()
    vm.rename_branch("topic", "review")
    wait()
    assert git("branch", "--format=%(refname:short)") == "main\nreview"
    vm.checkout_branch("review")
    wait()
    assert git("branch", "--show-current") == "review"
    assert git("rev-parse", "HEAD") == parent and (root / "two").read_bytes() == b"prerequisite\n"
    vm.undo()
    wait()
    assert vm.command_processor().can_redo and git("rev-parse", "HEAD") == tip
    vm.redo()
    wait()
    assert git("branch", "--show-current") == "review"
    vm.checkout_commit(tip)
    wait()
    assert not git("branch", "--show-current") and git("rev-parse", "HEAD") == tip
    assert git("rev-parse", "review") == parent and not git("status", "--short")


def test_stash_pop_returns_exact_worktree(open_session, interactive_history):
    root, git = interactive_history
    tracked, note = root / "one", root / "stashed note.txt"
    tracked.write_bytes(b"pending\n")
    note.write_bytes(b"untracked\n")
    before = git("status", "--porcelain")
    vm, wait = open_session(root)
    vm.stash_push("review")
    wait()
    assert not git("status", "--porcelain") and not note.exists()
    assert tracked.read_bytes() == b"modify one\n"
    assert "review" in git("stash", "list")
    vm.stash_pop()
    wait()
    assert not git("stash", "list") and git("status", "--porcelain") == before
    assert tracked.read_bytes() == b"pending\n" and note.read_bytes() == b"untracked\n"


@pytest.mark.parametrize("finish", ["resolve", "abort"])
def test_conflicting_merge_preserves_both_tips(open_session, ssh_diverged, finish):
    file, git = ssh_diverged
    ours, theirs = git("rev-parse", "main"), git("rev-parse", "feature")
    vm, wait = open_session(file.parent)
    vm.merge_branch("feature")
    wait()
    state = vm.conflict_state()
    assert state["operation"] == "merge" and state["conflicting_paths"] == [file.name]
    assert len(git("ls-files", "-u").splitlines()) == 3
    if finish == "abort":
        vm.abort_merge()
        wait()
        assert git("rev-parse", "HEAD") == ours and file.read_bytes() == b"main side\n"
    else:
        vm.resolve_conflict_bytes(file.name, b"both sides\n")
        wait()
        if vm.conflict_state():
            vm.continue_operation()
            wait()
        assert git("log", "-1", "--format=%P") == f"{ours} {theirs}"
        assert file.read_bytes() == b"both sides\n"
    assert not vm.conflict_state() and not git("status", "--porcelain")
    assert git("branch", "--show-current") == "main"
    assert git("rev-parse", "feature") == theirs


def test_pull_review_cancel_then_fast_forward_and_push(open_session, ssh_upstream):
    root, git, bare = ssh_upstream
    start, incoming = git("rev-parse", "HEAD"), git("rev-parse", "main")
    vm, wait = open_session(root)
    previews = []
    vm.pull_preview_ready.connect(previews.append)
    target = vm.remote_targets()
    assert target.branch == "client" and target.fetch == "origin" and target.upstream == "main"
    vm.request_pull(target)
    wait()
    assert len(previews) == 1
    vm.cancel_pull(previews[0])
    assert git("rev-parse", "HEAD") == start and git("rev-parse", "origin/main") == incoming
    vm.request_pull(vm.remote_targets())
    wait()
    assert len(previews) == 2
    vm.apply_pull(previews[1], "ff-only")
    wait()
    assert git("rev-parse", "HEAD") == incoming
    assert (root / "two").read_bytes() == b"modify two\n"
    (root / "two").write_bytes(b"client change\n")
    vm.stage_file("two")
    wait()
    vm.commit_changes("Commit on client")
    wait()
    tip = git("rev-parse", "HEAD")
    assert tip != incoming and git("log", "-1", "--format=%an") == "Reviewer"
    vm.push_changes()
    wait()
    assert git("-C", str(bare), "rev-parse", "main") == tip
    assert git("-C", str(bare), "show", "main:two") == "client change"
    assert git("branch", "--show-current") == "client" and not git("status", "--short")

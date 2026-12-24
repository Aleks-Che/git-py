"""R7. Network work stays on the SSH tab's queue and targets its reviewed checkout."""
from __future__ import annotations

import threading

import pytest
from src.core.remote.target import SshTarget
from src.core.remote.transport import LocalTransport
from src.utils.config import save_config
from src.viewmodels.main_viewmodel import MainViewModel
from src.viewmodels.repo_tabs_viewmodel import RepoTab


@pytest.fixture
def session(ssh_upstream, tmp_path, qtbot, monkeypatch):
    root, _, _ = ssh_upstream
    calls = []

    class RecordingTransport(LocalTransport):
        def run_network(self, args, **kwargs):
            calls.append((args, kwargs["timeout"], threading.get_ident()))
            return super().run_network(args, **kwargs)

    monkeypatch.setattr(
        "src.viewmodels.remote_repository_viewmodel.SshTransport",
        lambda *args, **kwargs: RecordingTransport(root),
    )
    config = tmp_path / "settings.json"
    save_config(config, {"auto_fetch_enabled": False, "remote_op_timeout_s": 87})
    main = MainViewModel(config_path=config)
    errors = []
    main.error_occurred.connect(errors.append)

    def wait():
        qtbot.waitUntil(lambda: not (main.is_busy() or main.remote.busy), timeout=90000)

    main.remote.activate(RepoTab("~/repo", SshTarget("example.invalid")))
    wait()
    assert main.remote.snapshot and not errors
    yield main, wait, errors, calls
    wait()
    main.remote.deactivate()
    assert all(t == 87 and thread != threading.get_ident() for _, t, thread in calls)


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
def test_pull_preview_cancel_then_apply_once_and_offline_redo(ssh_upstream, session):
    _, git, bare = ssh_upstream
    main, wait, errors, calls = session
    progress, previews = [], []
    main.remote.network_progress.connect(progress.append)
    main.pull_preview_ready.connect(previews.append)
    before, after = git("rev-parse", "HEAD"), git("rev-parse", "main")
    targets = main.remote_targets()
    assert targets.upstream == "main" and targets.branch == "client"
    assert targets.push_refspec == "refs/heads/client:refs/heads/main"
    main.run_remote_action("pull", targets)
    assert main.is_busy() and main.active_remote_operation == "pull"
    wait()
    assert not errors and len(previews) == 1
    assert progress and progress[-1] == 100
    assert main.remote_commit_counts(main.remote_targets()) == (1, 0)
    main.cancel_pull(previews[0])
    assert git("rev-parse", "HEAD") == before and not main.command_processor().can_undo
    assert git("rev-parse", "origin/main") == after
    main.request_pull(main.remote_targets())
    wait()
    assert len(previews) == 2 and not errors
    main.apply_pull(previews[1], "ff-only")
    wait()
    assert git("rev-parse", "HEAD") == after and not errors
    assert main.remote_commit_counts(main.remote_targets()) == (0, 0)
    git("-C", str(bare), "update-ref", "refs/heads/main", before)
    main.undo()
    wait()
    assert git("rev-parse", "HEAD") == before
    main.redo()
    wait()
    assert git("rev-parse", "HEAD") == after and len(calls) == 2 and not errors
    main.apply_pull(previews[1], "merge")
    assert "expired" in errors[-1] and not main.is_busy()


def test_fetch_push_and_guard_while_busy(ssh_upstream, session):
    root, git, bare = ssh_upstream
    main, wait, errors, calls = session
    main.fetch_changes()
    main.push_changes()
    assert errors and main.remote.writing
    errors.clear()
    wait()
    assert len(calls) == 1 and not main.command_processor().can_undo
    main.pull_changes(strategy="ff-only")
    wait()
    assert not errors and git("rev-parse", "main") == git("rev-parse", "client")
    (root / "two").write_bytes(b"new local version\n")
    git("commit", "-qam", "new client change")
    main.remote.refresh()
    wait()
    assert main.remote_commit_counts(main.remote_targets()) == (0, 1)
    main.run_remote_action("push", main.remote_targets())
    wait()
    assert not errors and len(calls) == 3
    assert git("-C", str(bare), "rev-parse", "main") == git("rev-parse", "HEAD")
    assert main.remote_commit_counts(main.remote_targets()) == (0, 0)
    assert main.command_processor().peek_undo_command().name.startswith("pull")


@pytest.mark.parametrize("action", ["fetch", "push", "pull", "remove"])
def test_worker_rechecks_configuration_before_contacting_upstream(ssh_upstream, session, action):
    _, git, _ = ssh_upstream
    main, wait, errors, calls = session
    git("remote", "set-url", "origin", "https://user:topsecret@example.invalid/elsewhere")
    if action == "remove":
        main.remove_remote("origin")
    else:
        main.run_remote_action(action, main.remote_targets())
    wait()
    assert not calls and not main.command_processor().can_undo
    assert errors and "changed" in errors[-1] and "topsecret" not in str(errors)
    assert not main.remote.can_write and git("remote") == "origin"
    main.remote.refresh()
    wait()
    assert main.remote.can_write and "topsecret" not in repr(main.list_remotes())
    assert not main.remote.available_remotes()


def test_changed_upstream_after_fetch_rejects_apply(ssh_upstream, session):
    _, git, _ = ssh_upstream
    main, wait, errors, calls = session
    before = git("rev-parse", "HEAD")
    previews = []
    main.pull_preview_ready.connect(previews.append)
    main.request_pull(main.remote_targets())
    wait()
    assert previews and not errors
    git("remote", "set-url", "origin", "/srv/other.git")
    main.apply_pull(previews[0], "merge")
    wait()
    assert errors and "out of date" in errors[-1]
    assert len(calls) == 1 and git("rev-parse", "HEAD") == before


def test_manage_remotes_undo_and_refuse_changed_tracking(ssh_upstream, session):
    _, git, bare = ssh_upstream
    main, wait, errors, calls = session
    main.add_remote("mirror", bare.as_posix())
    wait()
    assert not errors and {r.name for r in main.list_remotes()} == {"origin", "mirror"}
    main.undo()
    wait()
    assert git("remote") == "origin"
    main.redo()
    wait()
    assert len(main.list_remotes()) == 2
    main.fetch_changes("origin")
    wait()
    main.remove_remote("origin")
    wait()
    assert git("remote") == "mirror" and not errors
    main.undo()
    wait()
    assert git("rev-parse", "--abbrev-ref", "@{u}") == "origin/main" and not errors
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    main.redo()
    wait()
    assert errors and main.command_processor().can_redo
    assert git("rev-parse", "origin/main") == git("rev-parse", "HEAD")
    assert len(calls) == 1


@pytest.mark.parametrize("strategy", ["merge", "rebase"])
def test_diverged_pull_resolution_undo_redo_is_offline(ssh_upstream, session, strategy):
    root, git, _ = ssh_upstream
    main, wait, errors, calls = session
    (root / "two").write_bytes(b"client change\n")
    git("commit", "-qam", "Client side")
    original = git("rev-parse", "HEAD")
    main.remote.refresh()
    wait()
    previews = []
    main.pull_preview_ready.connect(previews.append)
    main.request_pull(main.remote_targets())
    wait()
    assert not errors and len(previews) == 1
    preview = previews[0]
    assert (preview.ahead, preview.behind) == (1, 1) and not preview.rebase_error
    main.apply_pull(preview, strategy)
    wait()
    assert not errors and main.remote.can_resume
    assert main.conflict_state()["operation"] == strategy
    assert not main.command_processor().can_undo
    main.resolve_conflict("two", "combined changes\n")
    wait()
    assert main.remote.can_write and not errors
    merged = git("rev-parse", "HEAD")
    assert merged != original and git("branch", "--show-current") == "client"
    assert git("show", "HEAD:two") == "combined changes"
    main.undo()
    wait()
    assert git("rev-parse", "HEAD") == original
    main.redo()
    wait()
    assert not errors and git("rev-parse", "HEAD") == merged
    assert len(calls) == 1 and not git("status", "--short")


def test_first_publish_rechecks_head_after_dialog(ssh_upstream, session):
    _, git, bare = ssh_upstream
    main, wait, errors, calls = session
    git("checkout", "-qb", "publish-me")
    main.remote.refresh()
    wait()
    requests = []
    main.publication_requested.connect(requests.append)
    main.run_remote_action("push", main.remote_targets())
    assert len(requests) == 1 and not calls
    git("commit", "--allow-empty", "-m", "New unreviewed work")
    main.publish_branch(requests[0], "origin", "review", set_upstream=True)
    wait()
    assert errors and not calls and not git("-C", str(bare), "branch", "--list", "review")


def test_other_remote_uses_server_config_and_skips_local_auth(ssh_upstream, session, monkeypatch):
    _, git, bare = ssh_upstream
    main, wait, errors, calls = session
    monkeypatch.setattr(main, "_ssh_key_path", lambda: pytest.fail("Local SSH key lookup"))
    git("remote", "add", "fork", bare.as_posix())
    git("config", "branch.client.pushRemote", "fork")
    main.remote.refresh()
    wait()
    shown = main.remote_targets()
    assert shown.fetch == "origin" and shown.push_remote == "fork"
    main.run_remote_action("push", shown)
    wait()
    assert not errors and len(calls) == 1
    assert git("-C", str(bare), "rev-parse", "client") == git("rev-parse", "HEAD")
    assert git("-C", str(bare), "rev-parse", "main") != git("rev-parse", "HEAD")
    assert main.remote_commit_counts(main.remote_targets())[1] is None

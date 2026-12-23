"""First publication uses the normal guarded command and background worker."""
from __future__ import annotations

import threading

import pygit2
import pytest
from src.core import branch_publication as publication
from src.core.exceptions import GitError
from src.utils.config import save_config
from src.viewmodels.main_viewmodel import MainViewModel


@pytest.fixture
def publish_vm(committed_repo, tmp_path, qtbot):
    mirror = pygit2.init_repository(str(tmp_path / "mirror.git"), bare=True, initial_head="main")
    committed_repo.repo.remotes.create("mirror", mirror.path)
    config = tmp_path / "settings.json"
    save_config(config, {"auto_fetch_enabled": False})
    vm = MainViewModel(async_enabled=True, config_path=config)
    vm.set_repository(committed_repo)
    errors, requests, messages = [], [], []
    vm.error_occurred.connect(errors.append)
    vm.publication_requested.connect(requests.append)
    vm.branch_published.connect(messages.append)
    vm.run_remote_action("push", vm.remote_targets())
    assert len(requests) == 1
    yield vm, requests[0], mirror, errors, messages
    qtbot.waitUntil(lambda: not vm.is_busy(), timeout=10000)
    vm.close_repository()


def test_async_publication_reloads_ssh_and_timeout_without_undo(
    publish_vm, tmp_path, qtbot, monkeypatch,
):
    vm, request, mirror, errors, messages = publish_vm
    key = tmp_path / "selected key"
    key.write_text("test key", encoding="utf-8")
    save_config(tmp_path / "settings.json", {
        "ssh_private_key": str(key), "push_timeout_seconds": 3600,
    })
    busy, calls = [], []
    vm.busy_changed.connect(busy.append)
    git = publication._git

    def observe(*args, **kwargs):
        if "push" in args[1]:
            calls.append((threading.get_ident(), kwargs["timeout"], kwargs["env"]))
        return git(*args, **kwargs)

    monkeypatch.setattr(publication, "_git", observe)
    vm.publish_branch(request, "mirror", "team/topic", set_upstream=True)
    assert vm.is_busy()
    vm.publish_branch(request, "mirror", "duplicate")
    qtbot.waitUntil(lambda: not vm.is_busy(), timeout=10000)
    assert len(calls) == 1 and calls[0][0] != threading.get_ident()
    assert calls[0][1] == 3600 and key.as_posix() in calls[0][2]["GIT_SSH_COMMAND"]
    assert len(errors) == 1 and "in progress" in errors[0]
    assert busy == [True, False]
    assert len(messages) == 1 and "Upstream set" in messages[0]
    assert not vm.command_processor().can_undo
    assert mirror.lookup_branch("team/topic") and not mirror.lookup_branch("duplicate")
    assert vm.remote_targets().upstream == "team/topic"


def test_rebinding_same_path_invalidates_dialog(publish_vm, committed_repo):
    vm, request, mirror, errors, _ = publish_vm
    vm.set_repository(committed_repo)
    vm.publish_branch(request, "mirror", "team/topic")
    assert errors and "Repository changed" in errors[-1]
    assert not vm.is_busy()
    assert not mirror.listall_references()


def test_partial_success_refreshes_the_new_ref_and_reports_tracking_failure(
    publish_vm, monkeypatch, qtbot,
):
    vm, request, mirror, errors, messages = publish_vm

    def deny_config(*args):
        raise GitError("config locked")

    monkeypatch.setattr(publication, "_set_upstream", deny_config)
    vm.publish_branch(request, "mirror", "team/topic", set_upstream=True)
    qtbot.waitUntil(lambda: not vm.is_busy(), timeout=10000)
    assert len(errors) == 1 and "Published mirror/team/topic" in errors[-1]
    assert "upstream" in errors[-1]
    assert not messages and not vm.remote_targets().upstream
    assert mirror.lookup_branch("team/topic")
    assert "mirror/team/topic" in {
        b.name for b in vm.branch_panel_view_model().remote_branches()
    }


def test_unknown_push_outcome_is_not_reported_as_success(publish_vm, monkeypatch, qtbot):
    vm, request, _, errors, messages = publish_vm
    git = publication._git

    def timeout(*args, **kwargs):
        if "push" in args[1]:
            raise GitError("timed out contacting https://user:secret@example.invalid")
        return git(*args, **kwargs)

    monkeypatch.setattr(publication, "_git", timeout)
    vm.publish_branch(request, "mirror", "team/topic", set_upstream=True)
    qtbot.waitUntil(lambda: not vm.is_busy(), timeout=10000)
    assert not messages and not vm.remote_targets().upstream
    assert len(errors) == 1 and "timed out" in errors[-1]
    assert "secret" not in errors[-1]

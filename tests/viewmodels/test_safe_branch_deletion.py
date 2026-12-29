"""A failed local deletion must never be followed by a server-side deletion."""

import pygit2
import pytest
from src.core.exceptions import GitError
from src.viewmodels import commands
from src.viewmodels.main_viewmodel import MainViewModel


@pytest.fixture
def tracked(qapp, committed_repo, tmp_path):
    repo = committed_repo.repo
    topic = repo.create_branch("topic", repo.head.peel())
    servers = []
    for name in ("origin", "mirror"):
        server = pygit2.init_repository(str(tmp_path / name), bare=True, initial_head="main")
        servers.append(server)
        remote = repo.remotes.create(name, server.path)
        remote.push([f"{topic.name}:refs/heads/team/topic"])
        remote.fetch()
    topic.upstream = repo.branches.remote["mirror/team/topic"]
    vm = MainViewModel()
    vm.set_repository(committed_repo)
    errors = []
    vm.error_occurred.connect(errors.append)
    return vm, errors, repo, *servers


def test_local_failure_or_missing_remote_stops_before_push(tracked, monkeypatch):
    vm, errors, repo, _, _ = tracked
    pushes = []
    monkeypatch.setattr(commands, "delete_remote_branch", lambda *a: pushes.append(a))

    def reject(*args, **kwargs):
        raise GitError("local deletion failed")

    vm.delete_local_and_remote_branch("main", "mirror/team/topic")
    assert "current branch" in errors[-1]
    vm.delete_local_and_remote_branch("topic", "unknown/topic")
    assert "Unknown branch" in errors[-1]
    monkeypatch.setattr(commands, "delete_branch", reject)
    vm.delete_local_and_remote_branch("topic", "mirror/team/topic")
    assert "local deletion failed" in errors[-1]
    assert repo.lookup_branch("topic") and not pushes


def test_switch_after_local_step_stops_execution(tracked, monkeypatch):
    vm, errors, _, _, mirror = tracked
    monkeypatch.setattr(vm, "_refresh_all_views", vm.close_repository)
    vm.delete_local_and_remote_branch("topic", "mirror/team/topic")
    assert "No deletion request" in errors[-1]
    assert "Undo" not in errors[-1]
    assert mirror.lookup_branch("team/topic")


@pytest.mark.parametrize("asynchronous", [False, True])
def test_server_denial_preserves_remote_and_local_undo(tracked, qtbot, asynchronous):
    vm, errors, repo, origin, mirror = tracked
    vm._async_enabled = asynchronous
    mirror.config["receive.denyDeletes"] = True
    repo.config["branch.topic.pushRemote"] = "origin"
    repo.config["branch.topic.rebase"] = True
    old_tip = repo.lookup_branch("topic").target
    vm.delete_local_and_remote_branch("topic", "mirror/team/topic")
    qtbot.waitUntil(lambda: not vm.is_busy())
    assert repo.lookup_branch("topic") is None
    assert origin.lookup_branch("team/topic")
    assert mirror.lookup_branch("team/topic")
    assert len(errors) == 1
    assert "refs/heads/topic" in errors[0] and "mirror/team/topic" in errors[0]
    assert "Undo" in errors[0] and str(old_tip) in errors[0]
    vm.undo()
    qtbot.waitUntil(lambda: not vm.is_busy())
    assert repo.lookup_branch("topic").target == old_tip
    assert repo.lookup_branch("topic").upstream.shorthand == "mirror/team/topic"
    assert repo.config["branch.topic.pushRemote"] == "origin"
    assert repo.config.get_bool("branch.topic.rebase")


@pytest.mark.parametrize("change", ["tracking", "pushurl", "refspec"])
def test_mismatched_destination_stops_both_deletions(tracked, change):
    vm, errors, repo, origin, mirror = tracked
    if change == "tracking":
        plan = vm.preview_branch_deletion("topic", "mirror/team/topic")
        repo.lookup_branch("topic").upstream = repo.branches.remote["origin/team/topic"]
        vm.confirm_branch_deletion(plan)
    else:
        if change == "pushurl":
            # Both servers have the same object ID, so a lease alone would pass.
            repo.config["remote.mirror.pushurl"] = origin.path
        else:
            repo.config.set_multivar(
                "remote.mirror.fetch", "^$", "+refs/heads/other:refs/remotes/mirror/team/topic",
            )
        vm.delete_local_and_remote_branch("topic", "mirror/team/topic")
    assert errors
    assert repo.lookup_branch("topic")
    assert origin.lookup_branch("team/topic") and mirror.lookup_branch("team/topic")


def test_branch_settings_round_trip_and_external_edits(tracked):
    vm, errors, repo, _, _ = tracked
    repo.create_branch("topic.x", repo.head.peel())
    repo.config["branch.topic.x.description"] = "two\nlines"
    repo.config["branch.topic.x.merge"] = "refs/heads/one"
    repo.config.set_multivar("branch.topic.x.merge", "^$", "refs/heads/two")
    vm.delete_branch("topic.x")
    repo.config["branch.topic.x.remote"] = "new"
    vm.undo()
    assert errors and not repo.lookup_branch("topic.x")
    assert repo.config["branch.topic.x.remote"] == "new"
    del repo.config["branch.topic.x.remote"]
    vm.undo()
    assert repo.config["branch.topic.x.description"] == "two\nlines"
    assert list(repo.config.get_multivar("branch.topic.x.merge")) == [
        "refs/heads/one", "refs/heads/two",
    ]
    assert repo.lookup_branch("topic").upstream.shorthand == "mirror/team/topic"
    repo.config["branch.topic.x.description"] = "edited elsewhere"
    vm.redo()
    assert repo.lookup_branch("topic.x")
    assert repo.config["branch.topic.x.description"] == "edited elsewhere"


@pytest.mark.parametrize("asynchronous", [False, True])
def test_only_selected_server_and_branch_are_changed(tracked, qtbot, asynchronous):
    vm, errors, repo, origin, mirror = tracked
    vm._async_enabled = asynchronous
    vm.delete_local_and_remote_branch("topic", "mirror/team/topic")
    qtbot.waitUntil(lambda: not vm.is_busy())
    assert not errors
    assert not repo.lookup_branch("topic")
    assert not mirror.lookup_branch("team/topic")
    assert origin.lookup_branch("team/topic")
    vm.undo()
    qtbot.waitUntil(lambda: not vm.is_busy())
    assert repo.lookup_branch("topic")
    assert not mirror.lookup_branch("team/topic")
    assert repo.config["branch.topic.remote"] == "mirror"
    assert repo.config["branch.topic.merge"] == "refs/heads/team/topic"


def test_sha256_branch_undo_restores_settings_and_original_tip(repo256):
    from src.core.repository import RepositoryManager

    manager = RepositoryManager(str(repo256))
    git = manager.cli.git
    git("commit", "--allow-empty", "-m", "root")
    cmd = commands.CreateBranchCommand(manager, "topic")
    cmd.execute()
    original = manager.cli.resolve("topic")
    cmd.undo()
    git("commit", "--allow-empty", "-m", "second")
    cmd.execute()
    assert manager.cli.resolve("topic") == original
    git("config", "branch.topic.remote", "mirror")
    git("config", "branch.topic.merge", "refs/heads/renamed")
    delete = commands.DeleteBranchCommand(manager, "topic")
    delete.execute()
    delete.undo()
    assert manager.cli.resolve("topic") == original
    assert git("config", "branch.topic.remote").strip() == b"mirror"
    assert git("config", "branch.topic.merge").strip() == b"refs/heads/renamed"


def test_unseen_server_commit_refuses_remote_deletion(tracked):
    vm, errors, repo, _, mirror = tracked
    topic = mirror.lookup_branch("team/topic")
    head = topic.peel()
    new_tip = mirror.create_commit(
        topic.name, head.author, head.author, "external", head.tree_id, [head.id],
    )
    vm.delete_remote_branch("mirror/team/topic")
    assert errors and "mirror/team/topic" in errors[-1]
    assert mirror.lookup_branch("team/topic").target == new_tip
    assert repo.lookup_branch("topic")

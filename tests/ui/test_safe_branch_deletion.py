"""One explicit default-No confirmation for each branch delete action."""

import pygit2
import pytest
from PySide6.QtWidgets import QMessageBox
from src.ui.widgets.left_panel import LeftPanel
from src.viewmodels import commands
from src.viewmodels.main_viewmodel import MainViewModel


@pytest.fixture
def panel_setup(qtbot, committed_repo, tmp_path):
    repo = committed_repo.repo
    head = repo.head.peel()
    topic = repo.create_branch("local-topic", head)
    repo.create_commit(topic.name, head.author, head.author, "new", head.tree_id, [head.id])
    bare = pygit2.init_repository(str(tmp_path / "mirror"), bare=True, initial_head="main")
    remote = repo.remotes.create("mirror", bare.path)
    remote.push([f"{topic.name}:refs/heads/topic", "refs/heads/main:refs/heads/main"])
    remote.fetch()
    topic.upstream = repo.branches.remote["mirror/topic"]
    repo.branches.local["main"].upstream = repo.branches.remote["mirror/main"]
    vm = MainViewModel()
    panel = LeftPanel(vm.branch_panel_view_model(), vm)
    qtbot.addWidget(panel)
    vm.set_repository(committed_repo)
    return panel, vm, repo, bare


def _actions(panel, branch="local-topic"):
    return {action.text(): action for action in panel._local_branch_actions(branch)}


def test_current_and_occupied_branch_actions_disabled(panel_setup, linked_worktree):
    panel, vm, repo, _ = panel_setup
    name = linked_worktree.head_info()[1]
    repo.branches.local[name].upstream = repo.branches.remote["mirror/topic"]
    vm.graph_view_model().refresh_graph()
    vm.branch_panel_view_model().refresh()
    for local, remote in (("main", "main"), (name, "topic")):
        actions = _actions(panel, local)
        assert not actions[f"Delete {local}"].isEnabled()
        assert not actions[f"Delete {local} and mirror/{remote}"].isEnabled()


def test_delete_menu_uses_full_upstream_ref_from_branch_snapshot(panel_setup):
    panel, vm, repo, _ = panel_setup
    branches = vm.branch_panel_view_model()
    branch = repo.branches.local["local-topic"]
    assert branches.upstream_remote_name(branch.branch_name) == "mirror/topic"
    # A local branch can have the same shorthand as a remote-tracking ref.
    branch.upstream = repo.create_branch("mirror/topic", repo.head.peel())
    assert "Delete local-topic and mirror/topic" in _actions(panel)
    branches.refresh()
    assert branches.upstream_remote_name(branch.branch_name) is None
    assert "Delete local-topic and mirror/topic" not in _actions(panel)


def test_every_delete_action_defaults_to_no(panel_setup, monkeypatch):
    panel, _, repo, bare = panel_setup
    actions = _actions(panel)
    remote_menu = {a.text(): a for a in panel._remote_branch_actions("mirror/topic")}
    prompts, calls = [], []

    def decline(_parent, _title, text, buttons, default):
        prompts.append((text, buttons, default))
        return QMessageBox.StandardButton.No

    monkeypatch.setattr(QMessageBox, "question", decline)
    monkeypatch.setattr(commands, "delete_remote_branch", lambda *a: calls.append(a))
    for action in (
        actions["Delete local-topic"], actions["Delete mirror/topic"],
        actions["Delete local-topic and mirror/topic"], remote_menu["Delete mirror/topic"],
    ):
        action.trigger()
    assert len(prompts) == 4
    for text, buttons, default in prompts:
        assert default == QMessageBox.StandardButton.No
        assert buttons & QMessageBox.StandardButton.Yes
        assert "HEAD" in text and "1</b> unmerged" in text
    pair = prompts[2][0]
    assert "refs/heads/local-topic" in pair and "refs/heads/topic" in pair
    assert "refs/remotes/mirror/topic" in pair and "Undo cannot restore" in pair
    assert not calls and bare.lookup_branch("topic") and repo.lookup_branch("local-topic")


@pytest.mark.parametrize("change", ["repository", "local-tip", "push-url", "none"])
def test_confirmation_is_bound_to_the_reviewed_repo_and_refs(panel_setup, monkeypatch, change):
    panel, vm, repo, bare = panel_setup

    def accept(*args):
        if change == "repository":
            vm.open_repository(repo.workdir)
        if change == "local-tip":
            repo.lookup_branch("local-topic").set_target(repo.head.target)
        if change == "push-url":
            repo.config["remote.mirror.pushurl"] = bare.path + "-moved"
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", accept)
    _actions(panel)["Delete local-topic and mirror/topic"].trigger()
    assert bool(bare.lookup_branch("topic")) == (change != "none")
    assert bool(repo.lookup_branch("local-topic")) == (change != "none")

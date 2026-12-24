"""Toolbar and current-branch menu must agree on each remote destination."""

import pygit2
from src.ui.main_window import MainWindow
from src.utils.config import save_config


def test_remote_actions_use_the_displayed_targets(qtbot, tmp_path, committed_repo, monkeypatch):
    repo = committed_repo.repo
    for name in ("mirror", "fork"):
        server = pygit2.init_repository(str(tmp_path / name), bare=True, initial_head="main")
        repo.remotes.create(name, server.path)
    repo.references.create("refs/remotes/mirror/team/topic", repo.head.target)
    repo.branches.local["main"].upstream = repo.branches.remote["mirror/team/topic"]
    repo.config["branch.main.pushRemote"] = "fork"
    config = tmp_path / "settings.json"
    save_config(config, {"auto_fetch_enabled": False})
    window = MainWindow(config_path=config)
    qtbot.addWidget(window)
    vm = window.main_view_model()
    errors = []
    vm.error_occurred.connect(errors.append)
    window.set_repository(committed_repo)
    calls = []
    for key in ("fetch", "push"):
        monkeypatch.setattr(
            vm, f"{key}_changes", lambda *args, k=key: calls.append((k, *args)),
        )
    monkeypatch.setattr(
        vm, "request_pull",
        lambda target: calls.append(("pull", target.fetch, f"refs/heads/{target.upstream}")),
    )
    for action, text in (
        (window._action_fetch, "Fetch from mirror"),
        (window._action_pull, "Pull from mirror/team/topic"),
        (window._action_push, "Push to fork/main"),
    ):
        assert action.text() == "&" + text
        assert text in action.toolTip() and action.shortcut().toString() in action.toolTip()
        action.trigger()
    menu = {a.text(): a for a in window._left_panel._local_branch_actions("main")}
    menu["Pull from mirror/team/topic"].trigger()
    menu["Push to fork/main"].trigger()
    assert calls == [
        ("fetch", "mirror"),
        ("pull", "mirror", "refs/heads/team/topic"),
        ("push", "fork", "refs/heads/main:refs/heads/main"),
        ("pull", "mirror", "refs/heads/team/topic"),
        ("push", "fork", "refs/heads/main:refs/heads/main"),
    ]
    assert not errors

    # A config change after opening the context menu must invalidate the action.
    del repo.config["branch.main.pushRemote"]
    menu["Push to fork/main"].trigger()
    assert len(calls) == 5
    assert errors and "changed" in errors[-1]
    assert "Push to mirror/team/topic" in window._action_push.toolTip()
    repo.config["remote.mirror.pushurl"] = str(tmp_path / "fork")
    window._action_push.trigger()
    assert len(calls) == 5
    assert len(errors) == 2 and "changed" in errors[-1]
    window.close()

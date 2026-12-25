"""R9. The same visible actions must produce the same Git state on either page."""
from pathlib import Path

import pygit2
from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QToolButton
from src.core.remote.target import SshTarget
from src.core.remote.transport import LocalTransport
from src.ui.main_window import MainWindow
from src.ui.widgets.graph_panel import _row_sha
from src.utils.config import save_config
from src.viewmodels.graph_viewmodel import WIP_SHA


def test_stage_commit_undo_redo_on_visible_page(
    repo_backend, qtbot, committed_repo, tmp_path, monkeypatch,
):
    root = Path(committed_repo.path)
    original = committed_repo.repo.head.target
    files = {"hello.txt": b"Updated greeting\n", "notes.txt": b"New notes\n"}
    for name, data in files.items():
        (root / name).write_bytes(data)
    config = tmp_path / "settings.json"
    save_config(config, {
        "auto_fetch_enabled": False, "worktree_refresh_interval_ms": 60_000,
        "use_default_git_credentials": False, "author_name": "Session tester",
        "author_email": "tester@example.org",
    })
    window = MainWindow(config)
    qtbot.addWidget(window)
    window.resize(1250, 770)
    window.show()
    qtbot.waitExposed(window)
    if repo_backend == "remote":
        monkeypatch.setattr(
            "src.viewmodels.remote_repository_viewmodel.SshTransport",
            lambda *args, **kwargs: LocalTransport(root),
        )
        window.repo_tabs_view_model().add_remote_tab(SshTarget("example.invalid"), "~/repo")
        form = window._remote_panel
        graph, stage, unstage = form._graph, form._stage_all, form._unstage_all
    else:
        window.set_repository(committed_repo)
        form = window._right_panel._commit_input
        graph = window._graph_table
        stage, unstage = form._stage_all_button, form._unstage_all_button
    page = window.active_page
    errors = []
    window.main_view_model().error_occurred.connect(errors.append)

    def wait_page():
        qtbot.waitUntil(lambda: not page.session.busy, timeout=30_000)
        assert not errors
        assert window._workspace.currentWidget() is page and graph.isVisible()
        assert window._remote_panel.isVisible() == (repo_backend == "remote")

    def click(button):
        qtbot.waitUntil(lambda: button.isVisible() and button.isEnabled())
        qtbot.mouseClick(button, Qt.MouseButton.LeftButton)
        wait_page()

    def toolbar_button(action):
        return next(button for button in page.findChildren(QToolButton)
                    if button.isVisible() and button.defaultAction() is action)

    def check_staged():
        repo = pygit2.Repository(str(root))
        assert repo.head.target == original
        assert repo.status() == {
            "hello.txt": pygit2.GIT_STATUS_INDEX_MODIFIED, "notes.txt": pygit2.GIT_STATUS_INDEX_NEW,
        }
        assert {name: repo[repo.index[name].id].data for name in files} == files
        assert _row_sha(graph._rows[0]) == WIP_SHA

    def check_commit():
        repo = pygit2.Repository(str(root))
        commit = repo.head.peel()
        assert commit.parent_ids == [original] and commit.message.strip() == subject
        assert commit.author.email == "tester@example.org"
        assert commit.author.name == "Session tester"
        assert {name: repo[commit.tree[name].id].data for name in files} == files
        assert not repo.status() and _row_sha(graph._rows[0]) == str(commit.id)
        return commit.id

    wait_page()
    assert _row_sha(graph._rows[0]) == WIP_SHA
    y = graph._cfg.header_height + graph._cfg.row_height // 2
    qtbot.mouseClick(graph, Qt.MouseButton.LeftButton, pos=QPoint(graph.width() - 30, y))
    click(stage)
    assert not stage.isEnabled() and unstage.isEnabled()
    check_staged()
    subject = "Save both changes"
    assert form._summary.isVisible()
    qtbot.keyClicks(form._summary, subject)
    click(form._commit_button)
    created = check_commit()
    assert not form._summary.text()
    click(toolbar_button(window._action_undo))
    check_staged()
    click(toolbar_button(window._action_redo))
    assert check_commit() == created
    assert not toolbar_button(window._action_redo).isEnabled()
    assert window.close()

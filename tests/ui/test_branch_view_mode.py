"""Saved and live branch layout choices reach every local repository page."""
from src.ui.main_window import MainWindow
from src.ui.widgets.branch_drag import LOCAL_BRANCH
from src.utils.config import load_config, save_config
from src.utils.settings_transfer import SETTINGS_KEYS


def test_branch_mode_from_config_and_live_changes_across_tabs(
    qtbot, tmp_path, committed_repo, linked_worktree,
):
    path = tmp_path / "settings.json"
    save_config(path, {
        "branch_view_mode": "flat",
        "auto_fetch_enabled": False,
        "worktree_refresh_interval_ms": 60000,
    })
    window = MainWindow(path)
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    name = linked_worktree.repo.head.shorthand

    def check_mode(panel, mode):
        local = panel._group_local
        leaf = panel._find_child(local, LOCAL_BRANCH, name)
        assert leaf is not None
        if mode == "flat":
            assert leaf.parent() is local
        else:
            assert leaf.parent().text(0) == name.split("/")[-2]
            assert leaf.parent().parent().parent() is local

    window.set_repository(committed_repo)
    first = window.active_page._left_panel
    check_mode(first, "flat")
    window.set_repository(linked_worktree)
    second = window.active_page._left_panel
    assert first is not second
    check_mode(second, "flat")

    config = load_config(path)
    interface = {key: config[key] for key in SETTINGS_KEYS}
    for mode in ("folders", "flat"):
        window._apply_interface_settings({**interface, "branch_view_mode": mode})
        check_mode(first, mode)
        check_mode(second, mode)
    assert window.close()

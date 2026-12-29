"""Favorites are local preferences scoped to the current working directory."""
from __future__ import annotations

import pygit2
from src.core.repository import RepositoryManager
from src.utils.config import load_config, save_config
from src.utils.settings_transfer import export_settings
from src.viewmodels.branch_panel_viewmodel import BranchPanelViewModel
from src.viewmodels.main_viewmodel import MainViewModel


def test_favorites_survive_reopen_and_stay_local(qtbot, committed_repo, tmp_path):
    settings = tmp_path / "config.json"
    main = MainViewModel(config_path=settings, auto_fetch_enabled=False)
    main.set_repository(committed_repo)
    panel = main.branch_panel_view_model()
    save_config(settings, {"other_setting": "updated by a different tab"})
    with (
        qtbot.assertNotEmitted(panel.references_changed),
        qtbot.waitSignal(panel.favorites_changed),
    ):
        panel.toggle_favorite("main")
    assert panel.is_favorite("main")
    assert not main.command_processor().can_undo
    panel.refresh()
    assert panel.is_favorite("main")
    saved = load_config(settings)
    assert saved["other_setting"] == "updated by a different tab"
    exported = tmp_path / "settings.json"
    export_settings(exported, saved)
    assert "favorite_branches" not in exported.read_text(encoding="utf-8")

    clone = tmp_path / "clone"
    pygit2.clone_repository(committed_repo.path, str(clone))
    reopened = BranchPanelViewModel(config_path=settings)
    reopened.set_repository(RepositoryManager(str(clone)))
    assert reopened.current_branch_name() == "main"
    assert not reopened.is_favorite("main")
    reopened.set_repository(committed_repo)
    assert reopened.is_favorite("main")
    reopened.toggle_favorite("main")
    assert not reopened.is_favorite("main")
    assert load_config(settings)["favorite_branches"] == {}


def test_favorites_require_loaded_local_refs(qtbot, committed_repo):
    repo = committed_repo.repo
    repo.create_reference("refs/heads/topic/one", repo.head.target)
    repo.create_reference("refs/remotes/origin/other", repo.head.target)
    panel = BranchPanelViewModel()
    panel.set_repository(committed_repo)
    panel.toggle_favorite("topic/one")
    assert panel.is_favorite("topic/one")
    with qtbot.assertNotEmitted(panel.favorites_changed):
        panel.toggle_favorite("origin/other")
        panel.toggle_favorite("missing")
        panel.set_repository(committed_repo, refresh=False)
        panel.toggle_favorite("topic/one")
    panel.refresh()
    assert panel.is_favorite("topic/one")


def test_favorite_write_failure_keeps_previous_selection(qtbot, committed_repo, tmp_path):
    # A directory is an invalid destination for atomic file replacement.
    destination = tmp_path / "settings"
    destination.mkdir()
    panel = BranchPanelViewModel(config_path=destination)
    panel.set_repository(committed_repo)
    with qtbot.assertNotEmitted(panel.favorites_changed), qtbot.waitSignal(panel.error_occurred):
        panel.toggle_favorite("main")
    assert not panel.is_favorite("main")

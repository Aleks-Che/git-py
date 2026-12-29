"""Entry points that can mutate a worktree before the next bisect status poll."""
from pathlib import Path
from unittest.mock import Mock

import pytest
from src.core.repository import RepositoryManager
from src.viewmodels.main_viewmodel import MainViewModel


@pytest.mark.parametrize("interactive_history", ["sha1", "sha256"], indirect=True)
def test_direct_edit_stage_and_unstage_check_an_external_start(qapp, interactive_history):
    root, git = interactive_history
    main = MainViewModel(config_path=root.parent / "config.json")
    manager = RepositoryManager(str(root))
    main.set_repository(manager)
    panel = main.commit_panel_view_model()
    errors, forwarded = [], []
    panel.error_occurred.connect(errors.append)
    main.error_occurred.connect(forwarded.append)
    git("bisect", "start", "HEAD", "HEAD~3", "--")
    assert not main.command_processor().bisect_active
    (root / "one").write_bytes(b"already staged\n")
    git("add", "one")
    (root / "two").write_bytes(b"worktree only\n")
    panel.refresh_status()
    panel.select_file("two")
    before = git("ls-files", "--stage")
    panel.begin_file_editing()
    panel.stage_file("two")
    panel.unstage_file("one")
    assert not panel.file_editor.active
    assert len(errors) == 3 and all("bisect" in error for error in errors)
    assert forwarded == errors
    assert git("ls-files", "--stage") == before
    assert (root / "two").read_bytes() == b"worktree only\n"
    assert (root / "one").read_bytes() == b"already staged\n"
    main.set_repository(None)
    manager.close()


def test_editor_is_unblocked_only_after_worker_and_bisect_end(qapp, committed_repo, tmp_path):
    main = MainViewModel(config_path=tmp_path / "config.json")
    main.set_repository(committed_repo)
    panel = main.commit_panel_view_model()
    processor = main.command_processor()
    panel.select_file("hello.txt")
    for finish_worker_first in (True, False):
        main.busy_changed.emit(True)
        processor.set_bisect_active(True)
        if finish_worker_first:
            main.busy_changed.emit(False)
        else:
            processor.set_bisect_active(False)
        assert panel.file_editor.blocked
        panel.begin_file_editing()
        assert not panel.file_editor.active
        processor.set_bisect_active(False)
        main.busy_changed.emit(False)
        assert not panel.file_editor.blocked
    panel.begin_file_editing()
    assert panel.file_editor.active
    panel.cancel_file_editing()


def test_ctrl_s_before_poll_and_refresh_keep_an_existing_draft(qapp, interactive_history):
    root, git = interactive_history
    main = MainViewModel(config_path=root.parent / "config.json")
    manager = RepositoryManager(str(root))
    path = root / "local.txt"
    original = b"untracked file\n"
    path.write_bytes(original)
    main.set_repository(manager)
    panel = main.commit_panel_view_model()
    panel.select_file(path.name)
    panel.begin_file_editing()
    editor = panel.file_editor
    editor.set_text("unsaved draft\n")
    errors = []
    main.error_occurred.connect(errors.append)
    git("bisect", "start", "HEAD", "HEAD~3", "--")
    # Ctrl+S is wired to save_file directly. The timer has yet to publish the session.
    assert not main.command_processor().bisect_active and not editor.blocked
    assert not editor.save_file() and "bisect" in errors[-1]
    assert not main.command_processor().can_undo
    main.refresh_state()
    assert editor.active and editor.dirty and editor.blocked
    assert not panel.finish_file_editing()
    assert editor.text == "unsaved draft\n" and path.read_bytes() == original
    git("bisect", "reset")
    main.refresh_state()
    assert editor.active and not editor.blocked
    assert panel.finish_file_editing()
    assert path.read_text() == "unsaved draft\n"
    main.set_repository(None)
    manager.close()


def test_batch_reads_live_bisect_markers_once(qapp, committed_repo, tmp_path, monkeypatch):
    root = Path(committed_repo.path)
    for index in range(10):
        (root / f"new-{index}").write_bytes(b"content\n")
    main = MainViewModel(config_path=tmp_path / "config.json")
    main.set_repository(committed_repo)
    panel = main.commit_panel_view_model()
    processor = main.command_processor()
    check = Mock(wraps=processor.bisect_in_progress)
    monkeypatch.setattr(processor, "bisect_in_progress", check)
    main.stage_all_unstaged()
    assert len(panel.staged_files()) == 10
    check.assert_called_once_with(committed_repo)
    check.reset_mock()
    main.unstage_all_staged()
    assert not panel.staged_files() and len(panel.unstaged_files()) == 10
    check.assert_called_once_with(committed_repo)

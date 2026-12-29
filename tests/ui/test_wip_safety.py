"""Destructive WIP entry points and compact graph navigation."""

import threading
from pathlib import Path

import pygit2
import pytest
from PySide6.QtCore import QEventLoop, QItemSelectionModel, Qt, QTimer
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton, QVBoxLayout, QWidget
from src.core.line_stats import PanelLineStats
from src.ui.main_window import MainWindow
from src.ui.widgets.commit_controls import ChangeHeaderWidget
from src.utils.theme import current_theme
from src.viewmodels.graph_viewmodel import WIP_SHA

from tests.ui import displayed_label_text


@pytest.fixture
def dirty_window(qtbot, tmp_path, committed_repo):
    root = Path(committed_repo.path)
    (root / "hello.txt").write_bytes(b"index")
    committed_repo.stage_file("hello.txt")
    (root / "hello.txt").write_bytes(b"working")
    (root / "other.txt").write_bytes(b"untracked")
    window = MainWindow(config_path=tmp_path / "test.json")
    qtbot.addWidget(window)
    window.show()
    qtbot.waitExposed(window)
    # Drain application activation before opening a repo. A first-show refresh
    # would otherwise race the first click and correctly block all mutations.
    qtbot.wait(10)
    window.set_repository(committed_repo)
    window._main_vm.select_commit(WIP_SHA)
    qtbot.waitUntil(lambda: not window._main_vm.is_busy())
    panel = window._right_panel._commit_input
    return window, panel, root


def _select(view, *names):
    model = view.model()
    for row in range(model.count()):
        if model.change_at(row).path in names:
            view.selectionModel().select(
                model.index(row, 0), QItemSelectionModel.SelectionFlag.Select,
            )


def _answer(name="discardChangesButton", before_click=None):
    seen = []

    def respond():
        prompt = QApplication.activeModalWidget()
        assert isinstance(prompt, QMessageBox)
        try:
            assert prompt.objectName() == "discardChangesDialog"
            cancel = prompt.button(QMessageBox.StandardButton.Cancel)
            assert prompt.defaultButton() == prompt.escapeButton() == cancel
            discard = prompt.findChild(QPushButton, "discardChangesButton")
            assert discard.property("role") == "danger"
            seen.append((prompt.windowTitle(), prompt.text(), prompt.informativeText()))
            if before_click:
                before_click(prompt)
            button = prompt.findChild(QPushButton, name) if name else cancel
            assert button and button.isEnabled()
            button.click()
        finally:
            if prompt.isVisible():
                prompt.close()

    QTimer.singleShot(0, respond)
    return seen


@pytest.mark.parametrize("selection", ["graph", "all", "single", "both sides", "multiple"])
def test_refusing_discard_preserves_both_versions(
    dirty_window, committed_repo, selection,
):
    window, panel, root = dirty_window
    head = committed_repo.head_info()
    tree = committed_repo.repo.index.write_tree()
    questions = _answer(None)
    if selection in ("single", "both sides", "multiple"):
        _select(panel._unstaged_list, "hello.txt")
    if selection == "both sides":
        _select(panel._staged_list, "hello.txt")
    if selection == "multiple":
        _select(panel._unstaged_list, "other.txt")
    if selection == "graph":
        window._graph_table.discard_changes_requested.emit(WIP_SHA)
    else:
        panel._discard_action.trigger()
    (title, text, detail), = questions
    assert "Stash All" in detail and "staged, unstaged and untracked" in detail
    assert "outside the selection" in detail
    expected_count = "2 files" if selection == "multiple" else "1 file"
    assert f"<b>{expected_count}</b>" in text
    assert "2 files" in detail
    assert ("selected" in title) == (selection not in ("graph", "all"))
    assert "main" in text and str(root) in text and "1 staged" in text
    assert text.count("hello.txt") == 1
    assert ("other.txt" in text) == (selection == "multiple")
    assert committed_repo.head_info() == head
    assert committed_repo.repo.index.write_tree() == tree
    assert (root / "hello.txt").read_bytes() == b"working"
    assert (root / "other.txt").read_bytes() == b"untracked"
    assert not window._main_vm.command_processor().can_undo
    assert not window._main_vm.is_busy()


def test_confirmed_group_is_one_async_undo(qtbot, dirty_window, committed_repo):
    window, panel, root = dirty_window
    vm = window._main_vm
    tree = committed_repo.repo.index.write_tree()
    _answer()
    panel._on_unstaged_batch_context_action("discard", ["hello.txt", "other.txt", "hello.txt"])
    qtbot.waitUntil(lambda: not vm.is_busy())
    assert not (root / "other.txt").exists()
    assert (root / "hello.txt").read_bytes() != b"working"
    assert len(vm.command_processor().undo_stack_snapshot()) == 1
    vm.undo()
    qtbot.waitUntil(lambda: not vm.is_busy())
    assert committed_repo.repo.index.write_tree() == tree
    assert (root / "hello.txt").read_bytes() == b"working"
    assert (root / "other.txt").read_bytes() == b"untracked"
    vm.redo()
    qtbot.waitUntil(lambda: not vm.is_busy())
    assert not (root / "other.txt").exists()


def test_stash_all_only_untracked_path(qtbot, dirty_window):
    window, panel, root = dirty_window
    vm = window._main_vm
    errors = []
    vm.error_occurred.connect(errors.append)
    vm.discard_changes()
    qtbot.waitUntil(lambda: not vm.is_busy())
    assert (root / "other.txt").exists()
    questions = _answer("stashAllButton")
    panel._on_unstaged_context_action("discard", "other.txt")
    assert "1 selected untracked file." in questions[0][1]
    assert "(1 file)" in questions[0][2]
    qtbot.waitUntil(lambda: not vm.is_busy())
    assert not errors
    assert not (root / "other.txt").exists()
    vm.undo()
    qtbot.waitUntil(lambda: not vm.is_busy())
    assert (root / "other.txt").read_bytes() == b"untracked"


@pytest.mark.parametrize("escape", [True, False])
def test_dismiss_real_discard_prompt(qtbot, dirty_window, escape):
    window, panel, root = dirty_window
    dismissed = []

    def cancel():
        prompt = QApplication.activeModalWidget()
        assert isinstance(prompt, QMessageBox)
        assert prompt.defaultButton() == prompt.button(QMessageBox.StandardButton.Cancel)
        if escape:
            qtbot.keyClick(prompt, Qt.Key.Key_Escape)
        else:
            prompt.close()
        dismissed.append(True)

    QTimer.singleShot(0, cancel)
    panel._discard_action.trigger()
    assert dismissed
    assert (root / "hello.txt").read_bytes() == b"working"
    assert not window._main_vm.command_processor().can_undo
    assert not window._main_vm.is_busy()


def test_discard_all_preserves_untracked(qtbot, dirty_window):
    window, panel, root = dirty_window
    _answer()
    panel._discard_action.trigger()
    qtbot.waitUntil(lambda: not window._main_vm.is_busy())
    assert (root / "other.txt").read_bytes() == b"untracked"
    assert (root / "hello.txt").read_text() == "hello, world\n"
    assert not window._main_vm.commit_panel_view_model().staged_files()


@pytest.mark.parametrize(
    "source", ["graph", "all", "staged", "unstaged", "staged menu", "unstaged menu",
               "staged group", "unstaged group"],
)
def test_stash_all_saves_every_version_without_discard(
    qtbot, dirty_window, committed_repo, source, monkeypatch,
):
    window, panel, root = dirty_window
    vm = window._main_vm
    errors = []
    vm.error_occurred.connect(errors.append)
    monkeypatch.setattr(vm, "apply_discard", lambda *_: pytest.fail("unexpected discard"))
    (root / ".git" / "info" / "exclude").write_bytes(b"ignored.txt\n")
    (root / "ignored.txt").write_bytes(b"ignored")
    (root / "added.bin").write_bytes(b"\0staged")
    committed_repo.stage_file("added.bin")
    (root / "added.bin").write_bytes(b"\0working")
    vm.commit_panel_view_model().refresh_status()
    before_index = committed_repo.repo.index.write_tree()
    before_head = committed_repo.head_info()
    questions = _answer("stashAllButton")
    if source == "graph":
        window._graph_table.discard_changes_requested.emit(WIP_SHA)
    elif source.endswith("menu"):
        getattr(panel, f"_on_{source.split()[0]}_context_action")("discard", "hello.txt")
    elif source.endswith("group"):
        getattr(panel, f"_on_{source.split()[0]}_batch_context_action")(
            "discard", ["hello.txt", "added.bin"],
        )
    else:
        if source != "all":
            _select(getattr(panel, f"_{source}_list"), "hello.txt")
        panel._discard_action.trigger()
    assert vm.is_busy() and vm.checkout_activity
    assert "3 files" in questions[0][2]
    qtbot.waitUntil(lambda: not vm.is_busy())
    assert not errors
    assert not vm.checkout_activity
    assert committed_repo.head_info() == before_head
    assert (root / "hello.txt").read_text() == "hello, world\n"
    assert not (root / "other.txt").exists()
    assert not (root / "added.bin").exists()
    assert (root / "ignored.txt").read_bytes() == b"ignored"
    assert not vm.commit_panel_view_model().file_changes()
    assert len(vm.branch_panel_view_model().stash_list()) == 1
    history = vm.command_processor()
    assert len(history.undo_stack_snapshot()) == 1
    assert history.peek_undo_command().name == "Stash All"
    repo = committed_repo.repo
    saved = repo.revparse_single("refs/stash")
    assert saved.tree["hello.txt"].data == b"working"
    assert saved.parents[1].tree.id == before_index
    assert saved.parents[2].tree["other.txt"].data == b"untracked"
    vm.undo()
    assert vm.is_busy()
    qtbot.waitUntil(lambda: not vm.is_busy())
    assert not errors
    assert repo.index.write_tree() == before_index
    assert (root / "hello.txt").read_bytes() == b"working"
    assert (root / "other.txt").read_bytes() == b"untracked"
    assert (root / "added.bin").read_bytes() == b"\0working"
    assert not vm.branch_panel_view_model().stash_list()
    vm.redo()
    assert vm.is_busy()
    qtbot.waitUntil(lambda: not vm.is_busy())
    assert not errors
    assert not vm.commit_panel_view_model().file_changes()
    assert len(vm.branch_panel_view_model().stash_list()) == 1
    assert (root / "ignored.txt").read_bytes() == b"ignored"


@pytest.mark.parametrize("changed", ["untracked", "new", "index", "index bytes", "branch"])
def test_stash_all_rejects_stale_consent(qtbot, dirty_window, committed_repo, changed):
    window, panel, root = dirty_window
    vm = window._main_vm
    errors = []
    vm.error_occurred.connect(errors.append)

    def external_change(prompt):
        if changed == "untracked":
            (root / "other.txt").write_bytes(b"another version")
        elif changed == "new":
            (root / "new.txt").write_bytes(b"new")
        elif changed == "index":
            committed_repo.stage_file("other.txt")
        elif changed == "index bytes":
            repo = committed_repo.repo
            repo.index.add(pygit2.IndexEntry(
                "hello.txt", repo.create_blob(b"external index"), pygit2.GIT_FILEMODE_BLOB,
            ))
            repo.index.write()
        else:
            repo = committed_repo.repo
            repo.create_branch("elsewhere", repo.head.peel())
            repo.set_head("refs/heads/elsewhere")

    _answer("stashAllButton", external_change)
    panel._on_staged_context_action("discard", "hello.txt")
    qtbot.waitUntil(lambda: not vm.is_busy())
    assert errors and "changed" in errors[-1]
    assert not vm.command_processor().can_undo
    assert not committed_repo.repo.listall_stashes()
    assert (root / "hello.txt").read_bytes() == b"working"
    assert (root / "other.txt").exists()


def test_unrelated_edit_allows_discard_selected(qtbot, dirty_window):
    window, panel, root = dirty_window
    _answer(before_click=lambda prompt: (root / "other.txt").write_bytes(b"outside selection"))
    panel._on_staged_context_action("discard", "hello.txt")
    qtbot.waitUntil(lambda: not window._main_vm.is_busy())
    assert (root / "other.txt").read_bytes() == b"outside selection"
    assert (root / "hello.txt").read_text() == "hello, world\n"


@pytest.mark.parametrize("partial", [False, True])
def test_stash_all_failure_does_not_discard_or_report_success(
    qtbot, dirty_window, committed_repo, monkeypatch, partial,
):
    window, panel, root = dirty_window
    vm = window._main_vm
    errors, logs = [], []
    vm.error_occurred.connect(errors.append)
    vm.log_message.connect(logs.append)
    original = pygit2.Repository.stash
    monkeypatch.setattr(vm, "apply_discard", lambda *_: pytest.fail("unexpected discard"))

    def fail(repo, signature, message, **kwargs):
        if partial:
            original(repo, signature, message, keep_all=True, **kwargs)
            (root / "other.txt").unlink()
        raise pygit2.GitError("simulated stash failure")

    monkeypatch.setattr(pygit2.Repository, "stash", fail)
    _answer("stashAllButton")
    panel._discard_action.trigger()
    qtbot.waitUntil(lambda: not vm.is_busy())
    assert len(errors) == 1
    assert any("ERROR" in log and "simulated stash failure" in log for log in logs)
    assert not vm.command_processor().can_undo
    assert not vm.checkout_activity
    assert len(vm.branch_panel_view_model().stash_list()) == int(partial)
    if partial:
        assert committed_repo.stash_list[0].sha[:12] in errors[0]
        assert "other.txt" not in vm.commit_panel_view_model().unstaged_paths()
    else:
        assert (root / "other.txt").read_bytes() == b"untracked"
    assert (root / "hello.txt").read_bytes() == b"working"
    repo = committed_repo.repo
    assert repo[repo.index["hello.txt"].id].data == b"index"


def test_completed_stash_is_recorded_even_if_gui_index_read_fails(
    qtbot, dirty_window, monkeypatch,
):
    window, panel, root = dirty_window
    vm = window._main_vm
    errors = []
    vm.error_occurred.connect(errors.append)
    original = pygit2.Index.read
    failure = []

    def cannot_refresh(index, *args, **kwargs):
        if (threading.current_thread() is threading.main_thread()
                and vm.command_processor().can_undo and not failure):
            failure.append(True)
            raise OSError("index refresh failure")
        return original(index, *args, **kwargs)

    monkeypatch.setattr(pygit2.Index, "read", cannot_refresh)
    _answer("stashAllButton")
    panel._discard_action.trigger()
    qtbot.waitUntil(lambda: not vm.is_busy())
    assert failure and any("completed" in error and "index refresh" in error for error in errors)
    assert not vm.commit_panel_view_model().file_changes()
    assert len(vm.branch_panel_view_model().stash_list()) == 1
    assert vm.command_processor().can_undo
    assert not (root / "other.txt").exists()
    vm.undo()
    qtbot.waitUntil(lambda: not vm.is_busy())
    assert (root / "other.txt").read_bytes() == b"untracked"


@pytest.mark.parametrize("external", ["prepend", "edit", "redo"])
def test_stash_all_undo_redo_protect_external_edits(
    qtbot, dirty_window, committed_repo, external,
):
    window, panel, root = dirty_window
    vm = window._main_vm
    errors = []
    vm.error_occurred.connect(errors.append)
    request = vm.prepare_discard()
    _answer("stashAllButton")
    panel._discard_action.trigger()
    assert vm.is_busy()
    vm.stash_all(request)
    assert errors and "in progress" in errors[-1]
    errors.clear()
    qtbot.waitUntil(lambda: not vm.is_busy())
    assert not errors
    if external == "redo":
        vm.undo()
        qtbot.waitUntil(lambda: not vm.is_busy())
    (root / "other.txt").write_bytes(b"new")
    if external == "prepend":
        repo = committed_repo.repo
        repo.stash(repo.head.peel().author, "external", include_untracked=True)
    before = [item.sha for item in committed_repo.stash_list]
    if external == "redo":
        vm.redo()
    else:
        vm.undo()
    qtbot.waitUntil(lambda: not vm.is_busy())
    assert len(errors) == 1
    assert [item.sha for item in committed_repo.stash_list] == before
    if external == "prepend":
        assert len(before) == 2
        assert not (root / "other.txt").exists()
    else:
        assert (root / "other.txt").read_bytes() == b"new"
    assert vm.command_processor().can_redo == (external == "redo")


def test_switch_to_unstaged_selection_removes_old_staged_selection(dirty_window):
    window, panel, _ = dirty_window
    vm = window._main_vm.commit_panel_view_model()
    vm.select_file("hello.txt", staged=True)
    assert panel._staged_list.selected_paths() == ["hello.txt"]
    vm.select_file("other.txt")
    assert panel._unstaged_list.selected_paths() == ["other.txt"]
    assert not panel._staged_list.selected_paths()
    assert panel._discard_action.text() == "Discard Selected (1)"


def test_staged_deletion_does_not_authorize_discard_of_replacement(
    dirty_window, committed_repo,
):
    window, panel, root = dirty_window
    vm = window._main_vm
    index = committed_repo.repo.index
    index.remove("hello.txt")
    index.write()
    vm.commit_panel_view_model().refresh_status()
    assert vm.prepare_discard() is None
    assert not panel._discard_action.isEnabled()
    request = vm.prepare_discard(["hello.txt"])
    assert request.untracked == request.staged == ("hello.txt",)
    assert (root / "hello.txt").read_bytes() == b"working"


def test_ignored_replacement_blocks_discard(qtbot, dirty_window, committed_repo):
    window, panel, root = dirty_window
    vm = window._main_vm
    errors = []
    vm.error_occurred.connect(errors.append)
    (root / ".gitignore").write_bytes(b"hello.txt\n")
    index = committed_repo.repo.index
    index.remove("hello.txt")
    index.write()
    vm.commit_panel_view_model().refresh_status()

    def inspect(prompt):
        assert "replaces a staged deletion" in prompt.informativeText()
        assert not prompt.findChild(QPushButton, "stashAllButton").isEnabled()

    _answer(None, inspect)
    panel._discard_action.trigger()
    vm.discard_changes()
    qtbot.waitUntil(lambda: not vm.is_busy())
    assert errors and "unlisted file" in errors[-1]
    assert (root / "hello.txt").read_bytes() == b"working"
    assert "hello.txt" not in index and not vm.command_processor().can_undo


@pytest.mark.parametrize("button", ["discardChangesButton", "stashAllButton"])
def test_rebinding_invalidates_open_question(dirty_window, committed_repo, button):
    window, panel, root = dirty_window

    def change_tab(*args):
        window.set_repository(None)
        window.set_repository(committed_repo)

    _answer(button, change_tab)
    panel._discard_action.trigger()
    assert not window._main_vm.is_busy()
    assert (root / "hello.txt").read_bytes() == b"working"
    assert not window._main_vm.command_processor().can_undo


def test_unstaging_a_new_file_during_prompt_blocks_entire_discard(
    qtbot, dirty_window, committed_repo,
):
    window, panel, root = dirty_window
    vm = window._main_vm
    errors = []
    vm.error_occurred.connect(errors.append)
    committed_repo.stage_file("other.txt")
    vm.commit_panel_view_model().refresh_status()

    def unstage_elsewhere(*args):
        index = committed_repo.repo.index
        index.remove("other.txt")
        index.write()

    _answer(before_click=unstage_elsewhere)
    panel._discard_action.trigger()
    qtbot.waitUntil(lambda: not vm.is_busy())
    assert errors and "changed" in errors[-1]
    assert (root / "other.txt").read_bytes() == b"untracked"
    assert "other.txt" not in committed_repo.repo.index
    assert (root / "hello.txt").read_bytes() == b"working"
    assert not vm.command_processor().can_undo


@pytest.mark.parametrize("reopen", [False, True])
def test_close_or_reopen_during_async_discard_preserves_undo(
    qtbot, dirty_window, committed_repo, reopen,
):
    window, panel, root = dirty_window
    vm = window._main_vm
    errors = []
    vm.error_occurred.connect(errors.append)
    _answer()
    panel._discard_action.trigger()
    assert vm.is_busy()
    # Completing a concurrent history read must not release the mutation guard.
    vm.graph_view_model().history_loading_changed.emit(True)
    vm.graph_view_model().history_loading_changed.emit(False)
    assert vm.is_busy()
    session = window.active_page.session
    window.set_repository(committed_repo if reopen else None)
    assert not errors and window.active_page.session is session
    assert not session.can_close and window.repo_tabs_view_model().count == 1
    if not reopen:
        assert "Wait for the operation" in window.statusBar().currentMessage()
    assert vm.repository_manager() is committed_repo
    assert window.active_page._branches.repository_path == committed_repo.path
    qtbot.waitUntil(lambda: not vm.is_busy())
    assert (root / "hello.txt").read_text() == "hello, world\n"
    assert vm.command_processor().can_undo
    errors.clear()
    vm.undo()
    qtbot.waitUntil(lambda: not vm.is_busy())
    assert not errors
    assert (root / "hello.txt").read_bytes() == b"working"
    assert committed_repo.repo[committed_repo.repo.index["hello.txt"].id].data == b"index"


def test_create_branch_from_unlabelled_commit(qtbot, dirty_window, committed_repo):
    window, _, root = dirty_window
    graph = window._graph_table
    head = committed_repo.head_info()
    ancestor = committed_repo.repo.head.peel().parent_ids[0]
    menu = graph._build_node_menu(str(ancestor), "commit")
    next(a for a in menu.actions() if a.text() == "Create branch here").trigger()
    editor = graph._inline_editor
    assert editor is not None
    editor.setText("review/old")
    qtbot.keyClick(editor, Qt.Key.Key_Return)
    qtbot.waitUntil(lambda: not window._main_vm.is_busy())
    assert committed_repo.repo.branches.local["review/old"].target == ancestor
    assert committed_repo.head_info() == head
    assert (root / "hello.txt").read_bytes() == b"working"
    window._main_vm.undo()
    qtbot.waitUntil(lambda: not window._main_vm.is_busy())
    assert "review/old" not in committed_repo.repo.branches.local


def test_compact_layout_preserves_preferred_widths(qtbot, dirty_window, monkeypatch):
    window, panel, _ = dirty_window
    graph = window._graph_table
    graph.set_divider_positions([185, 516])
    # Await the real async delivery. A pending result could otherwise replace
    # a synthetic label during resize, exposing raw HTML to font measurement.
    counts = PanelLineStats(unstaged=(1234, 5678), staged=(1234, 5678))
    monkeypatch.setattr(
        "src.viewmodels.commit_panel_viewmodel.read_panel_line_stats", lambda *_: counts,
    )
    window._main_vm.commit_panel_view_model().refresh_line_stats()
    labels = (panel._unstaged_line_stats, panel._staged_line_stats)

    def assert_totals():
        assert [displayed_label_text(label) for label in labels] == ["+1234 −5678"] * 2

    qtbot.waitUntil(assert_totals)
    for width, height in ((960, 650), (1440, 840)):
        # Resizing the toolbar posts more LayoutRequests for both change headers.
        # Drain nested requests before Qt clamps the target height to a stale minimum.
        window.resize(width, window.height())
        QApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 100)
        assert window.minimumSizeHint().height() <= height
        assert window.minimumHeight() <= height
        window.resize(width, height)
        QApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 100)
        assert (window.width(), window.height()) == (width, height)
        assert window.minimumSizeHint().height() <= height
        assert panel._description.height() >= panel._description.fontMetrics().lineSpacing()
        for view in (panel._staged_list, panel._unstaged_list):
            assert view.viewport().height() >= view.sizeHintForRow(0)
        assert graph.width() - graph._dividers[1] >= 150
        assert graph.divider_positions() == [185, 516]
        for stats in labels:
            text = displayed_label_text(stats)
            assert text == "+1234 −5678"
            assert stats.width() >= stats.fontMetrics().horizontalAdvance(text)
        for button in (panel._stage_all_button, panel._unstage_all_button):
            assert button.toolButtonStyle() != Qt.ToolButtonStyle.ToolButtonIconOnly
            assert button.width() >= button.fontMetrics().horizontalAdvance(button.text()) + 20
            assert "All Changes" in button.accessibleName()
    assert graph._dividers == [185, 516]


@pytest.mark.parametrize(("title", "verb"), [("Unstaged", "Stage"), ("Staged", "Unstage")])
def test_large_line_totals_use_the_full_row_when_wrapped(qtbot, title, verb):
    panel = QWidget()
    qtbot.addWidget(panel)
    layout = QVBoxLayout(panel)
    layout.setContentsMargins(0, 0, 0, 0)
    header = ChangeHeaderWidget(title, verb, panel)
    layout.addWidget(header)
    layout.addStretch()
    header.setStyleSheet("""
        QToolButton { font-size: 14px; font-weight: bold; }
        QToolButton#stageGroup { font-size: 13px; font-weight: normal; }
        QLabel { font-size: 18px; }
    """)
    header.action.setText(f"{verb} all")
    header.apply_theme(current_theme(), "plus" if verb == "Stage" else "minus")
    header.set_totals((123456, 56789))
    panel.resize(230, 70)
    panel.show()
    qtbot.waitExposed(panel)
    stats, button = header.stats, header.action
    for width in (230, 520, 230):
        panel.resize(width, 70)
        qtbot.waitUntil(lambda w=width: (stats.y() > button.geometry().bottom()) == (w == 230))
        assert header.width() == width
        assert header.rect().contains(stats.geometry())
        assert not button.geometry().intersects(stats.geometry())
        assert stats.width() >= stats.fontMetrics().horizontalAdvance(displayed_label_text(stats))
        assert button.toolButtonStyle() != Qt.ToolButtonStyle.ToolButtonIconOnly
        assert button.width() >= button.fontMetrics().horizontalAdvance(button.text()) + 20

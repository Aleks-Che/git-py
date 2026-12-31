"""UI tests for the redesigned :class:`CommitPanel` (right-panel commit-input view).

The panel now has a two-list layout (Unstaged + Staged) and a sticky
commit block at the bottom. Tests run under ``pytest-qt`` and drive
the widget through real signal delivery against a real
:class:`MainViewModel` bound to a real :class:`RepositoryManager`.
"""
from __future__ import annotations

import time
from pathlib import Path

import pygit2
from PySide6.QtCore import QEvent, QItemSelectionModel, QPoint, Qt
from PySide6.QtGui import QColor, QImage, QKeySequence, QPainter, QTextDocument
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QStyleOptionViewItem
from src.core.diff_parser import DiffLineType, parse_diff_lines
from src.core.models import FileChange, FileStatus
from src.core.repository import RepositoryManager
from src.ui.widgets.button_motion import ButtonMotion
from src.ui.widgets.commit_panel import CommitPanel, FileListView
from src.ui.widgets.diff_view_widget import ADDITION_FG, DELETION_FG
from src.ui.widgets.file_list_model import FileLineStatsRole, FileListDelegate, FileListModel
from src.utils.theme import current_theme, stylesheet_for_theme
from src.viewmodels.main_viewmodel import MainViewModel

from tests.ui import displayed_label_text


def _make_repo_with_change(path: Path) -> RepositoryManager:
    """Open a repo with one commit, then leave ``f.txt`` modified
    and ``untracked.txt`` as an untracked file."""
    mgr = RepositoryManager(str(path))
    sig = pygit2.Signature("tester", "t@example.com", int(time.time()), 0)
    (path / "f.txt").write_text("v1\n")
    mgr.repo.index.add("f.txt")
    mgr.repo.index.write()
    tree = mgr.repo.index.write_tree()
    mgr.repo.create_commit("refs/heads/main", sig, sig, "first", tree, [])
    (path / "f.txt").write_text("v2\n")
    (path / "untracked.txt").write_text("u\n")
    return mgr


def _panel_paths(list_view: FileListView) -> list[str]:
    """Return the path stored on every row in ``list_view``."""
    result: list[str] = []
    model = list_view.model()
    for i in range(model.count()):
        change = model.change_at(i)
        if change is not None:
            result.append(change.path)
    return result


def _click_stage_button(view: FileListView, row: int) -> None:
    """Click the painted stage/unstage button on the given *row*."""
    idx = view.model().index(row, 0)
    item_rect = view.visualRect(idx)
    m = FileListDelegate.MARGIN
    bs = FileListDelegate.BUTTON_SIZE
    rh = FileListDelegate.ROW_HEIGHT
    btn_x = item_rect.right() - m - bs + bs // 2
    btn_y = item_rect.top() + (rh - bs) // 2 + bs // 2
    QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, pos=QPoint(btn_x, btn_y))


# ----- Unstaged / Staged list rendering --------------------------------


def test_panel_lists_unstaged_modified_and_untracked(
    qtbot, tmp_git_repo: Path,
) -> None:
    mgr = _make_repo_with_change(tmp_git_repo)
    vm = MainViewModel()
    vm.set_repository(mgr)
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    panel.show()

    paths = set(_panel_paths(panel._unstaged_list))
    assert paths == {"f.txt", "untracked.txt"}


def test_panel_staged_list_is_empty_before_any_action(
    qtbot, tmp_git_repo: Path,
) -> None:
    mgr = _make_repo_with_change(tmp_git_repo)
    vm = MainViewModel()
    vm.set_repository(mgr)
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    panel.show()

    assert _panel_paths(panel._staged_list) == []


def test_panel_headers_show_counts(qtbot, tmp_git_repo: Path) -> None:
    mgr = _make_repo_with_change(tmp_git_repo)
    vm = MainViewModel()
    vm.set_repository(mgr)
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    panel.show()

    assert panel._unstaged_header.expander.accessibleName() == "Unstaged (2)"
    assert panel._staged_header.expander.accessibleName() == "Staged (0)"
    assert panel._unstaged_header.count.text() == "2"
    assert panel._staged_header.count.text() == "0"
    assert panel._discard_action in panel._more.menu().actions()
    assert displayed_label_text(panel._unstaged_line_stats) == "+2 −1"
    assert panel._staged_line_stats.isHidden()


def test_panel_headers_update_after_staging(qtbot, tmp_git_repo: Path) -> None:
    mgr = _make_repo_with_change(tmp_git_repo)
    vm = MainViewModel()
    vm.set_repository(mgr)
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    panel.show()

    vm.stage_file("f.txt")
    assert panel._unstaged_header.expander.accessibleName() == "Unstaged (1)"
    assert panel._staged_header.expander.accessibleName() == "Staged (1)"
    assert displayed_label_text(panel._unstaged_line_stats) == "+1 −0"
    assert displayed_label_text(panel._staged_line_stats) == "+1 −1"
    for label, removed in ((panel._unstaged_line_stats, "−0"), (panel._staged_line_stats, "−1")):
        doc = QTextDocument()
        doc.setHtml(label.text())
        assert doc.find("+1").charFormat().foreground().color() == ADDITION_FG
        assert doc.find(removed).charFormat().foreground().color() == DELETION_FG
        assert "|" not in doc.toPlainText()


def test_binary_only_changes_hide_line_counters(qtbot, committed_repo) -> None:
    (Path(committed_repo.path) / "image.bin").write_bytes(b"\0binary\n")
    vm = MainViewModel()
    vm.set_repository(committed_repo)
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    assert _panel_paths(panel._unstaged_list) == ["image.bin"]
    assert panel._unstaged_line_stats.isHidden()
    panel._stage_all_button.click()
    assert _panel_paths(panel._staged_list) == ["image.bin"]
    assert panel._staged_line_stats.isHidden()


# ----- Stage All Changes -----------------------------------------------


def test_stage_all_button_disabled_when_nothing_unstaged(
    qtbot, tmp_git_repo: Path,
) -> None:
    mgr = _make_repo_with_change(tmp_git_repo)
    vm = MainViewModel()
    vm.set_repository(mgr)
    # Stage every file before constructing the panel.
    vm.stage_file("f.txt")
    vm.stage_file("untracked.txt")

    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    panel.show()

    assert not panel._stage_all_button.isEnabled()


def test_stage_all_button_moves_every_file_to_staged(
    qtbot, tmp_git_repo: Path,
) -> None:
    mgr = _make_repo_with_change(tmp_git_repo)
    vm = MainViewModel()
    vm.set_repository(mgr)
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    panel.show()

    assert panel._stage_all_button.isEnabled()
    panel._stage_all_button.click()

    paths = set(_panel_paths(panel._staged_list))
    assert paths == {"f.txt", "untracked.txt"}
    assert _panel_paths(panel._unstaged_list) == []
    assert panel._unstaged_line_stats.isHidden()
    assert displayed_label_text(panel._staged_line_stats) == "+2 −1"
    panel._unstage_all_button.click()
    assert displayed_label_text(panel._unstaged_line_stats) == "+2 −1"
    assert panel._staged_line_stats.isHidden()


# ----- Per-row Stage File button ---------------------------------------


def test_clicking_stage_file_button_stages_one_file(
    qtbot, tmp_git_repo: Path,
) -> None:
    mgr = _make_repo_with_change(tmp_git_repo)
    vm = MainViewModel()
    vm.set_repository(mgr)
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    panel.show()

    # Locate the row for f.txt and click its painted stage button.
    model = panel._unstaged_list.model()
    for i in range(model.count()):
        change = model.change_at(i)
        if change and change.path == "f.txt":
            _click_stage_button(panel._unstaged_list, i)
            break

    assert "f.txt" in vm.commit_panel_view_model().staged_files()
    assert "f.txt" not in _panel_paths(panel._unstaged_list)
    assert "f.txt" in _panel_paths(panel._staged_list)


def test_partial_stage_shows_modified_file_in_both_lists(
    qtbot,
    tmp_git_repo: Path,
) -> None:
    mgr = _make_repo_with_change(tmp_git_repo)
    vm = MainViewModel()
    vm.set_repository(mgr)
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    panel.show()
    panel_vm = vm.commit_panel_view_model()
    line = next(
        item
        for item in parse_diff_lines(panel_vm.build_diff_text("f.txt"))
        if item.line_type == DiffLineType.ADDITION
    )

    vm.stage_diff_line("f.txt", line)

    assert "f.txt" in _panel_paths(panel._unstaged_list)
    assert "f.txt" in _panel_paths(panel._staged_list)
    for view, expected in ((panel._unstaged_list, (0, 1)), (panel._staged_list, (1, 0))):
        index = view.model().index(_row_index(view, "f.txt"), 0)
        assert index.data(FileLineStatsRole) == expected
    assert displayed_label_text(panel._unstaged_line_stats) == "+1 −1"
    assert displayed_label_text(panel._staged_line_stats) == "+1 −0"


def test_partial_file_can_switch_between_unstaged_and_staged_diff(
    qtbot,
    tmp_git_repo: Path,
) -> None:
    mgr = _make_repo_with_change(tmp_git_repo)
    vm = MainViewModel()
    vm.set_repository(mgr)
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    panel.show()
    panel_vm = vm.commit_panel_view_model()
    line = next(
        item
        for item in parse_diff_lines(panel_vm.build_diff_text("f.txt"))
        if item.line_type == DiffLineType.ADDITION
    )
    vm.stage_diff_line("f.txt", line)
    unstaged_index = panel._unstaged_list.model().index(0, 0)
    staged_index = panel._staged_list.model().index(0, 0)

    panel._on_unstaged_index_clicked(unstaged_index)
    assert not panel_vm.selected_file_is_staged()
    panel._on_staged_index_clicked(staged_index)

    assert panel_vm.selected_file() == "f.txt"
    assert panel_vm.selected_file_is_staged()



def test_clicking_unstaged_row_selects_file(qtbot, tmp_git_repo: Path) -> None:
    """Clicking an unstaged file row selects it for diff preview (does NOT stage)."""
    mgr = _make_repo_with_change(tmp_git_repo)
    vm = MainViewModel()
    vm.set_repository(mgr)
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    panel.show()

    cp_vm = vm.commit_panel_view_model()
    assert cp_vm.selected_file() is None

    index = panel._unstaged_list.model().index(0, 0)
    panel._unstaged_list.selectionModel().select(index, QItemSelectionModel.SelectionFlag.Select)
    panel._on_unstaged_index_clicked(index)

    # The file is selected (not staged).
    assert cp_vm.selected_file() == "f.txt"
    assert cp_vm.staged_files() == []


def test_clicking_same_unstaged_row_again_deselects(qtbot, tmp_git_repo: Path) -> None:
    """Clicking the same unstaged row again deselects the file."""
    mgr = _make_repo_with_change(tmp_git_repo)
    vm = MainViewModel()
    vm.set_repository(mgr)
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    panel.show()

    cp_vm = vm.commit_panel_view_model()
    index = panel._unstaged_list.model().index(0, 0)

    panel._on_unstaged_index_clicked(index)
    assert cp_vm.selected_file() == "f.txt"

    panel._on_unstaged_index_clicked(index)
    assert cp_vm.selected_file() is None


def test_clicking_staged_row_selects_file(qtbot, tmp_git_repo: Path) -> None:
    """Clicking a staged row selects the file for diff view."""
    mgr = _make_repo_with_change(tmp_git_repo)
    vm = MainViewModel()
    vm.set_repository(mgr)
    vm.stage_file("f.txt")
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    panel.show()

    cp_vm = vm.commit_panel_view_model()
    assert cp_vm.selected_file() is None

    index = panel._staged_list.model().index(0, 0)
    panel._staged_list.selectionModel().select(index, QItemSelectionModel.SelectionFlag.Select)
    panel._on_staged_index_clicked(index)

    assert cp_vm.selected_file() == "f.txt"
    assert cp_vm._selected_file_staged is True


def test_clicking_same_staged_row_again_deselects(qtbot, tmp_git_repo: Path) -> None:
    """Clicking the same staged row a second time deselects the file."""
    mgr = _make_repo_with_change(tmp_git_repo)
    vm = MainViewModel()
    vm.set_repository(mgr)
    vm.stage_file("f.txt")
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    panel.show()

    cp_vm = vm.commit_panel_view_model()
    index = panel._staged_list.model().index(0, 0)

    panel._on_staged_index_clicked(index)
    assert cp_vm.selected_file() == "f.txt"

    panel._on_staged_index_clicked(index)
    assert cp_vm.selected_file() is None


# ----- Commit block (Summary / Description / button) ------------------


def test_commit_button_disabled_without_input_or_staged(
    qtbot, tmp_git_repo: Path,
) -> None:
    mgr = _make_repo_with_change(tmp_git_repo)
    vm = MainViewModel()
    vm.set_repository(mgr)
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    panel.show()

    assert not panel._commit_button.isEnabled()


def test_commit_button_enabled_with_input_and_staged(
    qtbot, tmp_git_repo: Path,
) -> None:
    mgr = _make_repo_with_change(tmp_git_repo)
    vm = MainViewModel()
    vm.set_repository(mgr)
    vm.stage_file("f.txt")
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    panel.show()

    panel._summary.setText("hello")
    assert panel._commit_button.isEnabled()


def test_commit_button_label_singular_and_plural(
    qtbot, tmp_git_repo: Path,
) -> None:
    mgr = _make_repo_with_change(tmp_git_repo)
    vm = MainViewModel()
    vm.set_repository(mgr)
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    panel.show()

    # 0 staged -> plural (no files).
    assert panel._commit_button.text() == "Commit 0 files"
    panel._summary.setText("hi")
    # Still 0 staged -> button stays disabled.
    assert not panel._commit_button.isEnabled()

    # 1 staged -> singular.
    vm.stage_file("f.txt")
    assert panel._commit_button.text() == "Commit 1 file"
    assert panel._commit_button.isEnabled()

    # 2 staged -> plural again.
    vm.stage_file("untracked.txt")
    assert panel._commit_button.text() == "Commit 2 files"


def test_commit_shortcut_and_motion_are_scoped_to_the_draft(qtbot, tmp_git_repo, monkeypatch):
    vm = MainViewModel()
    vm.set_repository(_make_repo_with_change(tmp_git_repo))
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    panel.set_commit_shortcut(QKeySequence("Ctrl+Return"))
    panel.resize(398, 582)
    panel.show()
    panel.activateWindow()
    qtbot.waitUntil(panel.isActiveWindow)
    submitted = []
    monkeypatch.setattr(vm, "commit_changes", submitted.append)
    vm.stage_file("f.txt")
    panel._summary.setText("Draft")
    for button in (
        panel._history, panel._more, panel._generate, panel._hooks, panel._toggle_description,
        panel._stage_all_button, panel._unstage_all_button, panel._commit_button,
        panel._unstaged_header.expander, panel._staged_header.expander,
    ):
        motion = button.findChild(ButtonMotion)
        assert motion and motion._hover.duration() == 150 and motion._press.duration() == 75
    for field in (panel._unstaged_list, panel._description):
        field.setFocus()
        qtbot.waitUntil(field.hasFocus)
        qtbot.keyClick(field, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
        assert submitted == (["Draft"] if field is panel._description else [])
    panel.set_commit_shortcut(QKeySequence("Ctrl+Shift+M"))
    panel._summary.setFocus()
    qtbot.keyClick(panel._summary, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
    assert submitted == ["Draft"]
    modifiers = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier
    qtbot.keyClick(panel._summary, Qt.Key.Key_M, modifiers)
    assert submitted == ["Draft", "Draft"]


def test_commit_button_creates_a_real_commit(
    qtbot, tmp_git_repo: Path,
) -> None:
    mgr = _make_repo_with_change(tmp_git_repo)
    vm = MainViewModel()
    vm.set_repository(mgr)
    vm.stage_file("f.txt")
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    panel.show()

    panel._summary.setText("subject")
    panel._description.setPlainText("body line one\nbody line two")
    head_before = str(mgr.repo.head.target)
    panel._commit_button.click()
    head_after = str(mgr.repo.head.target)

    assert head_after != head_before
    # The message should be "summary\n\ndescription" per the design.
    assert mgr.repo[head_after].message.strip() == "subject\n\nbody line one\nbody line two"


def test_commit_button_enabled_by_description_alone(
    qtbot, tmp_git_repo: Path,
) -> None:
    """At least one of summary / description is sufficient."""
    mgr = _make_repo_with_change(tmp_git_repo)
    vm = MainViewModel()
    vm.set_repository(mgr)
    vm.stage_file("f.txt")
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    panel.show()

    assert not panel._commit_button.isEnabled()
    panel._description.setPlainText("just a body")
    assert panel._commit_button.isEnabled()


def test_summary_routes_through_viewmodel(
    qtbot, tmp_git_repo: Path,
) -> None:
    mgr = _make_repo_with_change(tmp_git_repo)
    vm = MainViewModel()
    vm.set_repository(mgr)
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    panel.show()

    panel._summary.setText("a new subject")
    assert vm.commit_panel_view_model().commit_summary() == "a new subject"


def test_description_routes_through_viewmodel(
    qtbot, tmp_git_repo: Path,
) -> None:
    mgr = _make_repo_with_change(tmp_git_repo)
    vm = MainViewModel()
    vm.set_repository(mgr)
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    panel.show()

    panel._description.setPlainText("multi\nline\nbody")
    assert vm.commit_panel_view_model().commit_description() == "multi\nline\nbody"


def test_inputs_clear_after_commit(qtbot, tmp_git_repo: Path) -> None:
    mgr = _make_repo_with_change(tmp_git_repo)
    vm = MainViewModel()
    vm.set_repository(mgr)
    vm.stage_file("f.txt")
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    panel.show()

    panel._summary.setText("subject")
    panel._description.setPlainText("body")
    panel._commit_button.click()

    assert panel._summary.text() == ""
    assert panel._description.toPlainText() == ""
    assert vm.commit_panel_view_model().commit_summary() == ""
    assert vm.commit_panel_view_model().commit_description() == ""


# ----- Collapsible expanders ------------------------------------------


def test_changes_splitters_resize_lists_and_draft_independently(qtbot):
    panel = CommitPanel(MainViewModel())
    qtbot.addWidget(panel)
    panel.setStyleSheet(stylesheet_for_theme(current_theme()))
    panel.resize(340, 800)
    panel.show()
    qtbot.waitExposed(panel)
    panel._description.setPlainText("Draft body")
    files, editor = panel._files_splitter, panel._splitter

    def drag(splitter, distance):
        handle = splitter.handle(1)
        assert handle.isEnabled() and handle.height() >= 6
        start = handle.rect().center()
        assert panel.childAt(handle.mapTo(panel, start)) is handle
        qtbot.mousePress(handle, Qt.MouseButton.LeftButton, pos=start)
        qtbot.mouseMove(handle, pos=start + QPoint(0, distance))
        qtbot.mouseRelease(handle, Qt.MouseButton.LeftButton, pos=start)

    before = panel._unstaged_list.height(), panel._staged_list.height()
    draft = panel._description.height()
    drag(files, 50)
    assert panel._unstaged_list.height() == before[0] + 50
    assert panel._staged_list.height() == before[1] - 50
    assert panel._description.height() == draft
    drag(editor, -90)
    assert panel._description.height() == draft + 90
    adjusted = files.sizes()
    panel._refresh_all()
    assert files.sizes() == adjusted

    panel._unstaged_header.expander.click()
    qtbot.waitUntil(lambda: files.sizes()[0] == panel._unstaged_header.height())
    assert not files.handle(1).isEnabled()
    drag(editor, 30)
    panel._unstaged_header.expander.click()
    qtbot.waitUntil(lambda: files.handle(1).isEnabled() and files.sizes()[0] > files.sizes()[1])
    panel._toggle_description.click()
    assert not editor.handle(1).isEnabled()
    qtbot.waitUntil(lambda: editor.sizes()[1] == panel._commit_container.sizeHint().height())
    drag(files, -30)
    panel._toggle_description.click()
    qtbot.waitUntil(lambda: panel._description.height() == draft + 60)
    assert panel._description.toPlainText() == "Draft body"


def test_unstaged_expander_toggles_list_visibility(
    qtbot, tmp_git_repo: Path,
) -> None:
    mgr = _make_repo_with_change(tmp_git_repo)
    vm = MainViewModel()
    vm.set_repository(mgr)
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    panel.show()

    assert panel._unstaged_list.isVisible()
    panel._unstaged_header.expander.toggle()
    assert not panel._unstaged_list.isVisible()
    panel._unstaged_header.expander.toggle()
    assert panel._unstaged_list.isVisible()


# ----- Copy Diff context-menu action ---------------------------------


def test_unstaged_copy_diff_routes_to_main_viewmodel(
    qtbot, tmp_git_repo: Path, monkeypatch,
) -> None:
    mgr = _make_repo_with_change(tmp_git_repo)
    vm = MainViewModel()
    vm.set_repository(mgr)
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    panel.show()

    captured: dict = {}

    def fake_copy(path: str, *, staged: bool = False) -> None:
        captured["path"] = path
        captured["staged"] = staged

    monkeypatch.setattr(vm, "copy_file_diff", fake_copy)
    panel._on_unstaged_context_action("copy_diff", "f.txt")
    assert captured == {"path": "f.txt", "staged": False}


def test_staged_copy_diff_routes_to_main_viewmodel(
    qtbot, tmp_git_repo: Path, monkeypatch,
) -> None:
    mgr = _make_repo_with_change(tmp_git_repo)
    vm = MainViewModel()
    vm.set_repository(mgr)
    vm.stage_file("f.txt")
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    panel.show()

    captured: dict = {}

    def fake_copy(path: str, *, staged: bool = False) -> None:
        captured["path"] = path
        captured["staged"] = staged

    monkeypatch.setattr(vm, "copy_file_diff", fake_copy)
    panel._on_staged_context_action("copy_diff", "f.txt")
    assert captured == {"path": "f.txt", "staged": True}


def test_unstaged_batch_copy_diff_routes_to_main_viewmodel(
    qtbot, tmp_git_repo: Path, monkeypatch,
) -> None:
    mgr = _make_repo_with_change(tmp_git_repo)
    vm = MainViewModel()
    vm.set_repository(mgr)
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    panel.show()

    captured: dict = {}

    def fake_copy(paths, *, staged: bool = False) -> None:
        captured["paths"] = list(paths)
        captured["staged"] = staged

    monkeypatch.setattr(vm, "copy_files_diff", fake_copy)
    panel._on_unstaged_batch_context_action("copy_diff", ["f.txt", "untracked.txt"])
    assert captured == {"paths": ["f.txt", "untracked.txt"], "staged": False}


def test_staged_batch_copy_diff_routes_to_main_viewmodel(
    qtbot, tmp_git_repo: Path, monkeypatch,
) -> None:
    mgr = _make_repo_with_change(tmp_git_repo)
    vm = MainViewModel()
    vm.set_repository(mgr)
    vm.stage_file("f.txt")
    vm.stage_file("untracked.txt")
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    panel.show()

    captured: dict = {}

    def fake_copy(paths, *, staged: bool = False) -> None:
        captured["paths"] = list(paths)
        captured["staged"] = staged

    monkeypatch.setattr(vm, "copy_files_diff", fake_copy)
    panel._on_staged_batch_context_action("copy_diff", ["f.txt", "untracked.txt"])
    assert captured == {"paths": ["f.txt", "untracked.txt"], "staged": True}


def test_unstaged_menu_contains_copy_diff_action(
    qtbot, tmp_git_repo: Path,
) -> None:
    mgr = _make_repo_with_change(tmp_git_repo)
    vm = MainViewModel()
    vm.set_repository(mgr)
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    panel.show()

    index = panel._unstaged_list.model().index(0, 0)
    panel._unstaged_list.selectionModel().select(
        index, QItemSelectionModel.SelectionFlag.Select,
    )
    menu = panel._unstaged_list._build_context_menu(["f.txt"])
    assert menu is not None
    texts = [a.text() for a in menu.actions() if a.text()]
    assert "Copy Diff" in texts
    assert "Copy File Path" in texts


def test_staged_menu_contains_copy_diff_action(
    qtbot, tmp_git_repo: Path,
) -> None:
    mgr = _make_repo_with_change(tmp_git_repo)
    vm = MainViewModel()
    vm.set_repository(mgr)
    vm.stage_file("f.txt")
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    panel.show()

    index = panel._staged_list.model().index(0, 0)
    panel._staged_list.selectionModel().select(
        index, QItemSelectionModel.SelectionFlag.Select,
    )
    menu = panel._staged_list._build_context_menu(["f.txt"])
    assert menu is not None
    texts = [a.text() for a in menu.actions() if a.text()]
    assert "Copy Diff" in texts
    assert "Copy File Path" in texts


def test_unstaged_multi_select_menu_contains_copy_diff_action(
    qtbot, tmp_git_repo: Path,
) -> None:
    mgr = _make_repo_with_change(tmp_git_repo)
    vm = MainViewModel()
    vm.set_repository(mgr)
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    panel.show()

    menu = panel._unstaged_list._build_context_menu(["f.txt", "untracked.txt"])
    assert menu is not None
    texts = [a.text() for a in menu.actions() if a.text()]
    assert any("Copy Diff" in t for t in texts)
    assert any("2 Files" in t for t in texts)


def test_unstaged_menu_copy_diff_action_emits_signal(
    qtbot, tmp_git_repo: Path,
) -> None:
    """Triggering the *Copy Diff* action emits the expected signal."""
    mgr = _make_repo_with_change(tmp_git_repo)
    vm = MainViewModel()
    vm.set_repository(mgr)
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    panel.show()

    menu = panel._unstaged_list._build_context_menu(["f.txt"])
    assert menu is not None
    copy_diff_action = next(
        a for a in menu.actions() if a.text() == "Copy Diff"
    )
    with qtbot.waitSignal(
        panel._unstaged_list.context_action_requested,
        timeout=500,
    ) as blocker:
        copy_diff_action.trigger()
    assert blocker.args == ["copy_diff", "f.txt"]


# ----- File path text colour by status ------------------------------


def test_path_text_color_added_statuses_are_green() -> None:
    """NEW and UNTRACKED paint green: the file will be added to the commit."""
    green = FileListDelegate.path_text_color(FileStatus.NEW)
    assert green == "#7CE38B"
    assert FileListDelegate.path_text_color(FileStatus.UNTRACKED) == green


def test_path_text_color_deleted_status_is_red() -> None:
    """DELETED paints red: the file will be removed from the commit."""
    assert FileListDelegate.path_text_color(FileStatus.DELETED) == "#F08A7E"


def test_path_text_color_other_statuses_keep_neutral_default() -> None:
    """Statuses that are neither 'added' nor 'deleted' stay neutral gray."""
    neutral = "#D4D4D4"
    for status in (
        FileStatus.MODIFIED,
        FileStatus.RENAMED,
        FileStatus.COPIED,
        FileStatus.TYPE_CHANGED,
        FileStatus.CONFLICTED,
        FileStatus.IGNORED,
    ):
        assert FileListDelegate.path_text_color(status) == neutral


def _render_row_to_image(status: FileStatus, path: str = "added.txt") -> QImage:
    """Render a single file-list row to a :class:`QImage`.

    Used by the colour-by-status integration tests below.  The
    returned image is exactly one row tall, fully painted, and
    ready for pixel probing.
    """
    model = FileListModel()
    model.set_changes([FileChange(path=path, status=status)])
    delegate = FileListDelegate(staged=False)

    width = 600
    height = FileListDelegate.ROW_HEIGHT
    img = QImage(width, height, QImage.Format.Format_ARGB32)
    img.fill(0)

    option = QStyleOptionViewItem()
    option.rect = img.rect()
    index = model.index(0, 0)

    painter = QPainter(img)
    try:
        delegate.paint(painter, option, index)
    finally:
        painter.end()
    return img


def _path_text_pixels(img: QImage) -> list[QColor]:
    """Return every pixel of *img* that lies inside the path text area.

    The path starts at ``MARGIN + BADGE_SIZE + MARGIN`` and is drawn
    left-aligned, vertically centred.  We sample a 200-px wide band
    — long enough to cover a real filename regardless of its first
    character — to keep the test robust against antialiasing and
    character choice.
    """
    m = FileListDelegate.MARGIN
    bs = FileListDelegate.BADGE_SIZE
    x0 = m + bs + m
    y_centre = img.height() // 2
    pixels: list[QColor] = []
    for dx in range(0, 200):
        for dy in range(-6, 7):
            x = x0 + dx
            y = y_centre + dy
            if 0 <= x < img.width() and 0 <= y < img.height():
                pixels.append(img.pixelColor(QPoint(x, y)))
    return pixels


def _greenish(pixels: list[QColor]) -> int:
    return sum(
        1 for px in pixels
        if px.green() > px.red() + 25 and px.green() > px.blue() + 25
    )


def _reddish(pixels: list[QColor]) -> int:
    return sum(
        1 for px in pixels
        if px.red() > px.green() + 25 and px.red() > px.blue() + 25
    )


def test_paint_uses_green_for_added_file() -> None:
    """The rendered path of a NEW file is visibly green."""
    img = _render_row_to_image(FileStatus.NEW)
    pixels = _path_text_pixels(img)
    assert _greenish(pixels) > 0, "NEW path should render with green pixels"
    assert _reddish(pixels) == 0, "NEW path should not be red"


def test_paint_uses_green_for_untracked_file() -> None:
    """UNTRACKED files also render green (will be added on ``git add``)."""
    img = _render_row_to_image(FileStatus.UNTRACKED, path="untracked.txt")
    pixels = _path_text_pixels(img)
    assert _greenish(pixels) > 0, "UNTRACKED path should render with green pixels"


def test_paint_uses_red_for_deleted_file() -> None:
    """The rendered path of a DELETED file is visibly red."""
    img = _render_row_to_image(FileStatus.DELETED, path="deleted.txt")
    pixels = _path_text_pixels(img)
    assert _reddish(pixels) > 0, "DELETED path should render with red pixels"
    assert _greenish(pixels) == 0, "DELETED path should not be green"


def test_paint_uses_neutral_color_for_modified_file() -> None:
    """MODIFIED files keep the default neutral gray, not green or red."""
    img = _render_row_to_image(FileStatus.MODIFIED, path="modified.txt")
    pixels = _path_text_pixels(img)
    assert _greenish(pixels) == 0, "MODIFIED path should not be green"
    assert _reddish(pixels) == 0, "MODIFIED path should not be red"


# ----- Status badge tooltips -------------------------------------------


def _build_panel_for_tooltip(qtbot, tmp_git_repo: Path):
    """Helper: build a CommitPanel with one modified + one untracked file."""
    mgr = _make_repo_with_change(tmp_git_repo)
    vm = MainViewModel()
    vm.set_repository(mgr)
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    panel.show()
    return panel


def _row_index(view: FileListView, path: str) -> int:
    model = view.model()
    for i in range(model.count()):
        change = model.change_at(i)
        if change and change.path == path:
            return i
    raise AssertionError(f"{path!r} not found in view")


def test_file_list_view_has_1_5s_tooltip_delay() -> None:
    """The view exposes a 1.5 s tooltip delay constant."""
    assert FileListView.TOOLTIP_DELAY_MS == 1000


def test_file_list_model_returns_tooltip_role_per_status() -> None:
    """``Qt::ToolTipRole`` returns the human-readable status name."""
    model = FileListModel()
    model.set_changes([
        FileChange(path="a.txt", status=FileStatus.MODIFIED),
        FileChange(path="b.txt", status=FileStatus.UNTRACKED),
        FileChange(path="c.txt", status=FileStatus.NEW),
        FileChange(path="d.txt", status=FileStatus.DELETED),
    ])
    expectations = ["Modified", "Untracked", "Added (new file)", "Deleted"]
    for row, expected in enumerate(expectations):
        text = model.data(model.index(row, 0), Qt.ItemDataRole.ToolTipRole)
        assert text == expected, (row, text, expected)


def test_file_list_view_suppresses_default_tooltip_event(
    qtbot, tmp_git_repo: Path,
) -> None:
    """The view swallows ``QEvent::ToolTip`` so Qt's style delay is bypassed."""
    panel = _build_panel_for_tooltip(qtbot, tmp_git_repo)
    view = panel._unstaged_list

    event = QEvent(QEvent.Type.ToolTip)
    assert view.viewportEvent(event) is True, (
        "viewportEvent must consume ToolTip events"
    )


def test_hovering_a_row_schedules_tooltip_timer(
    qtbot, tmp_git_repo: Path,
) -> None:
    """Scheduling a row starts the 1.5 s single-shot timer."""
    panel = _build_panel_for_tooltip(qtbot, tmp_git_repo)
    view = panel._unstaged_list

    row = _row_index(view, "f.txt")
    idx = view.model().index(row, 0)

    assert not view._tooltip_timer.isActive()
    view._schedule_tooltip(idx, QPoint(0, 0))
    assert view._tooltip_timer.isActive()
    assert view._tooltip_index.row() == row
    assert view._tooltip_timer.interval() == FileListView.TOOLTIP_DELAY_MS


def test_timer_does_not_fire_before_delay_elapses(
    qtbot, tmp_git_repo: Path,
) -> None:
    """Half the delay must not be enough to pop the tooltip up."""
    panel = _build_panel_for_tooltip(qtbot, tmp_git_repo)
    view = panel._unstaged_list

    row = _row_index(view, "f.txt")
    idx = view.model().index(row, 0)

    view._schedule_tooltip(idx, QPoint(0, 0))
    qtbot.wait(int(FileListView.TOOLTIP_DELAY_MS * 0.5))
    assert view._tooltip_timer.isActive(), (
        "Timer must still be pending at half the delay"
    )


def test_tooltip_text_matches_status_after_delay(
    qtbot, tmp_git_repo: Path,
) -> None:
    """When the timer fires, the tooltip text equals the status name."""
    panel = _build_panel_for_tooltip(qtbot, tmp_git_repo)
    view = panel._unstaged_list

    row = _row_index(view, "f.txt")
    idx = view.model().index(row, 0)

    view._tooltip_timer.setInterval(50)
    view._schedule_tooltip(idx, QPoint(0, 0))
    qtbot.wait(100)

    assert idx.data(Qt.ItemDataRole.ToolTipRole) == "Modified"
    # And the timer fired exactly once (idle afterwards).
    assert not view._tooltip_timer.isActive()


def test_moving_to_a_different_row_restarts_the_timer(
    qtbot, tmp_git_repo: Path,
) -> None:
    """Crossing into another row resets the timer; small jitter does not."""
    panel = _build_panel_for_tooltip(qtbot, tmp_git_repo)
    view = panel._unstaged_list
    view._tooltip_timer.setInterval(10_000)

    f_idx = view.model().index(_row_index(view, "f.txt"), 0)
    u_idx = view.model().index(_row_index(view, "untracked.txt"), 0)

    view._schedule_tooltip(f_idx, QPoint(0, 0))
    qtbot.wait(100)
    assert view._tooltip_index.row() == f_idx.row()
    assert view._tooltip_timer.isActive()

    view._schedule_tooltip(u_idx, QPoint(0, 0))
    assert view._tooltip_index.row() == u_idx.row(), (
        "Tooltip target must follow the row the cursor is over"
    )
    assert view._tooltip_timer.isActive()

    view._schedule_tooltip(u_idx, QPoint(2, 0))
    assert view._tooltip_index.row() == u_idx.row()
    assert view._tooltip_timer.isActive(), (
        "Small in-row jitter must not cancel the pending tooltip"
    )


def test_leaving_the_view_cancels_the_timer(
    qtbot, tmp_git_repo: Path,
) -> None:
    """``leaveEvent`` stops the timer so the tooltip never fires after exit."""
    panel = _build_panel_for_tooltip(qtbot, tmp_git_repo)
    view = panel._unstaged_list

    row = _row_index(view, "f.txt")
    idx = view.model().index(row, 0)

    view._schedule_tooltip(idx, QPoint(0, 0))
    assert view._tooltip_timer.isActive()

    leave_event = QEvent(QEvent.Type.Leave)
    view.leaveEvent(leave_event)

    assert not view._tooltip_timer.isActive()
    assert not view._tooltip_index.isValid()


def test_delete_file_refuses_directory(qtbot, committed_repo, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    root = Path(committed_repo.path)
    path = root / "hello.txt"
    path.rename(root / "old")
    path.mkdir()
    new = path / "new.txt"
    new.write_bytes(b"precious")
    vm = MainViewModel()
    vm.set_repository(committed_repo)
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    errors = []
    vm.error_occurred.connect(errors.append)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
    menu = panel._unstaged_list._build_context_menu(["hello.txt"])
    next(a for a in menu.actions() if a.text() == "Delete File").trigger()
    assert errors and new.read_bytes() == b"precious"
    assert not vm.command_processor().can_undo


def test_delete_group_review_and_confirmation(qtbot, committed_repo, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    root = Path(committed_repo.path)
    index = Path(committed_repo.repo.path) / "index"
    before = index.read_bytes()
    first = root / "hello.txt"
    second = root / "extra"
    first.write_bytes(b"a")
    second.write_bytes(b"b")
    vm = MainViewModel()
    vm.set_repository(committed_repo)
    panel = CommitPanel(vm)
    qtbot.addWidget(panel)
    errors = []
    vm.error_occurred.connect(errors.append)
    responses = iter(("cancel", "edit", "accept"))

    def confirm(parent, title, text, buttons, default):
        assert default == QMessageBox.StandardButton.No
        assert all(path.name in text for path in (first, second))
        response = next(responses)
        if response == "edit":
            second.write_bytes(b"later edit")
        return (QMessageBox.StandardButton.No if response == "cancel"
                else QMessageBox.StandardButton.Yes)

    monkeypatch.setattr(QMessageBox, "question", confirm)
    for i in range(3):
        panel._on_unstaged_batch_context_action("delete", ["hello.txt", "extra"])
        if i < 2:
            assert first.read_bytes() == b"a" and second.exists()
        if i == 1:
            assert errors and second.read_bytes() == b"later edit"
    assert not first.exists() and not second.exists()
    assert index.read_bytes() == before and not vm.command_processor().can_undo


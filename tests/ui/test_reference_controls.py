"""Interactions with the pinned branch header and the tree's painted buttons."""
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QAbstractAnimation, QPoint, Qt
from src.ui.widgets.branch_drag import LOCAL_BRANCH
from src.ui.widgets.button_motion import ButtonMotion
from src.ui.widgets.left_panel import LeftPanel
from src.ui.widgets.reference_tree import _ROLE_COUNT
from src.viewmodels.main_viewmodel import MainViewModel


@pytest.fixture
def tree(qtbot, committed_repo):
    repo = committed_repo.repo
    repo.create_branch("feature/one", repo.head.peel())
    repo.create_branch("feature/two", repo.head.peel())
    vm = MainViewModel(auto_fetch_enabled=False)
    panel = LeftPanel(vm.branch_panel_view_model(), vm)
    qtbot.addWidget(panel)
    vm.set_repository(committed_repo)
    panel.resize(320, 420)
    panel.show()
    qtbot.waitExposed(panel)
    return panel, vm


def _leaf(panel, name="feature/one"):
    return panel._find_child(panel._group_local, LOCAL_BRANCH, name)


def test_pinned_header_create_cancel_and_undo(qtbot, tree, committed_repo):
    panel, vm = tree
    header = panel._bar
    height = panel.header().height()
    for button in (header.fold, header.add):
        assert button.findChild(ButtonMotion)
        assert button.toolTip()
    assert header.add.isEnabled()
    header.add.click()
    qtbot.waitUntil(header.editor.isVisible)
    assert panel.header().height() > height
    header.editor.setText("cancelled")
    qtbot.keyClick(header.editor, Qt.Key.Key_Escape)
    assert not header.editor.isVisible()
    assert panel.header().height() == height
    assert "cancelled" not in committed_repo.repo.branches.local

    header.add.click()
    header.editor.setText("release/checkout")
    vm.branch_panel_view_model().refresh()
    assert header.editor.text() == "release/checkout"
    head = committed_repo.repo.head.name
    qtbot.keyClick(header.editor, Qt.Key.Key_Return)
    assert not header.editor.isVisible()
    assert _leaf(panel, "release/checkout").parent().text(0) == "release"
    assert committed_repo.repo.head.name == head
    vm.undo()
    assert _leaf(panel, "release/checkout") is None


def test_fold_and_refresh_respect_user_closed_ancestors(tree):
    panel, vm = tree
    panel.setAnimated(False)
    item = _leaf(panel)
    assert item.parent().data(0, _ROLE_COUNT) == 2
    assert panel._group_local.data(0, _ROLE_COUNT) == 3
    panel.setFocus()
    panel.setCurrentItem(item)
    item.parent().setExpanded(False)
    vm.branch_panel_view_model().refresh()
    assert _leaf(panel).isSelected()
    assert not _leaf(panel).parent().isExpanded()
    panel._bar.fold.click()
    assert not any(i.isExpanded() for i in panel._sections())
    assert panel._bar.fold.toolTip() == "Expand groups"
    vm.branch_panel_view_model().refresh()
    assert not panel._group_local.isExpanded()
    panel._bar.fold.click()
    assert panel._group_local.isExpanded()
    assert _leaf(panel).parent().isExpanded()
    assert not panel._group_worktrees.isExpanded()
    assert not panel._group_submodules.isExpanded()


@pytest.mark.parametrize("mode", ["flat", "folders"])
def test_star_uses_full_name_without_changing_selection(qtbot, tree, mode, monkeypatch):
    panel, vm = tree
    panel.set_branch_view_mode(mode)
    model = vm.branch_panel_view_model()
    focus = Mock()
    monkeypatch.setattr(panel, "_focus_ref_on_graph", focus)
    selected = _leaf(panel, "feature/two")
    panel.setCurrentItem(selected)
    leaf = _leaf(panel)
    button = panel.itemDelegate().star_rect(panel.visualItemRect(leaf))
    point = button.center()
    view = panel.viewport()
    qtbot.mousePress(view, Qt.MouseButton.LeftButton, pos=point)
    qtbot.mouseRelease(view, Qt.MouseButton.LeftButton, pos=point - QPoint(55, 0))
    assert not model.is_favorite("feature/one")
    qtbot.mouseClick(view, Qt.MouseButton.LeftButton, pos=point)
    assert model.is_favorite("feature/one")
    assert not model.is_favorite("feature/two")
    assert panel.currentItem() is selected
    focus.assert_not_called()
    panel.setCurrentItem(leaf)
    qtbot.keyClick(panel, Qt.Key.Key_Space)
    assert not model.is_favorite("feature/one")


def test_feedback_is_shared_and_stops_on_hide(qtbot, tree):
    panel, _ = tree
    delegate = panel.itemDelegate()
    view = panel.viewport()
    point = delegate.star_rect(panel.visualItemRect(_leaf(panel))).center()
    qtbot.mouseMove(panel.windowHandle(), view.mapTo(panel, point))
    qtbot.waitUntil(lambda: delegate._highlight.currentValue() > 0)
    assert delegate._hover.duration() == delegate._highlight.duration() == 150
    assert delegate._press.duration() == 75
    qtbot.mousePress(view, Qt.MouseButton.LeftButton, pos=point)
    qtbot.waitUntil(lambda: delegate._press.currentValue() > 0)
    qtbot.mouseRelease(view, Qt.MouseButton.LeftButton, pos=point)
    panel.hide()
    for effect in (delegate._hover, delegate._highlight, delegate._press):
        assert effect.currentValue() == 0
        assert effect.state() == QAbstractAnimation.State.Stopped

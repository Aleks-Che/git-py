"""Icon actions, responsive grouping and pointer feedback in the text diff."""
from itertools import pairwise

import pytest
from PySide6.QtCore import QAbstractAnimation, QPoint, QRect, Qt
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import QStyle, QToolButton
from src.ui.widgets.button_motion import ButtonMotion
from src.ui.widgets.diff_view_widget import DiffViewWidget


@pytest.fixture
def view(qtbot):
    widget = DiffViewWidget()
    qtbot.addWidget(widget)
    widget.set_edit_available(True)
    widget.set_history_available(True)
    widget.set_diff("@@ -1 +1 @@\n-old\n+new\n")
    widget.resize(564, 320)
    widget.show()
    qtbot.waitExposed(widget)
    return widget


def test_icons_keep_action_names_tooltips_and_keyboard_focus(view):
    shortcut = QKeySequence("Ctrl+Shift+S")
    view.set_save_shortcut(shortcut)
    actions = {
        view._changes_button: "Changes only", view._document_button: "Full document",
        view._unified_button: "Unified", view._split_button: "Split",
        view._whitespace_button: "Ignore spaces", view._edit_button: "Edit",
        view._history_button: "History / Blame", view._prev_button: "Previous change",
        view._next_button: "Next change", view._save_button: "Save", view._cancel_button: "Cancel",
    }
    for button, label in actions.items():
        assert isinstance(button, QToolButton) and not button.icon().isNull()
        assert button.toolButtonStyle() == Qt.ToolButtonStyle.ToolButtonIconOnly
        assert button.accessibleName() == label and label in button.toolTip()
        assert button.focusPolicy() & Qt.FocusPolicy.TabFocus
        assert button.findChild(ButtonMotion) is not None
    assert shortcut.toString(QKeySequence.SequenceFormat.NativeText) in view._save_button.toolTip()
    assert "line actions" in view._whitespace_button.toolTip().lower()


def test_read_only_file_keeps_the_disabled_pencil_with_a_reason(view, qapp):
    edit = view._edit_button
    before = edit.mapTo(view, QPoint())
    view.set_edit_available(False)
    view.set_edit_state(False, False, False, False)
    qapp.processEvents()
    assert edit.isVisible() and not edit.isEnabled()
    assert "read-only" in edit.toolTip() and edit.mapTo(view, QPoint()) == before
    view.set_edit_state(False, False, False, True)
    view.set_edit_available(True)
    assert not edit.isEnabled() and "wait" in edit.toolTip()
    view.set_edit_state(False, False, False, False)
    assert edit.isEnabled() and "working file" in edit.toolTip()


def test_change_counter_does_not_move_arrows_across_digit_boundaries(view, qapp):
    view.set_diff("@@ -1,24 +1,24 @@\n" + "-old\n+new\n context\n" * 12)
    for _ in range(9):
        view.next_change()
    qapp.processEvents()
    assert view._change_label.text() == "9 / 12"
    arrows = (view._prev_button, view._next_button)
    before = [arrow.mapTo(view, QPoint()) for arrow in arrows]
    view._next_button.click()
    qapp.processEvents()
    assert view._change_label.text() == "10 / 12"
    assert [arrow.mapTo(view, QPoint()) for arrow in arrows] == before


def _check_row(view, controls):
    assert all(c.isVisible() for c in controls)
    rects = [QRect(c.mapTo(view, QPoint()), c.size()) for c in controls]
    assert all(view.rect().contains(r) for r in rects)
    assert all(a.right() < b.left() for a, b in pairwise(rects))
    assert all(abs(r.center().y() - rects[0].center().y()) <= 1 for r in rects)
    bounds = rects[0].united(rects[-1])
    assert abs(bounds.center().x() - view.rect().center().x()) <= 1
    return bounds


def test_toolbar_wraps_between_groups_and_restores_after_editing(view, qapp):
    modes = [view._changes_button, view._document_button]
    review = [view._unified_button, view._split_button, view._whitespace_button]
    files = [view._edit_button, view._history_button]
    navigation = [view._prev_button, view._change_label, view._next_button]
    _check_row(view, modes + review + files + navigation)
    view.resize(320, 320)
    qapp.processEvents()
    assert view.width() == 320
    top = _check_row(view, modes + review)
    bottom = _check_row(view, files + navigation)
    assert top.bottom() < bottom.top()
    assert view._change_label.text().endswith(" / 1")
    view.set_edit_state(True, True, False, False)
    qapp.processEvents()
    assert not any(c.isVisible() for c in review + navigation)
    editing = [view._edit_button, view._save_button, view._cancel_button, view._history_button]
    _check_row(view, modes + editing)
    view.set_edit_state(False, False, False, False)
    view.resize(564, 320)
    qapp.processEvents()
    assert not view._save_button.isVisible() and not view._cancel_button.isVisible()
    _check_row(view, modes + review + files + navigation)


def test_hover_reverses_and_press_switches_layout_without_moving_button(view, qtbot):
    button = view._split_button
    motion = button.findChild(ButtonMotion)
    position = button.mapTo(view, button.rect().center())
    qtbot.mouseMove(view.windowHandle(), QPoint(5, 5))
    idle = button.grab().toImage()
    qtbot.mouseMove(view.windowHandle(), position)
    if button.style().styleHint(QStyle.StyleHint.SH_Widget_Animation_Duration, None, button):
        hover = motion._hover
        hover.setCurrentTime(hover.duration() // 2)
        assert button.grab().toImage() != idle
        qtbot.mouseMove(view.windowHandle(), QPoint(5, 5))
        assert hover.direction() == QAbstractAnimation.Direction.Backward
        assert 0 < hover.currentValue() < 1
        qtbot.mouseMove(view.windowHandle(), position)
    qtbot.waitUntil(lambda: motion._hover.currentValue() == 1)
    hovered = button.grab().toImage()
    calls = []
    view.split_changed.connect(calls.append)
    qtbot.mousePress(button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: motion._press.currentValue() == 1)
    assert button.grab().toImage() != hovered
    qtbot.mouseRelease(button, Qt.MouseButton.LeftButton)
    assert calls == [True] and button.isChecked()
    qtbot.waitUntil(lambda: motion._press.currentValue() == 0)
    assert button.mapTo(view, button.rect().center()) == position
    # The opaque selection must not cover the animated hover feedback.
    selected_hover = button.grab().toImage()
    qtbot.mouseMove(view.windowHandle(), QPoint(5, 5))
    qtbot.waitUntil(lambda: motion._hover.currentValue() == 0)
    assert button.grab().toImage() != selected_hover

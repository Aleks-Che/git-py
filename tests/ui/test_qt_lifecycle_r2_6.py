"""Stage R2.6 — Qt lifecycle regression tests (H13/H14/H15/H16/M13/M14/M23)."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]


def test_branch_popup_uses_wa_delete_on_close_true() -> None:
    """BranchStackPopup is configured with ``Qt.WA_DeleteOnClose = True``."""
    src = (_REPO_ROOT / "src" / "ui" / "widgets" / "graph_panel.py").read_text()
    # Match: any setAttribute(...WA_DeleteOnClose, True...) inside
    # BranchStackPopup class body. The flag may be referenced as
    # ``Qt.WA_DeleteOnClose`` or ``Qt.WidgetAttribute.WA_DeleteOnClose``.
    class_match = re.search(r"class\s+BranchStackPopup\b.*?\n(?=\S)", src, re.DOTALL)
    assert class_match, "Could not find class BranchStackPopup"
    body = class_match.group(0)
    pattern = re.compile(
        r"setAttribute\(\s*(?:Qt\.WA_DeleteOnClose|Qt\.WidgetAttribute\.WA_DeleteOnClose)\s*,\s*True\s*\)"
    )
    assert pattern.search(body), (
        f"BranchStackPopup should setAttribute(WA_DeleteOnClose, True) (H13). Body: {body[:400]}"
    )


def test_left_panel_drop_uses_exec_with_viewport() -> None:
    """Drop-menu in left_panel.py uses ``QMenu.exec`` (not popup) and
    routes through ``viewport().mapToGlobal`` (H15)."""
    src = (_REPO_ROOT / "src" / "ui" / "widgets" / "left_panel.py").read_text()
    # Find a QMenu.exec(...) call with viewport().mapToGlobal(...)
    pattern_exec = re.compile(
        r"\.exec\(\s*[^)]*viewport\(\)\.mapToGlobal\(", re.DOTALL,
    )
    pattern_popup = re.compile(r"\.popup\(", re.DOTALL)
    assert pattern_exec.search(src), (
        "left_panel should call menu.exec(viewport().mapToGlobal(...)) (H15)."
    )
    # The original raw `.popup(` should NOT be used in the drop path.
    # (We allow `.popup(` if it's used for `.setPopupMode(...)`; the
    # `popup` call form (no parens to setPopupMode) must be absent.
    matches = pattern_popup.findall(src)
    bad = [m for m in matches if "setPopupMode" not in m]
    assert not bad, f"left_panel still has QMenu.popup() calls: {bad}"


def test_repo_bar_widget_no_saved_tab_index_attribute() -> None:
    """repo_bar_widget.py must not store tab_index in _CloseTabButton
    (H16 — close handler must resolve index via tabAt).
    """
    src = (_REPO_ROOT / "src" / "ui" / "widgets" / "repo_bar_widget.py").read_text()
    pattern = re.compile(r"_tab_index", re.DOTALL)
    matches = pattern.findall(src)
    assert not matches, (
        f"repo_bar_widget should not reference _tab_index anywhere "
        f"(must use tabAt on click): {matches}"
    )


@pytest.mark.parametrize("split", [False, True])
def test_diff_view_scroll_uses_current_document_on_tick(qtbot, split) -> None:
    """M23. A pending centre-on-change must not use a cursor from the old patch."""
    from src.ui.widgets.diff_view_widget import DiffViewMode, DiffViewWidget

    view = DiffViewWidget()
    qtbot.addWidget(view)
    view.resize(720, 300)
    view.show()
    qtbot.waitExposed(view)
    view.set_split_enabled(split)
    view.set_view_mode(DiffViewMode.FULL_DOCUMENT)
    view.set_diff("@@ -1 +1 @@\n" + " context\n" * 180 + "-old\n+obsolete\n")
    assert view._center_timer.isActive()
    view.set_diff("@@ -1 +1 @@\n" + " context\n" * 34 + "-now\n+current\n")
    editor = view._split.right if split else view._editor
    qtbot.waitUntil(lambda: not view._center_timer.isActive())
    assert editor.textCursor().block().text() == ("+current" if split else "-now")
    assert editor.viewport().rect().intersects(editor.cursorRect())
    view.set_diff("@@ -1 +1 @@\n-old\n+gone\n")
    view.clear()
    assert not view._center_timer.isActive()
    assert not editor.toPlainText()

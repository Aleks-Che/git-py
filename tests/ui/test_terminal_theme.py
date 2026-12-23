"""Preserve output, commands in progress and history selection across palette changes."""
import pytest
from PySide6.QtCore import QProcess
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import QTreeWidgetItem
from src.ui.widgets.action_history_widget import ActionHistoryWidget
from src.ui.widgets.terminal_widget import TerminalWidget, _ansi_to_html, ansi_palette
from src.utils.theme import DARK_THEME, LIGHT_THEME, apply_theme, contrast_text, current_theme


@pytest.fixture(autouse=True)
def restore_theme(qapp):
    theme, palette, sheet = current_theme(), qapp.palette(), qapp.styleSheet()
    yield
    apply_theme(qapp, theme)
    qapp.setStyleSheet(sheet)
    qapp.setPalette(palette)


def test_ansi_output_recoloured_in_place_without_a_shell(qapp, qtbot):
    apply_theme(qapp, DARK_THEME)
    terminal = TerminalWidget()
    qtbot.addWidget(terminal)
    terminal.resize(640, 210)
    terminal.show()
    terminal._input.setText("echo <b>literal</b> & exit")
    terminal._input.returnPressed.emit()
    output = terminal._output
    document = output.document()
    sample = "😀 \x1b[31mred\x1b[0m \x1b[1;92mbold\x1b[0m \x1b[43mhighlight\x1b[0m"
    sample += " \x1b[34;43mpaired\x1b[0m"
    terminal._append_html(_ansi_to_html(sample, DARK_THEME) + "<br>body<br>" * 80)
    qtbot.waitExposed(terminal)
    original = output.toPlainText()
    assert "echo <b>literal</b> & exit" in original
    output.setTextCursor(document.find("bold"))
    output.verticalScrollBar().setValue(80)
    for theme in (DARK_THEME, LIGHT_THEME, DARK_THEME):
        apply_theme(qapp, theme)
        qapp.processEvents()
        colours = ansi_palette(theme)
        assert terminal._process is None and output.document() is document
        assert original == output.toPlainText()
        assert output.verticalScrollBar().value() == 80
        assert output.textCursor().selectedText() == "bold"
        assert document.find("red").charFormat().foreground().color() == QColor(colours[1])
        bold = document.find("bold").charFormat()
        assert bold.foreground().color() == QColor(colours[10])
        assert bold.fontWeight() == QFont.Weight.Bold
        mark = document.find("highlight").charFormat()
        assert mark.background().color() == QColor(colours[3])
        assert mark.foreground().color() == QColor(contrast_text(colours[3]))
        paired = document.find("paired").charFormat()
        assert paired.background().color() == QColor(colours[3])
        assert paired.foreground().color() == QColor(colours[4])
        hint = document.find("no shell running").charFormat()
        assert hint.foreground().color() == QColor(theme.text_dim)
        assert theme.border in terminal._input.styleSheet()
        assert theme.bg in output.styleSheet()


def test_switch_keeps_running_process_and_partially_typed_command(qapp, qtbot, tmp_path):
    apply_theme(qapp, LIGHT_THEME)
    terminal = TerminalWidget()
    qtbot.addWidget(terminal)
    terminal.set_repo_path(str(tmp_path))
    terminal._input.setText("echo running-palette-check")
    terminal._input.returnPressed.emit()
    shell = terminal._process
    try:
        qtbot.waitUntil(
            lambda: terminal._output.toPlainText().count("running-palette-check") >= 2,
            timeout=5000,
        )
        pid = shell.processId()
        terminal._input.setText("echo ")
        terminal._input.insert("still-running")
        terminal._input.setSelection(5, 5)
        activity = []
        terminal.shell_active_changed.connect(activity.append)
        apply_theme(qapp, DARK_THEME)
        qapp.processEvents()
        assert terminal._process is shell and shell.processId() == pid and not activity
        assert terminal._input.text() == "echo still-running"
        assert terminal._input.selectedText() == "still" and terminal._input.isUndoAvailable()
        prompt = terminal._output.document().find("echo running-palette-check")
        assert prompt.charFormat().foreground().color() == QColor(DARK_THEME.link)
        terminal._input.returnPressed.emit()
        qtbot.waitUntil(lambda: terminal._output.toPlainText().count("still-running") >= 2)
    finally:
        if shell.state() != QProcess.ProcessState.NotRunning:
            with qtbot.waitSignal(shell.finished, timeout=5000):
                terminal.close()


def test_history_updates_section_colours_without_rebuilding_tree(qapp, qtbot):
    apply_theme(qapp, LIGHT_THEME)
    history = ActionHistoryWidget()
    qtbot.addWidget(history)
    history.resize(520, 200)
    for n in range(50):
        QTreeWidgetItem(history._applied_root, [f"Action {n}"])
    history._tree.expandAll()
    history.show()
    qtbot.waitExposed(history)
    selection = history._applied_root.child(29)
    history._tree.setCurrentItem(selection)
    top = history._tree.verticalScrollBar().value()
    for theme in (LIGHT_THEME, DARK_THEME):
        apply_theme(qapp, theme)
        qapp.processEvents()
        assert history._tree.selectedItems() == [selection]
        assert history._tree.verticalScrollBar().value() == top
        for root in (history._applied_root, history._undone_root):
            assert root.foreground(0).color() == QColor(theme.text_dim)

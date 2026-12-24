"""Embedded terminal panel (Stage 7).

Runs a shell (:file:`cmd.exe` on Windows, ``/bin/bash`` on POSIX) via
:class:`QProcess` in the repository root so the user can interact with
Git through the CLI directly.

Structure: a read-only :class:`QTextEdit` for output on top, a
single-line :class:`QLineEdit` for input on the bottom.

ANSI escape codes (SGR sequences) are parsed into HTML spans. Palette
changes recolour the existing document in place, keeping the session
and any partially typed command intact.

Lifecycle: the process starts on the first command and stops when
the repository changes or the terminal is closed. Merely displaying
a repository must not launch a shell: its working directory prevents
external directory renames on Windows. Hiding a running terminal keeps
the session and any user-started command alive.
"""
from __future__ import annotations

import os
import re
import sys
from html import escape

from PySide6.QtCore import QProcess, Qt, Signal
from PySide6.QtGui import QColor, QFont, QTextCursor
from PySide6.QtWidgets import (
    QLineEdit,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from src.utils.theme import Theme, contrast_text, current_theme, watch_theme


def ansi_palette(theme: Theme) -> tuple[str, ...]:
    """ANSI indices 0–7 (normal) and 8–15 (bright) on the current terminal surface."""
    if theme.name == "light":
        return (
            theme.text, "#A22832", "#146537", "#7B5600", "#1E56A3", "#76349D", "#006779",
            theme.text, theme.text_dim, "#BF1F29", "#157414", "#97440A", "#155DC0",
            "#872CB7", "#006A88", theme.text,
        )
    return (
        theme.text, "#E8685A", "#3FB950", "#F5B947", "#5B8FF9", "#A371F7", "#43BCCD",
        theme.text, theme.text_dim, "#FF6B6B", "#56D364", "#F0883E", "#79C0FF",
        "#D2A8FF", "#56D4DD", theme.text,
    )


def _sgr_style(code: int, palette: tuple[str, ...], has_foreground: bool) -> str:
    if code == 1:
        return "font-weight: bold;"
    if 30 <= code <= 37:
        return f"color: {palette[code - 30]};"
    if 90 <= code <= 97:
        return f"color: {palette[code - 90 + 8]};"
    if 40 <= code <= 47:
        colour = palette[code - 40]
        ink = "" if has_foreground else f" color: {contrast_text(colour)};"
        return f"background-color: {colour};{ink}"
    return ""


_SGR_RE = re.compile(r"\x1b\[([\d;]*)m")


def _decode_terminal_output(raw: bytes) -> str:
    """Decode shell output, falling back to the platform filesystem encoding."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode(sys.getfilesystemencoding(), errors="replace")


def _encode_terminal_input(text: str) -> bytes:
    """Encode shell input using the platform filesystem encoding."""
    return text.encode(sys.getfilesystemencoding(), errors="replace")


def _ansi_to_html(text: str, theme: Theme) -> str:
    """Convert ``text`` containing ANSI SGR sequences to HTML.

    Non-SGR escape sequences (cursor movement, clear screen, etc.)
    are stripped without replacing — the widget already supports
    scrolling so those codes are just noise.
    """
    text = text.replace("\x1b[H", "").replace("\x1b[2J", "").replace("\x1b[K", "")
    text = escape(text, quote=False)
    palette = ansi_palette(theme)

    result: list[str] = []
    last_end = 0
    open_spans: list[str] = []
    has_foreground = False

    for match in _SGR_RE.finditer(text):
        result.append(text[last_end : match.start()])
        last_end = match.end()
        codes = match.group(1)
        if not codes:
            codes = "0"
        for code_s in codes.split(";"):
            try:
                code = int(code_s)
            except ValueError:
                continue
            if code == 0:
                for _ in open_spans:
                    result.append("</span>")
                open_spans.clear()
                has_foreground = False
            elif style := _sgr_style(code, palette, has_foreground):
                result.append(f"<span style='{style}'>")
                open_spans.append(code)
                if 30 <= code <= 37 or 90 <= code <= 97:
                    has_foreground = True

    result.append(text[last_end:])

    for _ in open_spans:
        result.append("</span>")

    return "".join(result)


class TerminalWidget(QWidget):
    """Embedded terminal using :class:`QProcess`."""

    shell_active_changed = Signal(bool)

    def __init__(
        self,
        theme: Theme | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._theme = theme or current_theme()
        self._process: QProcess | None = None
        self._shells: set[QProcess] = set()
        self._repo_path: str | None = None

        self._output = QTextEdit(self)
        self._output.setReadOnly(True)
        self._output.setFont(self._mono_font())
        self._output.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        self._output.document().setMaximumBlockCount(2000)

        self._input = QLineEdit(self)
        self._input.setFont(self._mono_font())
        self._input.setPlaceholderText("$ type a command and press Enter…")
        self._input.returnPressed.connect(self._on_input)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._output, stretch=1)
        layout.addWidget(self._input)
        self._apply_theme(self._theme)
        watch_theme(self._apply_theme)

    def _apply_theme(self, theme: Theme) -> None:
        previous = self._theme
        self._theme = theme
        self._output.setStyleSheet(
            f"QTextEdit {{ background-color: {theme.bg}; color: {theme.text}; border: none; }}"
        )
        self._input.setStyleSheet(
            f"QLineEdit {{ background-color: {theme.bg}; color: {theme.text}; "
            f"border: 1px solid {theme.border}; padding: 4px 6px; }}"
            f"QLineEdit:focus {{ border-color: {theme.border_focus}; }}"
        )
        old = (*ansi_palette(previous), previous.link)
        new = (*ansi_palette(theme), theme.link)
        if old != new:
            colours = {QColor(a).rgb(): QColor(b) for a, b in zip(old, new, strict=True)}
            self._recolour_output(colours)

    def _recolour_output(self, colours: dict[int, QColor]) -> None:
        """Only explicit ANSI and prompt colours need updating. Keep plain text intact."""
        document = self._output.document()
        cursor = QTextCursor(document)
        cursor.beginEditBlock()
        block = document.begin()
        while block.isValid():
            # Applying a format can merge adjacent fragments and invalidate the iterator.
            updates = []
            iterator = block.begin()
            while not iterator.atEnd():
                fragment = iterator.fragment()
                iterator += 1
                fmt = fragment.charFormat()
                foreground = fmt.foreground().color()
                background = fmt.background().color()
                fg = colours.get(foreground.rgb())
                bg = colours.get(background.rgb())
                if bg is not None:
                    fmt.setBackground(bg)
                    if foreground == QColor(contrast_text(background)):
                        fg = QColor(contrast_text(bg))
                if fg is not None:
                    fmt.setForeground(fg)
                if fg is not None or bg is not None:
                    updates.append((fragment.position(), fragment.length(), fmt))
            for start, length, fmt in updates:
                cursor.setPosition(start)
                cursor.setPosition(start + length, QTextCursor.MoveMode.KeepAnchor)
                cursor.setCharFormat(fmt)
            block = block.next()
        cursor.endEditBlock()

    # ----- lifecycle ---------------------------------------------------

    def draft(self) -> str:
        return self._input.text()

    def set_draft(self, text: str) -> None:
        """Restore only the command prepared for this repository."""
        self._input.setText(text)

    def set_repo_path(self, path: str | None) -> None:
        """Set the next shell's directory, stopping any previous session.

        Called by :class:`MainWindow` when a repository is opened
        (:attr:`MainViewModel.repository_changed` signal).
        """
        if path == self._repo_path:
            return
        self._stop_shell()
        self._repo_path = path

    def close(self) -> None:
        """Stop the shell and clear the widget."""
        self._repo_path = None
        self._stop_shell()
        self._output.clear()

    # ----- internals ---------------------------------------------------

    def _start_shell(self, cwd: str) -> None:
        shell = "cmd.exe" if sys.platform == "win32" else os.environ.get("SHELL", "/bin/bash")
        args = ["/Q", "/K", "chcp 65001 >nul"] if sys.platform == "win32" else ["-i"]
        proc = QProcess(self)
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.SeparateChannels)
        proc.setWorkingDirectory(str(cwd))
        proc.readyReadStandardOutput.connect(self._on_stdout)
        proc.readyReadStandardError.connect(self._on_stderr)
        proc.finished.connect(self._on_finished)
        proc.errorOccurred.connect(self._on_error)
        self._process = proc
        proc.stateChanged.connect(self._shell_state_changed)
        proc.start(shell, args)

    def _shell_state_changed(self, state: QProcess.ProcessState) -> None:
        # A previous tab's shell may still be terminating. The shell can also
        # change its own working directory independently of the active tab.
        if state == QProcess.ProcessState.NotRunning:
            self._shells.discard(self.sender())
        else:
            self._shells.add(self.sender())
        self.shell_active_changed.emit(bool(self._shells))

    def _stop_shell(self) -> None:
        if self._process is None:
            return
        proc = self._process
        self._process = None
        # Disconnect signals *before* killing so the "process
        # crashed / finished" messages are not appended to the
        # terminal while we tear down the old shell.
        try:
            proc.finished.disconnect(self._on_finished)
            proc.errorOccurred.disconnect(self._on_error)
        except (RuntimeError, TypeError):
            pass
        if proc.state() != QProcess.ProcessState.NotRunning:
            # Keep the QProcess alive until termination is acknowledged. Deleting
            # it immediately can block in its destructor while the shell exits.
            proc.finished.connect(proc.deleteLater)
            if proc.state() == QProcess.ProcessState.Starting:
                proc.started.connect(proc.kill)
            proc.kill()
        else:
            proc.deleteLater()

    def _on_input(self) -> None:
        text = self._input.text()
        if not text.strip() and not text:
            return
        self._input.clear()
        if self._repo_path is None:
            self._append_html(
                f"<span style='color: {self._theme.text_dim}'>"
                f"$ {escape(text)} [no shell running]</span><br>"
            )
            return
        if self._process is None:
            self._start_shell(self._repo_path)
        self._append_html(
            f"<span style='color: {self._theme.link}; font-weight: bold'>"
            f"> {escape(text)}</span><br>"
        )
        # QProcess buffers writes while the shell is still starting, so the
        # first command is delivered as well as subsequent interactive input.
        if self._process is not None:
            self._process.write(_encode_terminal_input(text + "\r\n"))

    def _on_stdout(self) -> None:
        if self._process is None:
            return
        data = self._process.readAllStandardOutput().data()
        text = _decode_terminal_output(data)
        html = _ansi_to_html(text, self._theme).replace("\n", "<br>").replace("\r", "")
        self._append_html(html)

    def _on_stderr(self) -> None:
        if self._process is None:
            return
        data = self._process.readAllStandardError().data()
        text = _decode_terminal_output(data)
        html = (
            f"<span style='color: {ansi_palette(self._theme)[1]}'>"
            f"{_ansi_to_html(text, self._theme)}</span>"
        )
        html = html.replace("\n", "<br>").replace("\r", "")
        self._append_html(html)

    def _on_finished(self, exit_code: int, _exit_status: QProcess.ExitStatus) -> None:
        if self._process is None:
            return
        self._append_html(
            f"<span style='color: {self._theme.text_dim}'>"
            f"[process exited with code {exit_code}]</span><br>"
        )
        self._process.deleteLater()
        self._process = None

    def _on_error(self, error: QProcess.ProcessError) -> None:
        msgs = {
            QProcess.ProcessError.FailedToStart: "Failed to start shell",
            QProcess.ProcessError.Crashed: "Shell process crashed",
            QProcess.ProcessError.Timedout: "Shell process timed out",
            QProcess.ProcessError.WriteError: "Write to shell failed",
            QProcess.ProcessError.ReadError: "Read from shell failed",
            QProcess.ProcessError.UnknownError: "Unknown shell error",
        }
        msg = msgs.get(error, f"Shell error: {error}")
        self._append_html(
            f"<span style='color: {ansi_palette(self._theme)[1]}; font-weight: bold'>"
            f"[{msg}]</span><br>"
        )
        if error == QProcess.ProcessError.FailedToStart and self._process is not None:
            self._process.deleteLater()
            self._process = None

    def _append_html(self, html: str) -> None:
        cursor = self._output.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertHtml(html)
        self._output.setTextCursor(cursor)
        self._output.ensureCursorVisible()

    @staticmethod
    def _mono_font() -> QFont:
        font = QFont("Consolas")
        font.setStyleHint(QFont.StyleHint.Monospace)
        font.setPointSize(10)
        return font

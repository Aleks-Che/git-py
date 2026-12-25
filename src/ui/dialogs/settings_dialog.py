"""Settings dialog: author identity, SSH connection and AI settings.

Opened from ``File > Settings…``. Reads current values from the app
config JSON, lets the user edit them, and saves back on accept.
Generating a key activates its paths immediately; other edits still require OK.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QTabWidget,
    QToolButton,
    QToolTip,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from src.ui.dialogs.clone_dialog import SshKeyDialog, _find_ssh_keygen
from src.ui.icons import toolbar_icon
from src.ui.widgets.ai_settings_panel import AISettingsPanel
from src.ui.widgets.appearance_panel import AppearancePanel, ShortcutsPanel, changed_preferences
from src.ui.widgets.commit_hooks_settings_panel import CommitHooksSettingsPanel
from src.utils.ai_config import AISettings
from src.utils.config import (
    COMMIT_HOOK_SETTINGS_KEYS,
    MAX_PUSH_TIMEOUT_SECONDS,
    MAX_REMOTE_TIMEOUT_SECONDS,
    REMOTE_SETTINGS_KEYS,
    commit_hook_worktree,
    commit_hooks_enabled,
    default_ssh_key_path,
    load_config,
    load_push_timeout,
    normalize_config,
    save_config,
    save_ssh_key_paths,
    set_commit_hooks_enabled,
)
from src.utils.settings_transfer import SETTINGS_KEYS, export_settings, import_settings


class SettingsPreviewDialog(QDialog):
    """Review imported changes before copying them into the unsaved draft."""

    def __init__(self, before: dict, after: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Review interface settings")
        self.resize(625, 425)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Only these settings will change when you click OK in Settings."))
        self._changes = QTreeWidget()
        self._changes.setRootIsDecorated(False)
        self._changes.setAlternatingRowColors(True)
        self._changes.setHeaderLabels(["Setting", "Current draft", "Imported"])
        self._changes.header().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        row_size = QSize(0, self._changes.fontMetrics().height() + 10)
        for change in changed_preferences(before, after):
            item = QTreeWidgetItem(self._changes, list(change))
            item.setSizeHint(0, row_size)
            for i, value in enumerate(change):
                item.setToolTip(i, value)
        layout.addWidget(self._changes)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self._apply = buttons.addButton("Use settings", QDialogButtonBox.ButtonRole.AcceptRole)
        self._apply.setAutoDefault(False)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setDefault(True)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


class SettingsDialog(QDialog):
    """Modal dialog for editing app-wide settings.

    Reads the config on construction, populates the form, and writes
    back on ``OK``.  Fields:

    * **Author Name / Author Email** — used for commit signatures.
    * **Use default Git Credentials** — when checked, the app reads
      author info from ``git config`` instead of the fields above.
    * **SSH Private Key / SSH Public Key** — file paths for SSH auth.
    * **Push timeout (SSH)** — total push time limit in seconds.
    * **Remote repositories over SSH** — timeouts, connection reuse and reconnect.
    * **Generate SSH Key…** — opens ``ssh-keygen`` to create a new
      ed25519 key pair, pre-fills the path fields and saves those paths immediately.
    """

    settings_saved = Signal(dict)
    commit_hooks_saved = Signal(dict)
    remote_settings_saved = Signal(dict)

    def __init__(
        self, config_path: str | None = None, parent: QWidget | None = None,
        *, interface: dict | None = None, repo_path: str | None = None,
        hook_settings: dict | None = None, remote_settings: dict | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Settings")
        self.resize(780, 590)

        self._config_path = config_path
        self._config = load_config(config_path) if config_path else normalize_config({})
        if interface:
            self._config.update({key: interface[key] for key in SETTINGS_KEYS if key in interface})
        if not config_path and hook_settings:
            local = normalize_config(hook_settings)
            self._config.update({key: local[key] for key in COMMIT_HOOK_SETTINGS_KEYS})
        if not config_path and remote_settings:
            local = normalize_config(remote_settings)
            self._config.update({key: local[key] for key in REMOTE_SETTINGS_KEYS})
        self._repo_path = repo_path
        self._hook_root = commit_hook_worktree(repo_path)
        self._hooks_allowed = commit_hooks_enabled(self._config, repo_path)

        self._refresh_pubkey_timer = QTimer(self)
        self._refresh_pubkey_timer.setSingleShot(True)
        self._refresh_pubkey_timer.setInterval(150)
        self._refresh_pubkey_timer.timeout.connect(self._refresh_public_key_view)

        self._build_ui()
        self._load_from_config()

    # ----- UI construction ------------------------------------------------

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        self._tabs = QTabWidget()
        general = QWidget()
        general_layout = QVBoxLayout(general)
        self._tabs.addTab(general, "General / SSH")
        self._ai_panel = AISettingsPanel(AISettings.from_config(self._config), self)
        self._tabs.addTab(self._ai_panel, "AI")
        self._appearance = AppearancePanel(self._config)
        self._shortcuts = ShortcutsPanel(self._config)
        self._tabs.addTab(self._appearance, "Appearance")
        self._tabs.addTab(self._shortcuts, "Shortcuts")
        self._hooks = CommitHooksSettingsPanel(
            str(self._hook_root) if self._hook_root else None,
            self._hooks_allowed, self._config["commit_hook_timeout_seconds"],
            temporary=not self._config_path,
        )
        self._tabs.addTab(self._hooks, "Git hooks")
        layout.addWidget(self._tabs)

        form = QFormLayout()

        # -- Author section --
        self._author_name_edit = QLineEdit()
        self._author_name_edit.setPlaceholderText("Your Name")
        form.addRow("Author Name:", self._author_name_edit)

        self._author_email_edit = QLineEdit()
        self._author_email_edit.setPlaceholderText("you@example.com")
        form.addRow("Author Email:", self._author_email_edit)

        self._use_default_cred_cb = QCheckBox("Use default Git Credentials")
        self._use_default_cred_cb.toggled.connect(self._on_default_cred_toggled)
        form.addRow(self._use_default_cred_cb)

        # -- SSH section --
        self._ssh_priv_edit = QLineEdit()
        self._ssh_priv_edit.setPlaceholderText(str(Path.home() / ".ssh" / "id_rsa"))
        priv_row = QHBoxLayout()
        priv_row.addWidget(self._ssh_priv_edit, stretch=1)
        priv_browse = QPushButton("Browse…")
        priv_browse.clicked.connect(lambda: self._on_browse(self._ssh_priv_edit))
        priv_row.addWidget(priv_browse)
        form.addRow("SSH Private Key:", priv_row)

        self._ssh_pub_edit = QLineEdit()
        self._ssh_pub_edit.setPlaceholderText(str(Path.home() / ".ssh" / "id_rsa.pub"))
        pub_row = QHBoxLayout()
        pub_row.addWidget(self._ssh_pub_edit, stretch=1)
        pub_browse = QPushButton("Browse…")
        pub_browse.clicked.connect(lambda: self._on_browse(self._ssh_pub_edit))
        pub_row.addWidget(pub_browse)
        form.addRow("SSH Public Key:", pub_row)

        gen_btn = QPushButton("Generate SSH Key…")
        gen_btn.clicked.connect(self._on_generate_ssh)
        form.addRow(gen_btn)

        # -- Public key preview + copy --
        self._ssh_pub_view = QPlainTextEdit()
        self._ssh_pub_view.setReadOnly(True)
        self._ssh_pub_view.setMinimumHeight(70)
        self._ssh_pub_view.setMaximumHeight(110)
        # Mono-space font for SSH key content (long base64 strings).
        mono = QFont("Monospace")
        mono.setStyleHint(QFont.StyleHint.TypeWriter)
        self._ssh_pub_view.setFont(mono)
        self._ssh_pub_view.setPlaceholderText(
            "No public key file found at the configured path."
        )

        self._copy_btn = QToolButton()
        self._copy_btn.setIcon(toolbar_icon("copy"))
        self._copy_btn.setToolTip("Copy public key to clipboard")
        self._copy_btn.setText("Copy")
        self._copy_btn.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonTextBesideIcon
        )
        self._copy_btn.clicked.connect(self._on_copy_public_key)

        pub_view_row = QHBoxLayout()
        pub_view_row.addWidget(self._ssh_pub_view, stretch=1)
        pub_view_row.addWidget(self._copy_btn)
        form.addRow("Public Key:", pub_view_row)

        self._push_timeout_spin = self._add_timeout(
            form, "Push timeout (SSH)", MAX_PUSH_TIMEOUT_SECONDS, "Push from a local repository",
        )
        self._push_timeout_spin.setToolTip(
            "Maximum total duration of an SSH push, including packing and upload. "
            "Default: 1800 s (30 minutes). Maximum: 86400 s (24 hours). "
            "Increase for large uploads. Applies to the next push."
        )
        self._add_remote_settings(form)

        # React to path changes → debounced refresh.
        self._ssh_priv_edit.textChanged.connect(self._on_path_changed)
        self._ssh_pub_edit.textChanged.connect(self._on_path_changed)

        general_layout.addLayout(form)
        general_layout.addStretch(1)

        self._button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel,
        )
        self._button_box.accepted.connect(self._on_accept)
        self._button_box.rejected.connect(self.reject)
        footer = QHBoxLayout()
        self._import = QPushButton("Import interface…")
        self._export = QPushButton("Export interface…")
        for button, handler in ((self._import, self._import_settings),
                                (self._export, self._export_settings)):
            button.setAutoDefault(False)
            button.clicked.connect(handler)
            button.setToolTip(
                "Only appearance, shortcuts and diff preferences. "
                "Accounts, keys, repositories and local paths stay on this computer.",
            )
            footer.addWidget(button)
        self._notice = QLabel()
        self._notice.setWordWrap(True)
        self._notice.setProperty("role", "hint")
        footer.addWidget(self._notice, 1)
        footer.addWidget(self._button_box)
        layout.addLayout(footer)
        self._shortcuts.validity_changed.connect(self._set_valid)
        self._set_valid(not self._shortcuts._error.text())

    @staticmethod
    def _add_timeout(form: QFormLayout, label: str, maximum: int, hint: str) -> QSpinBox:
        spin = QSpinBox()
        spin.setRange(1, maximum)
        spin.setSuffix(" s")
        spin.setAccessibleName(label + " in seconds")
        spin.setAccessibleDescription(hint)
        description = QLabel(hint)
        description.setProperty("role", "hint")
        description.setWordWrap(True)
        row = QHBoxLayout()
        row.addWidget(spin)
        row.addWidget(description, 1)
        form.addRow(label + ":", row)
        return spin

    def _add_remote_settings(self, form: QFormLayout) -> None:
        title = QLabel("Remote repositories over SSH")
        font = title.font()
        font.setBold(True)
        title.setFont(font)
        title.setContentsMargins(0, 8, 0, 0)
        form.addRow(title)
        self._remote_call_timeout_spin = self._add_timeout(
            form, "Command timeout", MAX_REMOTE_TIMEOUT_SECONDS, "Each Git command on the server",
        )
        self._remote_op_timeout_spin = self._add_timeout(
            form, "Transfer timeout", MAX_REMOTE_TIMEOUT_SECONDS,
            "Clone, fetch, pull and push on the server",
        )
        reuse = "Reuse SSH connections with ControlMaster"
        self._remote_control_master_cb = QCheckBox(
            reuse if os.name == "posix" else reuse + " (POSIX only)",
        )
        self._remote_control_master_cb.setEnabled(os.name == "posix")
        form.addRow(self._remote_control_master_cb)
        self._remote_auto_reconnect_cb = QCheckBox("Reconnect automatically when offline")
        form.addRow(self._remote_auto_reconnect_cb)
        hint = QLabel("Retries refresh the view with increasing delays. Writes are never repeated.")
        hint.setProperty("role", "hint")
        hint.setWordWrap(True)
        self._remote_auto_reconnect_cb.setAccessibleDescription(hint.text())
        form.addRow(hint)

    def show_hook_settings(self) -> None:
        self._tabs.setCurrentWidget(self._hooks)

    def _set_valid(self, valid: bool) -> None:
        self._button_box.button(QDialogButtonBox.StandardButton.Ok).setEnabled(valid)
        self._import.setEnabled(valid)
        self._export.setEnabled(valid)
        if valid or not self._shortcuts._error.text():
            self._notice.clear()
        else:
            self._notice.setText("Check the Shortcuts tab.")

    def _draft(self) -> dict:
        return {**self._appearance.values(), "hotkeys": self._shortcuts.values()}

    def _export_settings(self) -> None:
        name, _ = QFileDialog.getSaveFileName(
            self, "Export interface settings", "git-py-interface.json", "JSON files (*.json)",
        )
        if not name:
            return
        try:
            target = Path(name)
            if self._config_path and target.resolve() == Path(self._config_path).resolve():
                raise ValueError("Choose a different file from the active configuration.")
            export_settings(target, self._draft())
        except (ValueError, OSError, RuntimeError) as exc:
            QMessageBox.warning(self, "Export interface settings", str(exc))
            return
        self._notice.setText("Exported current interface preferences.")

    def _import_settings(self) -> None:
        name, _ = QFileDialog.getOpenFileName(
            self, "Import interface settings", "", "JSON files (*.json)",
        )
        if not name:
            return
        try:
            draft = self._draft()
            after = import_settings(name, draft)
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, "Import interface settings", str(exc))
            return
        if not changed_preferences(draft, after):
            self._notice.setText("These settings already match.")
            return
        preview = SettingsPreviewDialog(draft, after, self)
        try:
            if preview.exec() != QDialog.DialogCode.Accepted:
                return
        finally:
            preview.deleteLater()
        self._appearance.load(after)
        self._shortcuts.load(after)
        self._tabs.setCurrentWidget(self._appearance)
        self._notice.setText("Review the draft and click OK to save.")

    # ----- load / save ----------------------------------------------------

    def _load_from_config(self) -> None:
        c = self._config
        self._author_name_edit.setText(c.get("author_name", ""))
        self._author_email_edit.setText(c.get("author_email", ""))
        self._use_default_cred_cb.setChecked(
            c.get("use_default_git_credentials", True),
        )
        self._ssh_priv_edit.setText(c.get("ssh_private_key", ""))
        self._ssh_pub_edit.setText(c.get("ssh_public_key", ""))
        self._push_timeout_spin.setValue(load_push_timeout(c))
        self._remote_call_timeout_spin.setValue(c["remote_call_timeout_s"])
        self._remote_op_timeout_spin.setValue(c["remote_op_timeout_s"])
        self._remote_control_master_cb.setChecked(c["remote_control_master"])
        self._remote_auto_reconnect_cb.setChecked(c["remote_auto_reconnect"])
        # Load public key content synchronously at startup so the user
        # sees it immediately when they open Settings.
        self._refresh_public_key_view()

    def _on_accept(self) -> None:
        try:
            draft = self._draft()
        except ValueError:
            self._set_valid(False)
            self._tabs.setCurrentWidget(self._shortcuts)
            return
        c = load_config(self._config_path) if self._config_path else dict(self._config)
        # A concurrent revocation must survive unrelated edits in this dialog.
        allowed = self._hooks.allows_hooks()
        if self._hook_root is not None and allowed != self._hooks_allowed:
            if commit_hook_worktree(self._repo_path) != self._hook_root:
                QMessageBox.warning(
                    self, "Git hooks", "The working copy changed. Reopen Settings and try again.",
                )
                return
            set_commit_hooks_enabled(c, str(self._hook_root), allowed)
        timeout = self._hooks.timeout_seconds()
        if timeout != self._config["commit_hook_timeout_seconds"]:
            c["commit_hook_timeout_seconds"] = timeout
        c["hotkeys"] = {**c["hotkeys"], **draft.pop("hotkeys")}
        c.update(draft)
        c["author_name"] = self._author_name_edit.text().strip()
        c["author_email"] = self._author_email_edit.text().strip()
        c["use_default_git_credentials"] = self._use_default_cred_cb.isChecked()
        c["ssh_private_key"] = self._ssh_priv_edit.text().strip()
        c["ssh_public_key"] = self._ssh_pub_edit.text().strip()
        c["push_timeout_seconds"] = self._push_timeout_spin.value()
        remote = {
            "remote_call_timeout_s": self._remote_call_timeout_spin.value(),
            "remote_op_timeout_s": self._remote_op_timeout_spin.value(),
            "remote_control_master": self._remote_control_master_cb.isChecked(),
            "remote_auto_reconnect": self._remote_auto_reconnect_cb.isChecked(),
        }
        # Preserve a concurrent opt-out when saving unrelated edits.
        c.update({key: value for key, value in remote.items() if self._config[key] != value})
        previous_ai = c.get("ai", {})
        c["ai"] = {
            **(previous_ai if isinstance(previous_ai, dict) else {}),
            **self._ai_panel.settings().to_dict(),
        }
        if self._config_path:
            try:
                save_config(self._config_path, c)
            except OSError as exc:
                QMessageBox.warning(self, "Settings", f"Could not save settings: {exc}")
                return
        self._config = c
        self._hooks_allowed = allowed
        self.commit_hooks_saved.emit({key: c[key] for key in COMMIT_HOOK_SETTINGS_KEYS})
        self.remote_settings_saved.emit({key: c[key] for key in REMOTE_SETTINGS_KEYS})
        self.settings_saved.emit({key: c[key] for key in SETTINGS_KEYS})
        self.accept()

    # ----- internal helpers -----------------------------------------------

    def _on_default_cred_toggled(self, checked: bool) -> None:
        self._author_name_edit.setEnabled(not checked)
        self._author_email_edit.setEnabled(not checked)

    def _on_browse(self, edit: QLineEdit) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "Select file", edit.text() or str(Path.home() / ".ssh"),
        )
        if path:
            edit.setText(path)

    def _on_generate_ssh(self) -> None:
        """Open a small dialog to generate an ed25519 key pair."""
        default = self._ssh_priv_edit.text().strip() or str(default_ssh_key_path())
        dialog = SshKeyDialog(self, default_path=default)
        dialog.key_generated.connect(self._on_ssh_key_generated)
        dialog.exec()

    def _on_ssh_key_generated(self, priv: str, pub: str, _contents: str) -> None:
        self._ssh_priv_edit.setText(priv)
        self._ssh_pub_edit.setText(pub)
        self._refresh_public_key_view()
        # Generating a key activates it immediately, even if Settings is
        # subsequently closed with Cancel. Other edits still require OK.
        if self._config_path:
            try:
                save_ssh_key_paths(self._config_path, priv, pub)
            except OSError as exc:
                QMessageBox.warning(self, "SSH Settings", f"Could not save SSH key paths: {exc}")

    # ----- public-key view & copy -----------------------------------------

    def _on_path_changed(self, _text: str) -> None:
        """Debounced refresh of the public key preview when paths change."""
        self._refresh_pubkey_timer.start()

    def _refresh_public_key_view(self) -> None:
        """Read the configured public key file and show it in the preview.

        Priority: explicit public-key path if set, else derive from the
        private-key path (``priv`` → ``priv + ".pub"``).
        """
        pub_path_text = self._ssh_pub_edit.text().strip()
        if pub_path_text:
            candidate = Path(pub_path_text)
        else:
            priv_text = self._ssh_priv_edit.text().strip()
            if not priv_text:
                self._ssh_pub_view.clear()
                return
            candidate = Path(priv_text + ".pub")
        try:
            content = candidate.read_text(encoding="utf-8").strip()
        except OSError:
            # File missing / unreadable — clear and show placeholder.
            self._ssh_pub_view.clear()
            return
        self._ssh_pub_view.setPlainText(content)

    def _on_copy_public_key(self) -> None:
        """Copy the currently displayed public key to the clipboard."""
        text = self._ssh_pub_view.toPlainText().strip()
        if not text:
            QMessageBox.information(
                self,
                "Copy Public Key",
                "No public key to copy. Generate one or set a valid path first.",
            )
            return
        clipboard = QApplication.clipboard()
        clipboard.setText(text)
        # Brief tooltip near the button as feedback (2s).
        QToolTip.showText(
            self._copy_btn.mapToGlobal(self._copy_btn.rect().bottomLeft()),
            "Copied!",
            self._copy_btn,
            self._copy_btn.rect(),
            2000,
        )

    def _do_generate_ssh(self) -> None:
        priv_default = self._ssh_priv_edit.text().strip() or str(
            Path.home() / ".ssh" / "id_ed25519",
        )

        path, _ = QFileDialog.getSaveFileName(
            self,
            "Save SSH Private Key",
            priv_default,
            "All Files (*)",
        )
        if not path:
            return

        priv_path = Path(path)
        if priv_path.exists():
            QMessageBox.warning(
                self,
                "Generate SSH Key",
                f"File {priv_path} already exists. Choose a different path.",
            )
            return

        pub_path = priv_path.with_suffix(priv_path.suffix + ".pub")
        ssh_keygen = _find_ssh_keygen()
        if ssh_keygen is None:
            QMessageBox.warning(
                self,
                "Generate SSH Key",
                "`ssh-keygen` was not found on PATH. Install OpenSSH and retry.",
            )
            return

        try:
            completed = subprocess.run(
                [ssh_keygen, "-t", "ed25519", "-f", str(priv_path), "-N", "", "-C", ""],
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as exc:
            QMessageBox.warning(
                self, "Generate SSH Key", f"Failed to run ssh-keygen: {exc}",
            )
            return

        if completed.returncode != 0:
            QMessageBox.warning(
                self,
                "Generate SSH Key",
                f"ssh-keygen failed:\n{completed.stderr.strip() or completed.stdout.strip()}",
            )
            return

        self._ssh_priv_edit.setText(str(priv_path))
        if pub_path.exists():
            self._ssh_pub_edit.setText(str(pub_path))

        QMessageBox.information(
            self,
            "SSH Key Generated",
            f"Key pair created:\nPrivate: {priv_path}\nPublic:  {pub_path}",
        )


__all__ = ["SettingsDialog"]

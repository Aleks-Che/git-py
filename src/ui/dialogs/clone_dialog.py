"""Clone a repository to this computer or to an SSH server.

The dialog collects input and emits a request for the active tab only.
The calling view model performs the actual clone.

Fields
------
* **Provider** (``QComboBox``) — presets that pre-fill the URL field:
  ``GitHub``, ``GitLab``, ``Bitbucket``, ``Custom URL``.
* **URL** (``QLineEdit``) — fully editable; provider changes overwrite
  the field only if the user has not typed anything yet (we track a
  ``_user_typed`` flag so an existing paste is never clobbered).
* **Local path** (``QLineEdit`` + ``Browse…`` button) — absolute
  directory where the clone will land. The path is validated as
  non-empty; we do not check writability here — pygit2 will fail
  later with a sensible error.
* **Generate SSH Key** (``QPushButton``) — opens :class:`SshKeyDialog`
  to generate an ``ed25519`` key pair via ``ssh-keygen`` and surface
  the public key in a read-only field. The private key is *not*
  shown to the user (it stays on disk).

Signals
-------
accepted(str, str)
    Emitted for a local clone. Payload is ``(url, local_path)``.
remote_clone_requested(object, str, str)
    Emitted for a remote clone. Payload is ``(SshTarget, remote_path, url)``.
key_generated(str, str, str)
    Forwards the generated private/public paths and public contents so the
    caller can activate the key before cloning, even if this dialog is cancelled.

The dialog is a :class:`QDialog` so it can be ``exec()``ed modally.
For tests we expose :meth:`set_provider` / :meth:`set_url` /
:meth:`set_local_path` so the widget can be driven without entering
input into the line edits.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from src.core.exceptions import GitError
from src.core.remote.ssh_config import read_ssh_config
from src.core.remote.target import SshTarget
from src.utils.config import default_ssh_key_path

# Provider presets. ``url_template`` uses ``{user}`` / ``{repo}``
# placeholders; the dialog does not ask for them (it would clutter
# the form), the user is expected to paste a full URL once.
_PROVIDER_PRESETS: dict[str, dict[str, str]] = {
    "GitHub": {
        "ssh": "git@github.com:{user}/{repo}.git",
        "https": "https://github.com/{user}/{repo}.git",
    },
    "GitLab": {
        "ssh": "git@gitlab.com:{user}/{repo}.git",
        "https": "https://gitlab.com/{user}/{repo}.git",
    },
    "Bitbucket": {
        "ssh": "git@bitbucket.org:{user}/{repo}.git",
        "https": "https://bitbucket.org/{user}/{repo}.git",
    },
}


class SshKeyDialog(QDialog):
    """Small dialog that shells out to ``ssh-keygen`` to create a key pair.

    The user picks a file path (e.g. ``~/.ssh/git-py-ed25519``) and
    an optional comment. We run ``ssh-keygen -t ed25519 -f PATH -N
    "" -C "COMMENT"`` and display the public key on success.

    Signals
    -------
    key_generated(str, str, str)
        Emitted on success with ``(private_key_path, public_key_path,
        public_key_contents)``.
    """

    key_generated = Signal(str, str, str)

    def __init__(
        self,
        parent: QWidget | None = None,
        default_path: str | Path | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Generate SSH Key")
        self.resize(640, 360)

        layout = QVBoxLayout(self)

        form = QFormLayout()
        self._path_edit = QLineEdit()
        resolved_default = (
            Path(default_path) if default_path
            else default_ssh_key_path()
        )
        self._path_edit.setText(str(resolved_default))
        self._path_edit.setPlaceholderText(
            str(default_ssh_key_path()),
        )
        form.addRow("Key file:", self._path_edit)

        self._comment_edit = QLineEdit()
        self._comment_edit.setPlaceholderText("you@example.com")
        form.addRow("Comment:", self._comment_edit)
        layout.addLayout(form)

        self._output = QLineEdit()
        self._output.setReadOnly(True)
        self._output.setPlaceholderText("(public key appears here)")
        layout.addWidget(QLabel("Public key:"))
        layout.addWidget(self._output)

        self._generate_btn = QPushButton("Generate")
        self._generate_btn.clicked.connect(self._on_generate)
        layout.addWidget(self._generate_btn)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Close,
        )
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def showEvent(self, event: QWidget.showEvent) -> None:  # noqa: N802 - Qt naming
        """Prefill the comment field from ``git config user.email`` on show.

        Done in ``showEvent`` (not ``__init__``) so tests that build the
        dialog without showing it never trigger the subprocess call.
        """
        super().showEvent(event)
        if not self._comment_edit.text():
            self._prefill_comment_from_git_config()

    def _prefill_comment_from_git_config(self) -> None:
        try:
            email_proc = subprocess.run(  # noqa: S603 - intentional subprocess
                ["git", "config", "user.email"],  # noqa: S607
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError:
            return
        if email_proc.returncode != 0:
            return
        email = email_proc.stdout.strip()
        if email:
            self._comment_edit.setText(email)

    def _ensure_parent_dir(self, path: Path) -> bool:
        """Create the chosen directory; never relocate a private key implicitly."""
        parent = path.parent
        if parent.exists() and not parent.is_dir():
            QMessageBox.warning(
                self,
                "Generate SSH Key",
                f"Cannot use {parent} as a directory: a file already exists there.\n\n"
                "Move or rename that file and retry, or choose a different key path.",
            )
            return False
        try:
            parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as exc:
            QMessageBox.warning(
                self, "Generate SSH Key", f"Cannot create SSH key directory {parent}: {exc}",
            )
            return False
        return True

    def _on_generate(self) -> None:
        path_text = self._path_edit.text().strip()
        if not path_text:
            QMessageBox.warning(self, "Generate SSH Key", "Please enter a key file path.")
            return
        path = Path(path_text).expanduser().absolute()
        pub_path = Path(str(path) + ".pub")
        if path.exists() or pub_path.exists():
            QMessageBox.warning(
                self,
                "Generate SSH Key",
                f"Key file {path} or {pub_path} already exists. Choose a different path.",
            )
            return
        ssh_keygen = _find_ssh_keygen()
        if ssh_keygen is None:
            QMessageBox.warning(
                self,
                "Generate SSH Key",
                "`ssh-keygen` was not found on PATH. Install OpenSSH and retry.",
            )
            return
        # Ensure the parent directory exists. On Windows ~/.ssh is often
        # missing; without this ssh-keygen fails with
        # "Saving key '<path>' failed: No such file or directory".
        if not self._ensure_parent_dir(path):
            return
        try:
            completed = subprocess.run(  # noqa: S603 - intentional subprocess
                [
                    ssh_keygen,
                    "-t",
                    "ed25519",
                    "-f",
                    str(path),
                    "-N",
                    "",
                    "-C",
                    self._comment_edit.text().strip(),
                ],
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
        try:
            pub_path = path.with_suffix(path.suffix + ".pub")
            pub = pub_path.read_text(encoding="utf-8")
        except OSError as exc:
            QMessageBox.warning(
                self, "Generate SSH Key", f"Generated, but failed to read public key: {exc}",
            )
            return
        self._path_edit.setText(str(path))
        self._output.setText(pub)
        self.key_generated.emit(str(path), str(pub_path), pub)


def _find_ssh_keygen() -> str | None:
    """Return the absolute path of ``ssh-keygen`` on PATH, or ``None``."""
    completed = subprocess.run(  # noqa: S603 - intentional subprocess
        ["where", "ssh-keygen"] if os.name == "nt" else ["which", "ssh-keygen"],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    lines = completed.stdout.strip().splitlines()
    return lines[0] if completed.returncode == 0 and lines else None


class CloneDialog(QDialog):
    """Keep local and remote clone drafts separate, including their destinations."""

    accepted = Signal(str, str)  # (url, local_path)
    remote_clone_requested = Signal(object, str, str)  # (SshTarget, remote_path, url)
    key_generated = Signal(str, str, str)  # (private, public, contents)

    def __init__(
        self,
        default_path: str | None = None,
        parent: QWidget | None = None,
        *,
        ssh_config_path: str | Path | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Clone Repository")
        self._ssh_config_path = ssh_config_path
        self._config_loaded = False
        self._user_typed = False

        layout = QVBoxLayout(self)
        self._tabs = QTabWidget()
        layout.addWidget(self._tabs)
        local = QWidget()
        local_layout = QVBoxLayout(local)
        self._tabs.addTab(local, "Local")

        form = QFormLayout()
        self._provider_combo = QComboBox()
        self._provider_combo.addItem("Custom URL")
        for name in _PROVIDER_PRESETS:
            self._provider_combo.addItem(name)
        self._provider_combo.currentTextChanged.connect(self._on_provider_changed)
        form.addRow("Provider:", self._provider_combo)

        self._url_edit = QLineEdit()
        self._url_edit.setPlaceholderText("https://github.com/owner/repo.git")
        self._url_edit.textEdited.connect(self._on_url_edited)
        form.addRow("URL:", self._url_edit)

        path_row = QHBoxLayout()
        self._path_edit = QLineEdit()
        self._path_edit.setPlaceholderText("C:/path/to/clone")
        if default_path:
            self._path_edit.setText(default_path)
        self._browse_btn = QPushButton("Browse…")
        # A hidden Local action must never consume Return on the Remote page.
        self._browse_btn.setAutoDefault(False)
        self._browse_btn.clicked.connect(self._on_browse)
        path_row.addWidget(self._path_edit, stretch=1)
        path_row.addWidget(self._browse_btn)
        path_widget = QWidget()
        path_widget.setLayout(path_row)
        form.addRow("Local path:", path_widget)
        local_layout.addLayout(form)

        ssh_row = QHBoxLayout()
        self._ssh_btn = QPushButton("Generate SSH Key…")
        self._ssh_btn.setAutoDefault(False)
        self._ssh_btn.clicked.connect(self._on_generate_ssh)
        ssh_row.addWidget(self._ssh_btn)
        ssh_row.addStretch(1)
        local_layout.addLayout(ssh_row)
        local_layout.addStretch(1)
        self._remote = self._remote_page()
        self._tabs.addTab(self._remote, "Remote")

        self._button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
        )
        self._button_box.accepted.connect(self._on_accept)
        self._button_box.rejected.connect(self.reject)
        ok_btn = self._button_box.button(QDialogButtonBox.StandardButton.Ok)
        if ok_btn is not None:
            ok_btn.setText("Clone")
            ok_btn.setProperty("role", "primary")
            ok_btn.setDefault(True)
        layout.addWidget(self._button_box)
        self._tabs.currentChanged.connect(self._tab_changed)
        self.resize(min(640, self.screen().availableGeometry().width() - 24), 240)
        self._tab_changed(0)

    @staticmethod
    def _note(text: str = "", role: str = "hint") -> QLabel:
        note = QLabel(text)
        note.setTextFormat(Qt.TextFormat.PlainText)
        note.setProperty("role", role)
        note.setWordWrap(True)
        note.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        return note

    def _remote_page(self) -> QWidget:
        page = QWidget()
        form = self._remote_form = QFormLayout(page)
        form.setVerticalSpacing(9)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)

        self._remote_url_edit = QLineEdit()
        self._remote_url_edit.setPlaceholderText("git@github.com:team/project.git or HTTPS URL")
        form.addRow("&Source URL", self._remote_url_edit)
        form.addRow(self._note(
            "Git runs on the SSH server. The server needs access to the source repository.",
        ))

        self._use_config = QCheckBox("Choose a server from ~/.ssh/config")
        form.addRow(self._use_config)
        self._remote_notice = self._note()
        form.addRow(self._remote_notice)
        self._server_combo = QComboBox()
        self._server_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._server_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon,
        )
        self._server_combo.setMinimumContentsLength(12)
        self._server_combo.currentTextChanged.connect(self._server_combo.setToolTip)
        form.addRow("S&erver", self._server_combo)

        self._host_edit = QLineEdit()
        self._host_edit.setPlaceholderText("server.example.org")
        self._user_edit = QLineEdit()
        self._user_edit.setPlaceholderText("Optional, defaults to your local username")
        self._port_edit = QLineEdit("22")
        self._port_edit.setInputMethodHints(Qt.InputMethodHint.ImhDigitsOnly)
        self._port_edit.setMaximumWidth(80)
        self._host_row = QHBoxLayout()
        self._host_row.setSpacing(8)
        self._host_row.addWidget(self._host_edit, 1)
        port_label = QLabel("&Port")
        port_label.setBuddy(self._port_edit)
        self._host_row.addWidget(port_label)
        self._host_row.addWidget(self._port_edit)
        form.addRow("&Host", self._host_row)
        form.labelForField(self._host_row).setBuddy(self._host_edit)
        form.addRow("&User", self._user_edit)
        self._manual_note = self._note(
            "Manual mode uses your SSH agent or default keys without ~/.ssh/config.",
        )
        form.addRow(self._manual_note)
        self._remote_path_edit = QLineEdit()
        self._remote_path_edit.setPlaceholderText("~/projects/project")
        form.addRow("Remote &folder", self._remote_path_edit)
        form.addRow(self._note(
            "Enter the final folder on the server. Relative paths start in your home directory.",
        ))
        self._remote_error = self._note(role="danger")
        form.addRow(self._remote_error)
        self._remote_error.hide()
        self._use_config.toggled.connect(self._show_server_fields)
        for field in (self._host_edit, self._user_edit, self._port_edit, self._remote_path_edit):
            field.textChanged.connect(self._remote_error.hide)
        self._server_combo.currentIndexChanged.connect(self._remote_error.hide)
        self._remote_url_edit.textChanged.connect(self._on_source_edited)
        return page

    def _tab_changed(self, index: int) -> None:
        # An inactive page must not force a large minimum height on Local.
        for i in range(self._tabs.count()):
            self._tabs.widget(i).setSizePolicy(
                QSizePolicy.Policy.Preferred,
                QSizePolicy.Policy.Preferred if i == index else QSizePolicy.Policy.Ignored,
            )
        if self._tabs.currentWidget() is self._remote:
            if not self._config_loaded:
                self._load_servers()
            self._show_server_fields()
            self._remote_url_edit.setFocus()
        else:
            self._button_box.button(QDialogButtonBox.StandardButton.Ok).setEnabled(True)
            self._url_edit.setFocus()
        self._fit_page()

    def _fit_page(self) -> None:
        self._tabs.updateGeometry()
        self.layout().activate()
        height = max(self.minimumSizeHint().height(), self.heightForWidth(self.width()))
        self.resize(self.width(), height)
        screen = self.screen().availableGeometry()
        frame = self.frameGeometry()
        if self.isVisible() and frame.bottom() > screen.bottom():
            self.move(self.x(), max(screen.top(), screen.bottom() - frame.height() + 1))

    def _load_servers(self) -> None:
        self._config_loaded = True
        notices = []
        try:
            config = read_ssh_config(self._ssh_config_path)
        except GitError as exc:
            config = None
            notices.append(str(exc))
        if config is not None:
            skipped = config.incomplete
            for entry in config.hosts:
                try:
                    # Preserve the alias for SSH so ProxyJump, multiple keys
                    # and other OpenSSH options still apply on connection.
                    target = SshTarget(
                        host=entry.name, user=entry.user, port=entry.port,
                        identity_file=entry.identity_file, from_config=True,
                    )
                    address = SshTarget(
                        host=entry.host_name.replace("%h", entry.name),
                        user=entry.user, port=entry.port,
                    )
                except GitError:
                    skipped = True
                    continue
                label = target.host
                if label != address.label:
                    label += f"  ·  {address.label}"
                self._server_combo.addItem(label, target)
            if not config.found:
                notices.append("No ~/.ssh/config found. Enter the server details below.")
            if config.has_include:
                notices.append("Include files are omitted from this list. SSH still reads them.")
            if skipped:
                notices.append("Some SSH entries could not be listed.")
            if config.found and not self._server_combo.count():
                notices.append("No named hosts found. Uncheck the box to enter a server manually.")
        self._remote_notice.setText(" ".join(notices))
        found = config is not None and config.found
        self._use_config.setEnabled(found)
        self._use_config.setChecked(found)

    def _show_server_fields(self) -> None:
        configured = self._use_config.isChecked()
        self._remote_notice.setVisible(
            bool(self._remote_notice.text()) and (configured or not self._use_config.isEnabled()),
        )
        self._remote_form.setRowVisible(self._server_combo, configured)
        for field in (self._host_row, self._user_edit, self._manual_note):
            self._remote_form.setRowVisible(field, not configured)
        self._remote_error.hide()
        self._button_box.button(QDialogButtonBox.StandardButton.Ok).setEnabled(
            not configured or self._server_combo.count() > 0,
        )
        self._fit_page()

    def _on_source_edited(self, text: str) -> None:
        self._remote_error.hide()
        # Mask likely credentials immediately, even before Clone is clicked.
        scheme, separator, address = text.strip().partition("://")
        if not separator:
            address = scheme
        login, marker, _ = address.partition("/")[0].rpartition("@")
        hidden = (
            "?" in text or "#" in text
            or marker and (":" in login or "@" in login or separator and scheme.lower() != "ssh")
        )
        self._remote_url_edit.setEchoMode(
            QLineEdit.EchoMode.Password if hidden else QLineEdit.EchoMode.Normal,
        )

    def _selected_server(self) -> SshTarget:
        if self._use_config.isChecked():
            target = self._server_combo.currentData()
            if not target:
                raise GitError("Choose a server or enter its address manually.")
            return target
        port = self._port_edit.text().strip()
        if not port.isascii() or not port.isdecimal() or len(port) > 5:
            raise GitError("Enter a port between 1 and 65535.")
        return SshTarget(
            host=self._host_edit.text().strip(), user=self._user_edit.text().strip(),
            port=int(port),
        )

    def _accept_remote(self) -> None:
        from src.core.remote.clone import validate_remote_clone

        url = self._remote_url_edit.text().strip()
        path = self._remote_path_edit.text().strip()
        try:
            validate_remote_clone(path, url)
            target = self._selected_server()
        except GitError as exc:
            self._remote_error.setText(str(exc))
            self._remote_error.show()
            self._fit_page()
            return
        self.remote_clone_requested.emit(target, path, url)
        self.accept()

    # ----- public API (used by tests) ---------------------------------

    def set_provider(self, name: str) -> None:
        """Programmatically pick ``name`` (must be a known provider label)."""
        idx = self._provider_combo.findText(name)
        if idx >= 0:
            self._provider_combo.setCurrentIndex(idx)

    def provider(self) -> str:
        return self._provider_combo.currentText()

    def set_url(self, url: str) -> None:
        self._url_edit.setText(url)
        self._user_typed = True

    def url(self) -> str:
        return self._url_edit.text().strip()

    def set_local_path(self, path: str) -> None:
        self._path_edit.setText(path)

    def local_path(self) -> str:
        return self._path_edit.text().strip()

    # ----- internals ---------------------------------------------------

    def _on_provider_changed(self, name: str) -> None:
        """Pre-fill the URL field with a sample URL for the picked provider.

        The user-edited flag is honoured: we only overwrite the field
        if the user has not typed anything yet.
        """
        if self._user_typed:
            return
        if name in _PROVIDER_PRESETS:
            self._url_edit.setText(_PROVIDER_PRESETS[name]["https"])
            self._user_typed = False  # this is a *preset*, not a user edit

    def _on_url_edited(self, _text: str) -> None:
        self._user_typed = True

    def _on_browse(self) -> None:
        directory = QFileDialog.getExistingDirectory(self, "Select clone destination")
        if directory:
            self._path_edit.setText(directory)

    def _on_generate_ssh(self) -> None:
        dialog = SshKeyDialog(
            self,
            default_path=str(default_ssh_key_path()),
        )
        dialog.key_generated.connect(self.key_generated)
        dialog.exec()

    def _on_accept(self) -> None:
        if self._tabs.currentWidget() is self._remote:
            self._accept_remote()
            return
        url = self.url()
        path = self.local_path()
        if not url:
            QMessageBox.warning(self, "Clone Repository", "Please enter a URL.")
            return
        if not path:
            QMessageBox.warning(self, "Clone Repository", "Please choose a local path.")
            return
        # If the destination directory does not exist yet, treat it as
        # the **parent** directory and append the repository name. This
        # matches what most Git GUI clients do: pick the folder where
        # the new repo should live, and the repo is created as a child.
        path = self._resolve_clone_target(url, path)
        self.accepted.emit(url, path)
        self.accept()

    def _resolve_clone_target(self, url: str, path: str) -> str:
        """Append the repo name to ``path`` unless it already ends there.

        The path the user picks is treated as the **parent directory**
        for the new clone, matching the behaviour of GitHub Desktop,
        Sourcetree, GitKraken and other Git GUI clients. Whether or
        not the path already exists on disk is irrelevant — append the
        repo name derived from ``url`` and let ``git clone`` create the
        directory as needed.

        Rules:
        - If we cannot parse a repo name from ``url`` → leave path alone.
        - If the last segment of ``path`` already equals the repo name
          → leave as is (avoid duplicating the name).
        - Otherwise → append the repo name.
        """
        try:
            from src.core.operations import _extract_repo_name
            repo_name = _extract_repo_name(url)
        except ImportError:
            return path
        if not repo_name:
            return path
        target = Path(path)
        # If user already pointed at a path that ends with the repo
        # name, do not duplicate.
        if target.name == repo_name:
            return path
        # Otherwise always append — the user's chosen path is treated
        # as the parent directory.
        return str(target / repo_name)


__all__ = ["CloneDialog", "SshKeyDialog"]

"""Optional SSH key defaults for the clone workflow."""
from __future__ import annotations

from PySide6.QtCore import QObject, Signal

from src.core.git_config import configured_email
from src.utils.latest_worker import LatestWorker


class SshCommentViewModel(QObject):
    comment_ready = Signal(str)

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._loader = LatestWorker(self)
        self._loader.finished.connect(self._loaded)

    def load_comment(self) -> None:
        self._loader.submit("user.email", configured_email)

    def _loaded(self, _key: object, email: str) -> None:
        if email:
            self.comment_ready.emit(email)

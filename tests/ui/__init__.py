"""UI integration tests (require pytest-qt)."""

from PySide6.QtGui import QTextDocumentFragment
from PySide6.QtWidgets import QLabel


def displayed_label_text(label: QLabel) -> str:
    if label.isHidden():
        return ""
    return QTextDocumentFragment.fromHtml(label.text()).toPlainText()

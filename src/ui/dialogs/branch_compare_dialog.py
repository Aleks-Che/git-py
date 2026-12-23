"""Choose two branch tips from the same reference snapshot."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QVBoxLayout,
)


class BranchCompareDialog(QDialog):
    """Keep local and remote refs distinct even when their names coincide."""

    def __init__(self, tips: dict[str, str], current: str | None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Compare branches")
        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)
        self._left = QComboBox()
        self._right = QComboBox()
        for field, label in ((self._left, "&A  Base"), (self._right, "&B  Compare")):
            field.setMinimumContentsLength(42)
            field.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            form.addRow(label, field)
        for ref, sha in sorted(tips.items()):
            local = ref.startswith("refs/heads/")
            kind = "Local" if local else "Remote"
            label = f"{ref.split('/', 2)[2]}   ·   {kind}   ·   {sha[:12]}"
            for field in (self._left, self._right):
                field.addItem(label, ref)
                field.setItemData(field.count() - 1, f"{ref}\n{sha}", Qt.ItemDataRole.ToolTipRole)
        current_index = self._left.findData(f"refs/heads/{current}") if current else -1
        self._left.setCurrentIndex(max(0, current_index))
        # Prefer an actual difference over a tracking ref with the same tip.
        selected = self._left.currentData()
        other = next(
            (ref for ref in tips if tips[ref] != tips.get(selected)),
            next((ref for ref in tips if ref != selected), None),
        )
        self._right.setCurrentIndex(self._right.findData(other))
        self._from_base = QCheckBox("Show changes on B since the common ancestor")
        layout.addWidget(self._from_base)
        self._note = QLabel()
        self._note.setWordWrap(True)
        layout.addWidget(self._note)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
        )
        self._compare = buttons.button(QDialogButtonBox.StandardButton.Ok)
        self._compare.setText("Compare")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._left.currentIndexChanged.connect(self._update_choice)
        self._right.currentIndexChanged.connect(self._update_choice)
        self._update_choice()

    def choice(self) -> tuple[str, str, bool]:
        return self._left.currentData(), self._right.currentData(), self._from_base.isChecked()

    def _update_choice(self) -> None:
        left, right, _ = self.choice()
        valid = bool(left and right and left != right)
        self._compare.setEnabled(valid)
        self._note.setText(
            "Uses the displayed commits. Remote branches reflect the last fetch."
            if valid else "Select two different branches."
        )

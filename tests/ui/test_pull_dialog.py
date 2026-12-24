"""Review the newly fetched tips without changing the repository."""
from __future__ import annotations

from dataclasses import replace

import pytest
from PySide6.QtCore import QRect, Qt
from PySide6.QtWidgets import QDialog, QLabel, QScrollArea
from src.core.operations import PullPreview
from src.ui.dialogs.pull_dialog import PullDialog
from src.utils.theme import apply_theme, current_theme, get_theme

_PREVIEW = PullPreview(
    repository="C:/work/команда/project", branch="local/release", remote="mirror",
    upstream="team/stable", head="b" * 40, fetched="f" * 40, ahead=0, behind=4,
)


def _show(qtbot, **changes):
    dialog = PullDialog(replace(_PREVIEW, **changes))
    qtbot.addWidget(dialog)
    dialog.show()
    qtbot.waitUntil(dialog.isVisible)
    assert dialog.isModal()
    return dialog


def test_preview_shows_exact_source_destination_and_fetched_commits(qtbot):
    dialog = _show(qtbot, ahead=2)
    assert dialog._repository.text() == _PREVIEW.repository
    assert dialog._source.text() == "mirror/team/stable"
    assert dialog._target.text() == "local/release"
    for field in (dialog._source, dialog._target, dialog._repository):
        assert field.isReadOnly() and field.accessibleName()
    assert dialog._fetched.text() == _PREVIEW.fetched[:12]
    assert dialog._fetched.toolTip() == _PREVIEW.fetched
    assert dialog._head.text() == _PREVIEW.head[:12]
    assert dialog._head.toolTip() == _PREVIEW.head
    assert "2 ahead" in dialog._counts.text() and "4 behind" in dialog._counts.text()
    assert "diverged" in dialog._title.text()


@pytest.mark.parametrize("strategy", ["ff-only", "merge", "rebase"])
def test_fast_forward_preserves_merge_default_but_allows_other_strategies(qtbot, strategy):
    dialog = _show(qtbot)
    assert dialog.strategy() == "merge" and dialog._merge.isChecked()
    assert "Fast-forward" in dialog._title.text()
    assert "No merge commit" in dialog._merge.accessibleDescription()
    assert "No local commits" in dialog._rebase.accessibleDescription()
    assert dialog._confirm.isEnabled()
    qtbot.mouseClick(dialog._options[strategy], Qt.MouseButton.LeftButton)
    with qtbot.waitSignal(dialog.accepted):
        dialog._confirm.click()
    assert dialog.result() == QDialog.DialogCode.Accepted
    assert dialog.strategy() == strategy


@pytest.mark.parametrize("strategy", ["merge", "rebase"])
def test_divergence_requires_deliberate_choice_and_never_accepts_ff_only(qtbot, strategy):
    dialog = _show(qtbot, ahead=3)
    assert not dialog._ff_only.isEnabled()
    assert not dialog.strategy() and not dialog._confirm.isEnabled()
    assert "merge commit" in dialog._merge.accessibleDescription()
    assert "IDs will change" in dialog._rebase.accessibleDescription()
    dialog._ff_only.click()
    dialog._confirm.click()
    dialog.accept()
    assert dialog.isVisible() and not dialog.strategy()
    qtbot.mouseClick(dialog._options[strategy], Qt.MouseButton.LeftButton)
    assert dialog._confirm.isEnabled() and dialog._cancel.isDefault()
    dialog._confirm.click()
    assert dialog.result() == QDialog.DialogCode.Accepted
    assert dialog.strategy() == strategy


def test_explicit_rebase_blocker_keeps_merge_available_but_unselected(qtbot):
    reason = "Rebase would rewrite published commits. Choose Merge."
    dialog = _show(qtbot, ahead=1, rebase_error=reason)
    assert not dialog._rebase.isEnabled() and not dialog._ff_only.isEnabled()
    assert dialog._rebase.accessibleDescription() == reason
    labels = dialog.findChildren(QLabel)
    assert any(label.isVisible() and label.text() == reason for label in labels)
    dialog._rebase.click()
    assert not dialog.strategy() and not dialog._confirm.isEnabled()
    dialog._merge.click()
    dialog._confirm.click()
    assert dialog.result() == QDialog.DialogCode.Accepted and dialog.strategy() == "merge"


@pytest.mark.parametrize("ahead", [0, 7])
def test_no_incoming_commits_offer_close_only(qtbot, ahead):
    fetched = _PREVIEW.fetched if ahead else _PREVIEW.head
    dialog = _show(qtbot, ahead=ahead, behind=0, fetched=fetched)
    assert dialog._title.text() == ("No incoming commits" if ahead else "Already up to date")
    assert not dialog._confirm.isVisible() and not dialog._confirm.isEnabled()
    assert not any(option.isVisible() for option in dialog._options.values())
    assert not dialog.strategy()
    dialog.accept()
    assert dialog.isVisible()
    with qtbot.waitSignal(dialog.rejected):
        dialog._cancel.click()


@pytest.mark.parametrize("key", [Qt.Key.Key_Return, Qt.Key.Key_Escape])
@pytest.mark.parametrize("ahead", [0, 2])
def test_return_and_escape_cancel_even_after_explicit_selection(qtbot, key, ahead):
    dialog = _show(qtbot, ahead=ahead)
    assert dialog._cancel.isDefault()
    if ahead:
        dialog._rebase.click()
    assert dialog._confirm.isEnabled() and dialog._cancel.isDefault()
    with qtbot.waitSignal(dialog.rejected):
        qtbot.keyClick(dialog, key)
    assert dialog.result() == QDialog.DialogCode.Rejected


@pytest.mark.parametrize("name", ["light", "dark"])
def test_long_names_are_literal_and_buttons_fit_compact_windows(qtbot, qapp, name):
    previous, sheet, palette = current_theme(), qapp.styleSheet(), qapp.palette()
    branch = "<b>feature</b>&" + "very-long-name/" * 80 + "tail"
    reason = "Published <b>commits</b> cannot be rebased."
    try:
        apply_theme(qapp, get_theme(name))
        dialog = _show(
            qtbot, repository="C:/" + "work/" * 160, remote="origin&mirror", upstream=branch,
            branch=branch, ahead=105_000, behind=42_000, rebase_error=reason,
        )
        assert dialog._source.text() == "origin&mirror/" + branch
        assert dialog._target.text() == branch
        warning = next(lbl for lbl in dialog.findChildren(QLabel) if lbl.text() == reason)
        assert warning.textFormat() == Qt.TextFormat.PlainText
        assert dialog.width() <= dialog.screen().availableGeometry().width()
        scroll = dialog.findChild(QScrollArea)
        assert scroll.horizontalScrollBar().maximum() == 0
        dialog.resize(390, 240)
        qapp.processEvents()
        assert scroll.verticalScrollBar().maximum() > 0
        assert scroll.horizontalScrollBar().maximum() == 0
        for button in (dialog._cancel, dialog._confirm):
            rect = QRect(button.mapTo(dialog, button.rect().topLeft()), button.size())
            assert button.isVisible() and dialog.rect().contains(rect)
    finally:
        apply_theme(qapp, previous)
        qapp.setStyleSheet(sheet)
        qapp.setPalette(palette)

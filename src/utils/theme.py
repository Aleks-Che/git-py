"""Application colours and live appearance changes for standard and custom Qt widgets."""
from __future__ import annotations

import warnings
from collections.abc import Callable
from dataclasses import dataclass, replace

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication

from src.core.graph_v2 import BRANCH_PALETTE

# Preserve the layout's colour indices but give thin lines enough contrast on charcoal.
_DARK_LANES = (
    "#4DD7A2", "#62B3FF", "#FF8585", "#FFBE60", "#BC99FF", "#50D4DB", "#F287C5", "#78D0B7",
    "#FF9F65", "#ADBDCC", "#C9A1FF", "#A2D566", "#C0D46D", "#72CAFF", "#F99084", "#F8CE66",
    "#E69DF5", "#4CD1F0", "#FA8BBC", "#87D397", "#F5A77D", "#9DB8E6", "#DB95E0", "#77DB8A",
    "#50C5D8", "#FF9174", "#DBBE7B", "#94A1FF", "#65C2F3", "#F1BB7D", "#F88FA7", "#FFA383",
    "#D9CB76", "#45D6B0", "#EE88C8", "#DBAD91", "#70B7F5", "#CAAEF0", "#F2A67B", "#94D881",
)


@dataclass(frozen=True)
class ActionColors:
    """Colours shared by the commit panel's buttons and painted file actions."""

    bg: str
    hover: str
    pressed: str
    border: str
    text: str
    row_fills: tuple[str, str] | None = None

    def file_action(self, hovered: bool) -> tuple[str, str]:
        if self.row_fills:
            fill = self.row_fills[1 if hovered else 0]
            return fill, contrast_text(fill)
        return (self.hover if hovered else self.bg), self.text


@dataclass(frozen=True)
class Theme:
    """Immutable rendering parameters. Font sizes of zero keep platform defaults."""

    name: str

    # --- surfaces ---
    bg: str
    bg_panel: str
    bg_elevated: str
    bg_input: str
    bg_hover: str
    bg_selected: str
    bg_selected_inactive: str
    bg_alternate: str
    border: str
    border_focus: str

    # --- text ---
    text: str
    text_dim: str
    text_disabled: str
    text_on_accent: str

    # --- accent (links, focus rings, primary buttons) ---
    accent: str
    accent_hover: str
    accent_pressed: str

    # --- graph-widget specific (consumed by :class:`RenderConfig`) ---
    graph_selection: str
    graph_edge: str
    graph_wip: str
    graph_stash: str

    graph_header: str
    graph_hover: str
    graph_selected: str
    link: str
    success: str
    danger: str
    warning: str
    bg_added: str
    bg_removed: str
    bg_changed: str
    bg_info: str
    bg_added_strong: str
    bg_removed_strong: str
    bg_info_strong: str
    diff_added_text: str
    diff_removed_text: str
    diff_info_text: str
    scrollbar: str
    path_added: str
    path_removed: str
    stage: ActionColors
    discard: ActionColors
    commit_bg: str
    stash_text: str
    stash_hover: str
    branch_colors: tuple[str, ...] = BRANCH_PALETTE
    graph_font_size: int = 0
    diff_font_size: int = 0

    def ref_colors(self, lane: QColor) -> tuple[QColor, str]:
        """Tint labels for built-in palettes and keep custom colours exact."""
        if self.name == "dark" and self.branch_colors == _DARK_LANES:
            fill = QColor(*(round(30 * 0.86 + v * 0.14) for v in lane.getRgb()[:3]))
            ink = QColor(*(round(255 * 0.18 + v * 0.82) for v in lane.getRgb()[:3]))
            return fill, ink.name()
        if self.name == "light" and self.branch_colors == _LIGHT_LANES:
            fill = QColor(*(round(255 * 0.66 + v * 0.34) for v in lane.getRgb()[:3]))
            return fill, lane.darker(200).name()
        return lane, contrast_text(lane)


# VS Code Dark+ inspired palette, extended with a few GitKraken-flavoured
# accents. The graph widget was using ``#1E1E1E`` / ``#D4D4D4`` /
# ``#8B8B8B`` / ``#FFFFFF`` / ``#5A5A5A`` already — we keep those exact
# values and add neighbours so the surrounding widgets blend in.
DARK_THEME = Theme(
    name="dark",

    bg="#1E1E1E",
    bg_panel="#252526",
    bg_elevated="#2D2D30",
    bg_input="#1E1E1E",
    bg_hover="#2A2D2E",
    bg_selected="#094771",
    bg_selected_inactive="#37373D",
    bg_alternate="#2A2A2A",
    border="#3F3F46",
    border_focus="#007ACC",

    text="#D4D4D4",
    text_dim="#8B8B8B",
    text_disabled="#6A6A6A",
    text_on_accent="#FFFFFF",

    accent="#007ACC",
    accent_hover="#1F8AD2",
    accent_pressed="#005A9E",

    graph_selection="#FFFFFF",
    graph_edge="#343434",
    graph_wip="#6AB9FF",
    graph_stash="#F2B84E",
    graph_header="#252526", graph_hover="#2A3038", graph_selected="#263E61",
    link="#75BFFF", success="#8BD29A", danger="#FF9B94", warning="#FFDA92",
    bg_added="#1A4020", bg_removed="#402020", bg_changed="#40311E", bg_info="#1A3040",
    bg_added_strong="#226F3A", bg_removed_strong="#893039", bg_info_strong="#234F73",
    diff_added_text="#ACE5AC", diff_removed_text="#E5ACAC", diff_info_text="#8CBED2",
    scrollbar="#595B62", path_added="#7CE38B", path_removed="#F08A7E",
    stage=ActionColors("#19763B", "#116632", "#116632", "#19763B", "#FFFFFF",
                       row_fills=("#3FB950", "#46C75A")),
    discard=ActionColors("#B43137", "#99262C", "#99262C", "#B43137", "#FFFFFF",
                         row_fills=("#E8685A", "#ED7A6E")),
    commit_bg="#007ACC",
    stash_text="#D9C4FF", stash_hover="#403558",
    branch_colors=_DARK_LANES,
)


# Same slot order as BRANCH_PALETTE. Lines and node rings need enough colour
# to stand out on white, even at the thinnest graph zoom.
_LIGHT_LANES = (
    "#29A362", "#5189ED", "#E26261", "#CB831B", "#926CEC", "#169DAA", "#D75A9C", "#4D9D88",
    "#DE7328", "#8490A2", "#A17CD3", "#5C9B2B", "#819A2A", "#3E97DC", "#CF6863", "#B88A08",
    "#AB65D5", "#1C9FBF", "#F15589", "#719C62", "#C7784D", "#738BAA", "#BB76CC", "#39A745",
    "#248FA4", "#E67254", "#B08C46", "#6F81EB", "#359CC9", "#BC884C", "#C75F7D", "#DE774F",
    "#9D9347", "#16A381", "#D85CBB", "#BA775B", "#238EDD", "#9D82CC", "#CA7C58", "#689F36",
)


LIGHT_THEME = Theme(
    name="light",
    bg="#FFFFFF", bg_input="#FFFFFF", bg_panel="#F4F6F9", bg_elevated="#EBEFF5",
    bg_hover="#DFE8F3", bg_alternate="#F8FAFC", bg_selected="#185D99",
    bg_selected_inactive="#DAE6F3", border="#BFCBDC", border_focus="#115DA4",
    text="#192639", text_dim="#465870", text_disabled="#697584", text_on_accent="#FFFFFF",
    accent="#145FA3", accent_hover="#0D518E", accent_pressed="#0A4374",
    graph_selection="#367ECC", graph_edge="#97A8BB", graph_wip="#2375B8",
    graph_stash="#BB8525", graph_header="#E7EDF5", graph_hover="#EFF5FC",
    graph_selected="#D4E7FB", link="#105598", success="#146537", danger="#A62A36",
    warning="#834908", bg_added="#DEF5E6", bg_removed="#FDE6E5", bg_changed="#FFF0CF",
    bg_info="#E1EEFC", bg_added_strong="#9BE2B5", bg_removed_strong="#FFBCBC",
    bg_info_strong="#A8D4FA", diff_added_text="#124B2D", diff_removed_text="#772028",
    diff_info_text="#234763", scrollbar="#97A9BF",
    path_added="#0F6330", path_removed="#A32936",
    stage=ActionColors("#C5F2D9", "#94E7B8", "#72DCA3", "#71C99A", "#105937"),
    discard=ActionColors("#FFD6D8", "#FFC0C3", "#FFB0B7", "#F39CA2", "#932733"),
    commit_bg="#145FA3",
    stash_text="#6041A1", stash_hover="#EBE5FF",
    branch_colors=_LIGHT_LANES,
)

_THEMES = {"dark": DARK_THEME, "light": LIGHT_THEME}


def get_theme(name: str) -> Theme:
    """An unsupported name is recoverable, including in an older config."""
    theme = _THEMES.get(name) if isinstance(name, str) else None
    if theme is None:
        warnings.warn(f"Unknown theme {name!r}, falling back to 'dark'.", UserWarning, stacklevel=2)
        return DARK_THEME
    return theme


def theme_from_config(config: dict) -> Theme:
    """Build the effective theme from a normalized or partially edited config."""
    theme = get_theme(config.get("theme", "dark"))
    return replace(
        theme, branch_colors=tuple(config.get("branch_colors") or theme.branch_colors),
        graph_font_size=config.get("graph_font_size", 0),
        diff_font_size=config.get("diff_font_size", 0),
    )


def contrast_text(background: str | QColor) -> str:
    """Pick the higher WCAG contrast of black and white on an opaque background."""
    def linear(channel: float) -> float:
        return channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4

    r, g, b, _ = QColor(background).getRgbF()
    luminance = 0.2126 * linear(r) + 0.7152 * linear(g) + 0.0722 * linear(b)
    return "#000000" if (luminance + 0.05) ** 2 >= 0.0525 else "#FFFFFF"


class _ThemeState(QObject):
    changed = Signal(object)
    theme = DARK_THEME


def _state(app: QApplication) -> _ThemeState:
    state = getattr(app, "_gitpy_theme", None)
    if state is None:
        state = app._gitpy_theme = _ThemeState(app)
    return state


def current_theme() -> Theme:
    app = QApplication.instance()
    return _state(app).theme if app else DARK_THEME


def watch_theme(callback: Callable[[Theme], None]) -> None:
    """Connect a QObject method. Qt disconnects it when its widget is destroyed."""
    _state(QApplication.instance()).changed.connect(callback)


def stylesheet_for_theme(theme: Theme) -> str:
    """Return a Qt stylesheet that paints every widget in ``theme``.

    The template uses simple ``{name}`` substitution so a test can
    feed a synthetic theme and assert the right colours land in the
    right selectors.
    """
    return _QSS_TEMPLATE.format(**theme.__dict__)


_QSS_TEMPLATE = """\
/* === git-py theme === */

QMainWindow,
QDialog {{
    background-color: {bg};
    color: {text};
}}

QWidget {{
    color: {text};
}}

/* --- repo tab bar --- */

QToolBar#repo-tab-toolbar {{
    background-color: {bg_elevated};
    border: none;
    padding: 0;
    spacing: 0;
}}

QToolBar#repo-tab-toolbar::separator {{
    background: transparent;
    width: 0;
    margin: 0;
}}

QWidget#repo-bar {{
    background-color: {bg_elevated};
    border-bottom: 1px solid {border};
}}

QWidget#repo-bar > QTabBar {{
    background-color: transparent;
    qproperty-drawBase: 0;
}}

QWidget#repo-bar > QTabBar::tab {{
    background-color: transparent;
    padding: 0 5px 0 10px;
    border: 1px solid transparent;
    border-top-width: 2px;
    border-bottom: none;
    margin: 0 2px 0 0;
    border-top-left-radius: 8px;
    border-top-right-radius: 8px;
}}

/* Keep the Qt drag preview opaque. The bar paints its own hover and selection. */
QWidget#repo-bar > QTabBar::tab:selected {{
    background-color: {bg_panel};
    border-color: {border};
    border-top-color: {link};
}}

QWidget#repo-bar > QTabBar[stacked="true"]::tab {{
    background-color: {bg_panel};
    border: 1px solid {border};
    border-radius: 8px;
    margin: 0 5px 0 0;
}}

QWidget#repo-bar > QTabBar[stacked="true"]::tab:selected {{
    background-color: {bg};
    border: 1px solid {link};
}}

QPushButton#repo-add-btn, QPushButton#repo-more-btn {{
    background-color: transparent;
    color: {text_dim};
    border: none;
    border-radius: 6px;
    font-size: 18px;
    min-width: 28px;
    padding: 0;
    margin: 0;
}}

QPushButton#repo-more-btn {{
    font-size: 12px;
    font-weight: bold;
}}

QPushButton#repo-add-btn:hover, QPushButton#repo-more-btn:hover {{
    background-color: {bg_hover};
    color: {text};
}}

QPushButton#repo-add-btn:pressed, QPushButton#repo-more-btn:pressed {{
    background-color: {bg_selected_inactive};
}}

QPushButton#repo-add-btn:focus, QPushButton#repo-more-btn:focus {{
    border: 1px solid {border_focus};
}}

/* --- menus / toolbars / status bar --- */

QMenuBar {{
    background-color: {bg_elevated};
    color: {text};
    border-bottom: 1px solid {border};
    padding: 2px 4px;
}}

QMenuBar::item {{
    background: transparent;
    padding: 4px 10px;
    border-radius: 2px;
}}

QMenuBar::item:selected {{
    background-color: {bg_hover};
}}

QMenu {{
    background-color: {bg_elevated};
    color: {text};
    border: 1px solid {border};
    padding: 4px 0;
}}

QMenu::item {{
    padding: 5px 24px 5px 24px;
    border: none;
}}

QMenu::item:selected {{
    background-color: {bg_selected};
    color: {text_on_accent};
}}

QMenu::separator {{
    height: 1px;
    background: {border};
    margin: 4px 8px;
}}

QToolBar {{
    background-color: {bg_elevated};
    border-bottom: 1px solid {border};
    padding: 2px;
    spacing: 4px;
}}

QToolBar::separator {{
    background: {border};
    width: 1px;
    margin: 4px 4px;
}}

QToolButton {{
    background: transparent;
    color: {text};
    padding: 4px 8px;
    border: 1px solid transparent;
    border-radius: 2px;
}}

QToolButton:hover {{
    background-color: {bg_hover};
    border-color: {border};
}}

QToolButton:pressed {{
    color: {text_on_accent};
    background-color: {bg_selected};
}}

QToolButton:disabled {{
    color: {text_disabled};
}}

QToolBar#git-toolbar {{
    background: {bg_panel};
    padding: 0;
    spacing: 0;
    border: none;
    border-bottom: 1px solid {border};
}}
QToolBar[gitGroup="true"] {{
    background: transparent;
    padding: 0;
    border: none;
    spacing: 1px;
}}
QToolBar[gitGroup="true"] QToolButton,
QToolButton[sshCommand="true"] {{
    padding: 1px;
    font-size: 12px;
    font-weight: bold;
    border-radius: 6px;
}}
QToolButton[gitAction="fetch"]:enabled,
QToolButton[gitAction="pull"]:enabled {{ color: {link}; }}
QToolButton[gitAction="push"]:enabled {{ color: {success}; }}
QToolButton[sshCommand="true"]:enabled:hover {{ background-color: {bg_hover}; }}
QToolButton[sshCommand="true"]:enabled:focus {{ border-color: {border_focus}; }}
QToolBar#stash-toolbar QToolButton:enabled,
QToolButton[gitAction="stash_push"]:enabled {{ color: {stash_text}; }}
QToolBar[gitGroup="true"] QToolButton:enabled:focus {{ border-color: {border_focus}; }}
QFrame#git-group-divider {{ background: {border}; border: none; }}
QLabel#diffColumnHeader {{
    background: {bg_panel};
    border-top: 1px solid {border};
    padding: 4px 0;
}}
QLabel[gitCount] {{
    font-size: 10px;
    font-weight: bold;
    border-radius: 6px;
    background-color: {bg_info};
    color: {link};
}}
QLabel[gitCount="push"] {{ background-color: {bg_added}; color: {success}; }}
QLabel[gitCount]:disabled {{ background-color: {bg_elevated}; color: {text_disabled}; }}
QLineEdit#commitSearch {{ border-radius: 6px; }}
QLineEdit#commitSearch QToolButton {{
    padding: 2px 4px;
}}

QToolButton#ai-prompt-preset {{
    background-color: {bg_elevated};
    border-color: {border};
}}

QToolButton#ai-prompt-preset:checked {{
    background-color: {bg_selected};
    border-color: {accent};
    color: {text_on_accent};
}}

QStatusBar {{
    background-color: {bg_elevated};
    color: {text};
    border-top: 1px solid {border};
}}

QStatusBar::item {{
    border: none;
}}

/* --- splitters / tabs --- */

QSplitter::handle {{
    background-color: {border};
}}

QSplitter::handle:horizontal {{
    width: 1px;
}}

QSplitter::handle:vertical {{
    height: 1px;
}}

QTabWidget::pane {{
    border: 1px solid {border};
    background-color: {bg_panel};
    top: -1px;
}}

QTabBar {{
    background-color: {bg_elevated};
    qproperty-drawBase: 0;
}}

QTabBar::tab {{
    background-color: {bg_elevated};
    color: {text_dim};
    padding: 6px 14px;
    border: 1px solid transparent;
    border-bottom: none;
    margin-right: 1px;
}}

QTabBar::tab:hover {{
    color: {text};
}}

QTabBar::tab:selected {{
    background-color: {bg_panel};
    color: {text};
    border-color: {border};
    border-bottom-color: {bg_panel};
}}

/* --- inputs --- */

QAbstractSpinBox,
QLineEdit,
QPlainTextEdit,
QTextEdit {{
    background-color: {bg_input};
    color: {text};
    border: 1px solid {border};
    border-radius: 2px;
    padding: 4px;
    selection-background-color: {bg_selected};
    selection-color: {text_on_accent};
}}

QAbstractSpinBox:focus,
QLineEdit:focus,
QPlainTextEdit:focus,
QTextEdit:focus {{
    border-color: {border_focus};
}}

QAbstractSpinBox:disabled,
QLineEdit:disabled,
QPlainTextEdit:disabled,
QTextEdit:disabled {{
    color: {text_disabled};
    background-color: {bg_panel};
}}

QPlainTextEdit,
QTextEdit {{
    font-family: Consolas, "Courier New", monospace;
}}

QComboBox {{
    background-color: {bg_input};
    color: {text};
    border: 1px solid {border};
    border-radius: 2px;
    padding: 4px 24px 4px 8px;
    selection-background-color: {bg_selected};
}}

QComboBox:hover {{
    border-color: {border_focus};
}}

QComboBox QAbstractItemView {{
    background-color: {bg_elevated};
    color: {text};
    border: 1px solid {border};
    selection-background-color: {bg_selected};
    selection-color: {text_on_accent};
    outline: 0;
}}

/* --- buttons --- */

QPushButton {{
    background-color: {bg_elevated};
    color: {text};
    border: 1px solid {border};
    border-radius: 2px;
    padding: 5px 14px;
    min-width: 60px;
}}

QPushButton:hover {{
    background-color: {bg_hover};
    border-color: {border_focus};
}}

QPushButton:pressed {{
    background-color: {bg_selected};
    color: {text_on_accent};
}}

QPushButton:disabled {{
    color: {text_disabled};
    background-color: {bg_panel};
    border-color: {border};
}}

QPushButton:focus {{ border-color: {border_focus}; }}

QPushButton[role="primary"]:enabled,
QPushButton:default:enabled {{
    background-color: {accent};
    color: {text_on_accent};
    border-color: {accent};
}}

QPushButton[role="primary"]:enabled:hover,
QPushButton:default:enabled:hover {{
    background-color: {accent_hover};
    border-color: {accent_hover};
}}

QPushButton[role="primary"]:enabled:pressed,
QPushButton:default:enabled:pressed {{
    background-color: {accent_pressed};
    border-color: {accent_pressed};
}}

QPushButton[role="success"]:enabled {{ color: {success}; }}
QPushButton[role="danger"]:enabled {{ color: {danger}; }}
QPushButton[role="warning"]:enabled {{ color: {warning}; }}

QPushButton[role="stage"], QPushButton[role="discard"] {{
    border-radius: 3px;
    padding: 4px 10px;
    font-weight: 600;
}}
QPushButton[role="stage"]:enabled {{
    background-color: {stage.bg};
    color: {stage.text};
    border-color: {stage.border};
}}
QPushButton[role="stage"]:enabled:hover {{ background-color: {stage.hover}; }}
QPushButton[role="stage"]:enabled:pressed {{ background-color: {stage.pressed}; }}
QPushButton[role="discard"]:enabled {{
    background-color: {discard.bg};
    color: {discard.text};
    border-color: {discard.border};
}}
QPushButton[role="discard"]:enabled:hover {{ background-color: {discard.hover}; }}
QPushButton[role="discard"]:enabled:pressed {{ background-color: {discard.pressed}; }}
QPushButton[role="stage"]:enabled:focus,
QPushButton[role="discard"]:enabled:focus {{ border-color: {border_focus}; }}

/* --- working tree, draft and selected commit --- */
QWidget#changesPanel, QWidget#changeHeader, QWidget#changesPanel QListView,
QWidget#commitDetail, QWidget#commitDetail QListWidget,
QWidget#commitDetail QScrollArea, QWidget#commitSummary {{
    background-color: {bg};
    border: none;
}}
QWidget#changesPanel QSplitter::handle:vertical,
QWidget#commitDetail QSplitter::handle:vertical {{
    height: 6px;
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
        stop:0.32 {bg}, stop:0.33 {border}, stop:0.67 {border}, stop:0.68 {bg});
}}
QWidget#changesPanel QSplitter::handle:vertical:enabled:hover,
QWidget#commitDetail QSplitter::handle:vertical:enabled:hover {{
    background: {link};
}}
QToolButton#copyCommitSha {{
    color: {link};
    font-family: Consolas, monospace;
    font-size: 13px;
    font-weight: 400;
}}
QWidget#changesBar {{ background-color: {bg_panel}; border-bottom: 1px solid {border}; }}
QLabel#changesTitle {{ font-size: 15px; font-weight: 600; }}
QLabel#changesBranch {{ color: {link}; font-size: 12px; }}
QWidget#changeHeader QLabel {{ font-size: 12px; }}
QWidget#changeHeader QLabel#groupSize {{
    background: {bg_hover};
    border-radius: 4px;
    padding: 0 4px;
}}
QToolButton[panelButton="true"] {{
    background: transparent;
    border: 1px solid transparent;
    border-radius: 5px;
    padding: 1px 3px;
    font-size: 13px;
    font-weight: 600;
}}
QToolButton[panelButton="true"]:focus {{ border-color: {border_focus}; }}
QToolButton[panelButton="true"]::menu-indicator {{ image: none; width: 0; }}
QToolButton#stageGroup, QToolButton#commitHooks {{
    font-size: 12px;
    font-weight: 400;
}}
QToolButton#stageGroup:enabled {{ color: {link}; }}
QToolButton#commitHooks:enabled {{ color: {text_dim}; }}
QWidget#commit-block {{
    background-color: {bg_panel};
}}
QWidget#commit-block QCheckBox {{ font-size: 12px; }}
QWidget#commitEditor {{
    background: {bg_input};
    border: 1px solid {border};
    border-radius: 5px;
}}
QWidget#commitEditor QLineEdit, QWidget#commitEditor QPlainTextEdit {{
    font-family: "Segoe UI", sans-serif;
    font-size: 13px;
    padding: 4px;
    border: none;
    border-radius: 0;
}}
QWidget#commitEditor QPlainTextEdit {{
    padding: 4px 6px;
    border-top: 1px solid {border};
}}
QWidget#commitEditor QLineEdit:focus, QWidget#commitEditor QPlainTextEdit:focus {{
    border-bottom: 1px solid {border_focus};
}}
QPushButton#commitChanges {{ padding: 5px; font-weight: 600; font-size: 13px; border-radius: 5px; }}
QPushButton#commitChanges:enabled {{ background: {commit_bg}; border-color: {commit_bg}; }}
QPushButton#commitChanges:enabled:hover {{
    background: {accent_hover};
    border-color: {accent_hover};
}}
QPushButton#commitChanges:enabled:focus {{ border-color: {text_on_accent}; }}
QPushButton#commitChanges QLabel {{ font-size: 11px; color: {text_on_accent}; }}
QPushButton#commitChanges QLabel:disabled {{ color: {text_disabled}; }}
QWidget#bisectPanel, QWidget#bisectBody, QScrollArea#bisectScroll, QWidget#submoduleDetails {{
    background-color: {bg};
}}
QTextEdit#commitSubject, QTextEdit#commitBody, QTextEdit#commitAuthor {{
    background: {bg};
    font-family: "Segoe UI", sans-serif;
    font-size: 12px;
    padding: 0;
    border: none;
}}
QTextEdit#commitSubject {{ font-size: 15px; font-weight: 600; }}
QTextEdit#commitBody {{ font-size: 13px; }}
QRadioButton[role="revision"] {{
    padding: 5px 8px;
    font-family: Consolas, monospace;
    border-radius: 3px;
}}
QRadioButton[role="revision"]:checked {{
    background: {bg_selected};
    color: {text_on_accent};
}}
QRadioButton[role="revision"]:disabled {{ color: {text_dim}; }}
QTableView::drop-indicator {{ background: {accent}; height: 2px; }}

QDialogButtonBox {{
    background: transparent;
}}

/* --- lists / trees / tables --- */

QListView#amendFiles,
QListView#revisionFiles,
QListWidget,
QTreeWidget,
QTableView,
QTableWidget {{
    background-color: {bg_panel};
    color: {text};
    border: 1px solid {border};
    alternate-background-color: {bg_alternate};
    selection-background-color: {bg_selected};
    selection-color: {text_on_accent};
    outline: 0;
}}

QTreeWidget#branchTree {{ background-color: {bg}; border: none; }}
QTreeWidget#sshReferences::item {{ padding: 3px 1px; }}
QTreeWidget#commandList::item,
QListView#amendFiles::item,
QListView#revisionFiles::item {{
    padding: 6px 8px;
}}

QListView#amendFiles::item:hover,
QListView#revisionFiles::item:hover,
QListWidget::item:hover,
QTreeWidget::item:hover {{
    background-color: {bg_hover};
}}

QListView#amendFiles::item:selected,
QListView#revisionFiles::item:selected,
QListWidget::item:selected,
QTreeWidget::item:selected {{
    background-color: {bg_selected};
    color: {text_on_accent};
}}

QTreeWidget::branch {{
    background: transparent;
}}

QHeaderView::section {{
    background-color: {bg_elevated};
    color: {text_dim};
    padding: 4px 8px;
    border: none;
    border-right: 1px solid {border};
    border-bottom: 1px solid {border};
}}

QTableView, QTableWidget {{
    gridline-color: {border};
}}

/* --- progress bar / scrollbars / tooltips --- */

QProgressBar {{
    background-color: {bg_panel};
    color: {text};
    border: 1px solid {border};
    border-radius: 2px;
    text-align: center;
}}

QProgressBar::chunk {{
    background-color: {accent};
    width: 12px;
}}

QToolTip {{
    background-color: {bg_elevated};
    color: {text};
    border: 1px solid {border};
    padding: 4px;
}}

QScrollBar:vertical {{
    background: {bg_panel};
    width: 12px;
    margin: 0;
}}

QScrollBar::handle:vertical {{
    background: {scrollbar};
    min-height: 24px;
    border-radius: 3px;
}}

QScrollBar::handle:vertical:hover {{
    background: {border_focus};
}}

QScrollBar::add-line:vertical,
QScrollBar::sub-line:vertical {{
    height: 0;
    background: none;
}}

QScrollBar:horizontal {{
    background: {bg_panel};
    height: 12px;
    margin: 0;
}}

QScrollBar::handle:horizontal {{
    background: {scrollbar};
    min-width: 24px;
    border-radius: 3px;
}}

QScrollBar::handle:horizontal:hover {{
    background: {border_focus};
}}

QScrollBar::add-line:horizontal,
QScrollBar::sub-line:horizontal {{
    width: 0;
    background: none;
}}

/* --- graph widget --- */

QGraphicsView {{
    background-color: {bg};
    border: none;
}}

/* --- labels --- */

QLabel {{
    background: transparent;
    color: {text};
}}

QLabel[role="warning"] {{ color: {warning}; }}
QLabel[role="success"] {{ color: {success}; }}
QLabel[role="danger"] {{ color: {danger}; }}
QLabel[role="hint"] {{ color: {text_dim}; }}
QLabel[role="caution"] {{
    background-color: {bg_changed};
    color: {warning};
    padding: 8px;
    border-radius: 4px;
}}

QLabel:disabled {{
    color: {text_disabled};
}}
"""


def apply_theme(app: QApplication, theme: Theme) -> None:
    """Install colours for native controls, QSS and the currently open custom views."""
    state = _state(app)
    sheet = stylesheet_for_theme(theme)
    if (state.theme == theme and app.styleSheet() == sheet
            and app.palette().color(QPalette.ColorRole.Window) == QColor(theme.bg)):
        return
    state.theme = theme
    palette = QPalette()
    role = QPalette.ColorRole
    for key, value in {
        role.Window: theme.bg, role.WindowText: theme.text, role.Base: theme.bg_input,
        role.AlternateBase: theme.bg_alternate, role.Text: theme.text,
        role.Button: theme.bg_elevated, role.ButtonText: theme.text,
        role.Highlight: theme.bg_selected, role.HighlightedText: theme.text_on_accent,
        role.PlaceholderText: theme.text_dim, role.Link: theme.link,
        role.ToolTipBase: theme.bg_elevated, role.ToolTipText: theme.text,
    }.items():
        palette.setColor(key, QColor(value))
    for key in (role.WindowText, role.Text, role.ButtonText):
        palette.setColor(QPalette.ColorGroup.Disabled, key, QColor(theme.text_disabled))
    app.setPalette(palette)
    if app.styleSheet() != sheet:
        app.setStyleSheet(sheet)
    state.changed.emit(theme)


__all__ = [
    "DARK_THEME", "LIGHT_THEME", "Theme", "apply_theme", "contrast_text",
    "current_theme", "get_theme", "stylesheet_for_theme", "theme_from_config", "watch_theme",
]

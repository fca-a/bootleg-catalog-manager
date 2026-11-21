"""Application-wide White / Modern / Dark themes.

``white`` is the original, pre-theme-phase look: Fusion with its
standard palette and no stylesheet at all.  ``modern`` is the light QSS
introduced with the theme phase.  ``dark`` pairs a dark palette with a
dark QSS, because several widgets (viewports, headers, menus) paint
from palette roles rather than from the stylesheet alone.

The QSS covers the surfaces the app actually shows: main window and
dialogs, menus, the recording table and its header, text inputs and
combo boxes, buttons and scroll bars.  Widgets that paint their own
content (the export preview page, chrome bands, the layout designer
canvas) are deliberately left alone so their page geometry — and
therefore the PDF export — never depends on the active theme.
"""

from __future__ import annotations

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication

#: Theme identifiers in display order.
THEMES = ["white", "modern", "dark"]


class _ThemeNotifier(QObject):
    """Relays applied theme names to widgets that restyle themselves.

    Most of the UI follows ``apply_theme`` automatically, but widgets
    that paint a fixed-metaphor surface (the preview's white page on a
    desk) need to recolour themselves when the theme changes.
    """

    theme_changed = Signal(str)


theme_notifier = _ThemeNotifier()

#: The pre-theme-phase look: native Fusion, no stylesheet.
WHITE_STYLESHEET = ""

MODERN_STYLESHEET = """
/* Modern theme — neutral greys, white panels, blue selection. */
QMainWindow, QDialog {
    background-color: #F3F3F3;
}
QMenuBar {
    background-color: #FFFFFF;
    color: #1F1F1F;
    border-bottom: 1px solid #C6C6C6;
}
QMenuBar::item {
    background: transparent;
    padding: 4px 10px;
}
QMenuBar::item:selected {
    background-color: #E8E8E8;
}
QMenu {
    background-color: #FFFFFF;
    color: #1F1F1F;
    border: 1px solid #C6C6C6;
}
QMenu::item {
    padding: 5px 24px 5px 20px;
}
QMenu::item:selected {
    background-color: #CDE4F7;
    color: #000000;
}
QMenu::separator {
    height: 1px;
    background: #C6C6C6;
    margin: 4px 8px;
}
QToolTip {
    background-color: #FFFFFF;
    color: #1F1F1F;
    border: 1px solid #C6C6C6;
    padding: 3px 6px;
}
QTableView, QTableWidget, QListWidget, QTreeView {
    background-color: #FFFFFF;
    alternate-background-color: #F7F7F7;
    color: #1F1F1F;
    gridline-color: #DADADA;
    border: 1px solid #C6C6C6;
    selection-background-color: #CDE4F7;
    selection-color: #000000;
}
QHeaderView::section {
    background-color: #ECECEC;
    color: #1F1F1F;
    border: none;
    border-right: 1px solid #C6C6C6;
    border-bottom: 1px solid #C6C6C6;
    padding: 4px 6px;
}
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QTextEdit, QPlainTextEdit {
    background-color: #FFFFFF;
    color: #1F1F1F;
    border: 1px solid #C6C6C6;
    border-radius: 3px;
    padding: 3px 5px;
}
QLineEdit:disabled, QComboBox:disabled, QTextEdit:disabled {
    color: #8A8A8A;
}
QComboBox QAbstractItemView {
    background-color: #FFFFFF;
    color: #1F1F1F;
    selection-background-color: #CDE4F7;
    selection-color: #000000;
}
QPushButton {
    background-color: #F5F5F5;
    color: #1F1F1F;
    border: 1px solid #C6C6C6;
    border-radius: 3px;
    padding: 4px 12px;
}
QPushButton:hover {
    background-color: #E8E8E8;
}
QPushButton:pressed {
    background-color: #DCDCDC;
}
QPushButton:disabled {
    color: #8A8A8A;
    background-color: #F0F0F0;
}
QScrollBar:vertical {
    background: #F3F3F3;
    width: 12px;
    margin: 0;
}
QScrollBar::handle:vertical {
    background: #B8B8B8;
    min-height: 24px;
    border-radius: 4px;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0;
}
QScrollBar:horizontal {
    background: #F3F3F3;
    height: 12px;
    margin: 0;
}
QScrollBar::handle:horizontal {
    background: #B8B8B8;
    min-width: 24px;
    border-radius: 4px;
}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
    width: 0;
}
"""

DARK_STYLESHEET = """
/* Dark theme — VS Code-like greys, dark panels, blue selection.
   Only named containers are painted; there is deliberately no blanket
   QWidget/QFrame background rule, so self-painted surfaces such as the
   preview page and its header/footer bands keep their own colours. */
QMainWindow, QDialog {
    background-color: #1E1E1E;
}
QMenuBar {
    background-color: #252526;
    color: #D4D4D4;
    border-bottom: 1px solid #3C3C3C;
}
QMenuBar::item {
    background: transparent;
    padding: 4px 10px;
}
QMenuBar::item:selected {
    background-color: #3C3C3C;
}
QMenu {
    background-color: #252526;
    color: #D4D4D4;
    border: 1px solid #3C3C3C;
}
QMenu::item {
    padding: 5px 24px 5px 20px;
}
QMenu::item:selected {
    background-color: #094771;
    color: #FFFFFF;
}
QMenu::separator {
    height: 1px;
    background: #3C3C3C;
    margin: 4px 8px;
}
QToolTip {
    background-color: #252526;
    color: #D4D4D4;
    border: 1px solid #3C3C3C;
    padding: 3px 6px;
}
QTableView, QTableWidget, QListWidget, QTreeView {
    background-color: #1E1E1E;
    alternate-background-color: #252526;
    color: #D4D4D4;
    gridline-color: #3C3C3C;
    border: 1px solid #3C3C3C;
    selection-background-color: #094771;
    selection-color: #FFFFFF;
}
QHeaderView::section {
    background-color: #2D2D2D;
    color: #D4D4D4;
    border: none;
    border-right: 1px solid #3C3C3C;
    border-bottom: 1px solid #3C3C3C;
    padding: 4px 6px;
}
QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QTextEdit, QPlainTextEdit {
    background-color: #252526;
    color: #D4D4D4;
    border: 1px solid #3C3C3C;
    border-radius: 3px;
    padding: 3px 5px;
}
QLineEdit:disabled, QComboBox:disabled, QTextEdit:disabled {
    color: #7A7A7A;
}
QComboBox QAbstractItemView {
    background-color: #252526;
    color: #D4D4D4;
    selection-background-color: #094771;
    selection-color: #FFFFFF;
}
QPushButton {
    background-color: #252526;
    color: #D4D4D4;
    border: 1px solid #3C3C3C;
    border-radius: 3px;
    padding: 4px 12px;
}
QPushButton:hover {
    background-color: #3C3C3C;
}
QPushButton:pressed {
    background-color: #2A2A2A;
}
QPushButton:disabled {
    color: #7A7A7A;
    background-color: #2A2A2A;
}
QScrollBar:vertical {
    background: #1E1E1E;
    width: 12px;
    margin: 0;
}
QScrollBar::handle:vertical {
    background: #5A5A5A;
    min-height: 24px;
    border-radius: 4px;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0;
}
QScrollBar:horizontal {
    background: #1E1E1E;
    height: 12px;
    margin: 0;
}
QScrollBar::handle:horizontal {
    background: #5A5A5A;
    min-width: 24px;
    border-radius: 4px;
}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
    width: 0;
}
"""


def dark_palette() -> QPalette:
    """Return the palette used by the dark theme.

    QSS alone does not recolour every surface: item views (tables,
    lists), header sections and menus also paint from palette roles such
    as ``Base``, ``Button`` and ``Window``.  Setting those roles is what
    makes the dark theme actually look dark on every widget.
    """
    palette = QPalette()
    background = QColor("#1E1E1E")
    panel = QColor("#252526")
    text = QColor("#D4D4D4")
    disabled = QColor("#7A7A7A")

    palette.setColor(QPalette.ColorRole.Window, background)
    palette.setColor(QPalette.ColorRole.WindowText, text)
    palette.setColor(QPalette.ColorRole.Base, background)
    palette.setColor(QPalette.ColorRole.AlternateBase, background)
    palette.setColor(QPalette.ColorRole.Text, text)
    palette.setColor(QPalette.ColorRole.Button, panel)
    palette.setColor(QPalette.ColorRole.ButtonText, text)
    palette.setColor(QPalette.ColorRole.BrightText, QColor("#FFFFFF"))
    palette.setColor(QPalette.ColorRole.Highlight, QColor("#094771"))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#FFFFFF"))
    palette.setColor(QPalette.ColorRole.ToolTipBase, panel)
    palette.setColor(QPalette.ColorRole.ToolTipText, text)
    palette.setColor(QPalette.ColorRole.PlaceholderText, disabled)
    palette.setColor(QPalette.ColorRole.Light, QColor("#3C3C3C"))
    palette.setColor(QPalette.ColorRole.Midlight, QColor("#333333"))
    palette.setColor(QPalette.ColorRole.Mid, QColor("#2D2D2D"))
    palette.setColor(QPalette.ColorRole.Dark, QColor("#1A1A1A"))
    palette.setColor(QPalette.ColorRole.Shadow, QColor("#111111"))
    # Disabled text must stay readable on the dark panels.
    for role in (
        QPalette.ColorRole.WindowText,
        QPalette.ColorRole.Text,
        QPalette.ColorRole.ButtonText,
    ):
        palette.setColor(QPalette.ColorGroup.Disabled, role, disabled)
    return palette


def current_theme(app: QApplication | None) -> str:
    """Return the theme name matching *app*'s live stylesheet.

    Used to keep the ``View -> Theme`` radio checkmarks in sync without
    re-reading the settings file (which may live in a user-only path).
    """
    if app is None:
        return "modern"
    sheet = app.styleSheet()
    if sheet == DARK_STYLESHEET:
        return "dark"
    if sheet == MODERN_STYLESHEET:
        return "modern"
    if sheet == WHITE_STYLESHEET:
        return "white"
    return "modern"


def apply_theme(app: QApplication | None, theme_name: str) -> None:
    """Apply ``"white"``, ``"modern"`` or ``"dark"`` to *app*.

    Fusion is ensured every time so QSS behaves the same on every
    platform.  ``white``/``modern`` reset to the style's standard palette;
    ``dark`` installs its palette *before* the stylesheet, because some
    widgets resolve their colours from palette roles only.  Unknown names
    fall back to ``modern``; ``app is None`` is a no-op so callers never
    have to guard the lookup themselves.
    """
    if app is None:
        return
    # Re-installing Fusion forces a repolish of every live widget, so only
    # do it when another style is actually active.
    style = app.style()
    if style is None or style.name().lower() != "fusion":
        app.setStyle("Fusion")
    if theme_name not in THEMES:
        theme_name = "modern"

    if theme_name == "dark":
        palette = dark_palette()
    else:
        palette = app.style().standardPalette()
    # Palette and stylesheet are only touched when they actually change;
    # both operations repolish the whole widget tree.
    if app.palette() != palette:
        app.setPalette(palette)

    hints = app.styleHints()
    if hints is not None:
        scheme = Qt.ColorScheme.Dark if theme_name == "dark" else Qt.ColorScheme.Light
        hints.setColorScheme(scheme)

    stylesheets = {
        "white": WHITE_STYLESHEET,
        "modern": MODERN_STYLESHEET,
        "dark": DARK_STYLESHEET,
    }
    stylesheet = stylesheets[theme_name]
    if app.styleSheet() != stylesheet:
        app.setStyleSheet(stylesheet)
    theme_notifier.theme_changed.emit(theme_name)

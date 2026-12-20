"""Tests for the White / Modern / Dark theme module.

``apply_theme`` is the single entry point the app uses at startup and
from the View -> Theme menu / Settings dialog.  These tests pin the
three names, the stylesheet each one installs, the dark palette (which
is what actually recolours viewports, headers and menus) and the
widget-level resolution of those palette roles.
"""

from __future__ import annotations

import gc
import os
from unittest.mock import MagicMock

import pytest
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QHeaderView,
    QMainWindow,
    QMenu,
    QPushButton,
    QTableWidget,
    QWidget,
)

from bootleg_catalog.ui.theme import (
    DARK_STYLESHEET,
    MODERN_STYLESHEET,
    THEMES,
    WHITE_STYLESHEET,
    apply_theme,
    current_theme,
    dark_palette,
    theme_notifier,
)


@pytest.fixture
def qt_app() -> QApplication:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


@pytest.fixture(autouse=True)
def _drop_stale_windows(qt_app: QApplication):
    """Discard windows left behind by earlier test modules.

    ``apply_theme`` repolishes every live widget, so a test module that
    runs last would otherwise pay for every leaked widget from the rest
    of the suite.  This module is self-contained; nothing else needs its
    leftovers.
    """
    stale = list(qt_app.topLevelWidgets())
    for widget in stale:
        widget.hide()
        widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    stale.clear()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    gc.collect()
    yield


@pytest.fixture(autouse=True)
def _restore_app_theme(qt_app: QApplication):
    """Leave the shared QApplication exactly as it was found."""
    stylesheet = qt_app.styleSheet()
    palette = QPalette(qt_app.palette())
    yield
    if qt_app.styleSheet() != stylesheet:
        qt_app.setStyleSheet(stylesheet)
    if qt_app.palette() != palette:
        qt_app.setPalette(palette)


# ---------------------------------------------------------------------------
# Theme names and stylesheet contents
# ---------------------------------------------------------------------------


class TestThemeNames:
    def test_theme_names_in_display_order(self) -> None:
        assert THEMES == ["white", "modern", "dark"]

    def test_white_is_native_fusion_without_qss(self) -> None:
        assert WHITE_STYLESHEET == ""

    def test_modern_is_the_light_qss(self) -> None:
        assert MODERN_STYLESHEET
        assert "#F3F3F3" in MODERN_STYLESHEET
        assert "#1E1E1E" not in MODERN_STYLESHEET

    def test_dark_qss_is_distinct_and_dark(self) -> None:
        assert DARK_STYLESHEET
        assert DARK_STYLESHEET != MODERN_STYLESHEET
        assert "#1E1E1E" in DARK_STYLESHEET
        assert "#D4D4D4" in DARK_STYLESHEET

    def test_dark_qss_paints_only_named_containers(self) -> None:
        """No blanket QWidget/QFrame rule may bleed into the preview page."""
        compact = DARK_STYLESHEET.replace(" ", "").replace("\n", "")
        assert "QWidget{" not in compact
        assert "QFrame{" not in compact
        for selector in (
            "QMainWindow",
            "QDialog",
            "QMenu {",
            "QTableWidget",
            "QHeaderView::section",
            "QScrollBar:vertical",
            "QToolTip",
        ):
            assert selector in DARK_STYLESHEET


# ---------------------------------------------------------------------------
# apply_theme
# ---------------------------------------------------------------------------


class TestApplyTheme:
    def test_white_clears_stylesheet_and_restores_standard_palette(
        self, qt_app: QApplication,
    ) -> None:
        apply_theme(qt_app, "dark")  # ensure a non-default starting point
        apply_theme(qt_app, "white")
        assert qt_app.styleSheet() == ""
        standard = qt_app.style().standardPalette()
        assert (
            qt_app.palette().color(QPalette.ColorRole.Window)
            == standard.color(QPalette.ColorRole.Window)
        )
        assert (
            qt_app.palette().color(QPalette.ColorRole.Base)
            == standard.color(QPalette.ColorRole.Base)
        )

    def test_modern_sets_light_qss_and_resets_palette(
        self, qt_app: QApplication,
    ) -> None:
        apply_theme(qt_app, "dark")
        apply_theme(qt_app, "modern")
        assert qt_app.styleSheet() == MODERN_STYLESHEET
        standard = qt_app.style().standardPalette()
        assert (
            qt_app.palette().color(QPalette.ColorRole.Base)
            == standard.color(QPalette.ColorRole.Base)
        )

    def test_dark_sets_palette_then_qss(self, qt_app: QApplication) -> None:
        apply_theme(qt_app, "dark")
        assert qt_app.styleSheet() == DARK_STYLESHEET
        palette = qt_app.palette()
        assert palette.color(QPalette.ColorRole.Window) == QColor("#1E1E1E")
        assert palette.color(QPalette.ColorRole.Base) == QColor("#1E1E1E")
        assert palette.color(QPalette.ColorRole.AlternateBase) == QColor("#1E1E1E")
        assert palette.color(QPalette.ColorRole.Text) == QColor("#D4D4D4")
        assert palette.color(QPalette.ColorRole.WindowText) == QColor("#D4D4D4")
        assert palette.color(QPalette.ColorRole.Button) == QColor("#252526")
        assert palette.color(QPalette.ColorRole.ButtonText) == QColor("#D4D4D4")
        assert palette.color(QPalette.ColorRole.Highlight) == QColor("#094771")
        assert palette.color(QPalette.ColorRole.HighlightedText) == QColor("#FFFFFF")
        assert palette.color(QPalette.ColorRole.ToolTipBase) == QColor("#252526")
        assert palette.color(QPalette.ColorRole.ToolTipText) == QColor("#D4D4D4")

    def test_white_calls_set_style_sheet_with_empty_string(self) -> None:
        app = MagicMock()
        apply_theme(app, "white")
        app.setStyleSheet.assert_called_once_with("")

    def test_modern_calls_set_style_sheet_with_modern_qss(self) -> None:
        app = MagicMock()
        apply_theme(app, "modern")
        app.setStyleSheet.assert_called_once_with(MODERN_STYLESHEET)

    def test_dark_calls_set_style_sheet_with_dark_qss_and_palette_first(
        self,
    ) -> None:
        app = MagicMock()
        apply_theme(app, "dark")
        app.setStyle.assert_called_once_with("Fusion")
        app.setStyleSheet.assert_called_once_with(DARK_STYLESHEET)
        call_names = [name for name, _args, _kwargs in app.mock_calls]
        assert call_names.index("setPalette") < call_names.index("setStyleSheet")

    def test_unknown_theme_falls_back_to_modern(self) -> None:
        app = MagicMock()
        apply_theme(app, "purple")
        app.setStyleSheet.assert_called_once_with(MODERN_STYLESHEET)

    def test_none_app_is_a_noop(self) -> None:
        apply_theme(None, "dark")  # must not raise


# ---------------------------------------------------------------------------
# Dark palette builder and current_theme
# ---------------------------------------------------------------------------


class TestDarkPalette:
    def test_palette_roles(self) -> None:
        palette = dark_palette()
        assert palette.color(QPalette.ColorRole.Base) == QColor("#1E1E1E")
        assert palette.color(QPalette.ColorRole.Window) == QColor("#1E1E1E")
        assert palette.color(QPalette.ColorRole.AlternateBase) == QColor("#1E1E1E")
        assert palette.color(QPalette.ColorRole.Text) == QColor("#D4D4D4")
        assert palette.color(QPalette.ColorRole.Button) == QColor("#252526")


class TestCurrentTheme:
    def test_each_theme_round_trips(self, qt_app: QApplication) -> None:
        for name in THEMES:
            apply_theme(qt_app, name)
            assert current_theme(qt_app) == name

    def test_none_falls_back_to_modern(self) -> None:
        assert current_theme(None) == "modern"


class TestThemeNotification:
    def test_apply_theme_emits_the_applied_name(self, qt_app: QApplication) -> None:
        received: list[str] = []

        def record(name: str) -> None:
            received.append(name)

        theme_notifier.theme_changed.connect(record)
        try:
            apply_theme(qt_app, "dark")
            apply_theme(qt_app, "modern")
        finally:
            theme_notifier.theme_changed.disconnect(record)
        assert received == ["dark", "modern"]


# ---------------------------------------------------------------------------
# Task 4 - widget-level dark verification
# ---------------------------------------------------------------------------


@pytest.fixture
def dark_window(qt_app: QApplication):
    """Real widgets covering every surface the user called out."""
    win = QMainWindow()
    central = QWidget()
    table = QTableWidget(2, 2, central)
    table.setHorizontalHeaderLabels(["A", "B"])
    button = QPushButton("Export", central)
    win.setCentralWidget(central)
    # Keep a Python reference to the QMenu: ``addMenu``'s return value is
    # otherwise dropped, and on macOS the wrapper returned later by
    # ``actions()[0].menu()`` can be gone by the time the palette is
    # queried.
    menu = win.menuBar().addMenu("File")
    win._test_file_menu = menu
    win.show()
    yield win, central, table, table.horizontalHeader(), button
    win.close()
    QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    gc.collect()


class TestWidgetLevelDarkTheme:
    """Palette-painted surfaces must resolve dark colours, not just QSS."""

    def test_dark_theme_reaches_every_surface(
        self, qt_app: QApplication, dark_window,
    ) -> None:
        win, central, table, header, button = dark_window
        apply_theme(qt_app, "dark")

        background = QColor("#1E1E1E")
        panel = QColor("#252526")
        text = QColor("#D4D4D4")

        # Main window and its central area.
        assert win.palette().color(QPalette.ColorRole.Window) == background
        assert central.palette().color(QPalette.ColorRole.Window) == background

        # Table rows and the viewport behind them.
        assert table.palette().color(QPalette.ColorRole.Base) == background
        assert table.palette().color(QPalette.ColorRole.Text) == text
        assert (
            table.viewport().palette().color(QPalette.ColorRole.Base) == background
        )

        # Header sections paint from the Button role.
        assert isinstance(header, QHeaderView)
        assert header.palette().color(QPalette.ColorRole.Button) == panel

        # Buttons (the app's toolbar-style action row uses QPushButton).
        assert button.palette().color(QPalette.ColorRole.Button) == panel
        assert button.palette().color(QPalette.ColorRole.ButtonText) == text

        # Menu bar menus use the dark panel colour (QSS and palette agree
        # after the stylesheet is polished).
        menu = win.menuBar().actions()[0].menu()
        if menu is None:  # only on a native (macOS) menu bar
            menu = win._test_file_menu
        assert isinstance(menu, QMenu)
        assert menu.palette().color(QPalette.ColorRole.Window) == panel
        assert menu.palette().color(QPalette.ColorRole.WindowText) == text

        # The QSS carries the matching rules for those same widgets.
        for selector in (
            "QTableView",
            "QHeaderView::section",
            "QMenu {",
            "QPushButton {",
        ):
            assert selector in DARK_STYLESHEET


# ---------------------------------------------------------------------------
# Font families come from the platform, never from a hard-coded name
# ---------------------------------------------------------------------------


class TestPlatformFont:
    """A hard-coded family that the host lacks triggers a Qt alias.

    Requesting "Segoe UI" on macOS (or "Helvetica Neue" on Linux) makes
    Qt resolve an alias and log the unresolved-family ("Sans Serif")
    warning at startup.  The application font must therefore stay the
    platform default, the global stylesheets must not pin a family, and
    the preview must inherit that family while taking only the size from
    the layout style.
    """

    def test_global_stylesheets_do_not_pin_a_font_family(self) -> None:
        for name, sheet in (
            ("white", WHITE_STYLESHEET),
            ("modern", MODERN_STYLESHEET),
            ("dark", DARK_STYLESHEET),
        ):
            assert "font-family" not in sheet, f"{name} pins a font family"

    def test_application_does_not_hardcode_a_family(self) -> None:
        from pathlib import Path

        from bootleg_catalog.app import application as app_module

        source = Path(app_module.__file__).read_text(encoding="utf-8")
        # Comments may mention the families they explain; code may not.
        code = "\n".join(
            line for line in source.splitlines()
            if not line.lstrip().startswith("#")
        )
        assert "setFamily(" not in code
        for family in ("Segoe UI", "Helvetica Neue", "Noto Sans"):
            assert family not in code, f"{family} is hard-coded"

    def test_preview_font_inherits_app_family_at_configured_size(
        self, qt_app: QApplication,
    ) -> None:
        from bootleg_catalog.models.layout_model import ElementStyle
        from bootleg_catalog.ui.widgets.export_preview_widget import (
            _make_qfont,
        )

        # 100% zoom: the preview renders exactly the configured size.
        font = _make_qfont(ElementStyle(font_size=17), scale=1.0)
        assert font.pointSizeF() == pytest.approx(17.0)
        assert font.family() == qt_app.font().family()

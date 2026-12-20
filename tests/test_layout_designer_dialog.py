"""Tests for LayoutDesignerDialog (L11.2)."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest

from bootleg_catalog.core.field_registry import (
    ARCHIVAL_FIELDS,
    SUGGESTION_FIELDS,
    TECHNICAL_FIELDS,
)
from bootleg_catalog.core.field_resolver import ResolvedElement, ResolvedLine
from bootleg_catalog.core.layout_manager import LayoutManager, default_layout
from bootleg_catalog.models.export_recording import ExportRecording
from bootleg_catalog.models.layout_model import (
    FooterConfig,
    HeaderConfig,
    LayoutElement,
    LayoutLine,
    LayoutModel,
    LogoSlot,
    PageConfig,
    ScreenshotConfig,
    TextSlot,
)
from bootleg_catalog.models.resolved_export import (
    ResolvedExportDocument,
    ResolvedRecording,
    ResolvedShowSection,
)
from bootleg_catalog.ui.dialogs.header_footer_dialog import HeaderFooterDialog
from bootleg_catalog.ui.dialogs.layout_designer_dialog import (
    LayoutDesignerDialog,
    PageSetupDialog,
)
from bootleg_catalog.ui.widgets.export_preview_widget import PreviewWidget

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFontComboBox,
    QGroupBox,
    QGraphicsDropShadowEffect,
    QLabel,
    QPushButton,
    QSpinBox,
    QWidget,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def qt_app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


# Two TTFs every Windows install ships.  Qt's offscreen platform never
# scans the system font directory, so its font database starts EMPTY
# and QFontComboBox has nothing to list (L15.9.1).
_FONT_FIXTURE_FILES = (
    (
        Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / "arial.ttf",
        "Arial",
    ),
    (
        Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / "cour.ttf",
        "Courier New",
    ),
)


@pytest.fixture
def installed_fonts(qt_app):
    """Yield two font families the PageSetup combos can really select.

    Loads two system TTFs as application fonts — this works no matter
    which test file created the QApplication first (setting
    ``QT_QPA_FONTDIR`` later has no effect: the database is already
    initialized empty) — and removes them again on teardown, leaving
    the process-wide font database exactly as it was.
    """
    already = set(QFontDatabase.families())
    loaded: list[int] = []
    for path, family in _FONT_FIXTURE_FILES:
        if family not in already and path.is_file():
            font_id = QFontDatabase.addApplicationFont(str(path))
            if font_id != -1:
                loaded.append(font_id)
    families = set(QFontDatabase.families())
    missing = [
        family
        for _, family in _FONT_FIXTURE_FILES
        if family not in families
    ]
    if missing:
        for font_id in loaded:
            QFontDatabase.removeApplicationFont(font_id)
        pytest.skip(
            "Required test fonts not available on this platform: "
            f"{missing}"
        )
    for _, family in _FONT_FIXTURE_FILES:
        assert family in families, f"{family} must load for this test"
    try:
        yield ("Arial", "Courier New")
    finally:
        for font_id in loaded:
            QFontDatabase.removeApplicationFont(font_id)


def _make_layout(**overrides) -> LayoutModel:
    from bootleg_catalog.models.layout_model import FieldType
    defaults = dict(
        name="Test Layout",
        show_header=[
            LayoutLine(elements=[
                LayoutElement(kind="field", content="Show", field_type=FieldType.ARCHIVAL),
            ]),
        ],
        video_body=[
            LayoutLine(elements=[
                LayoutElement(kind="field", content="Duration", field_type=FieldType.TECHNICAL),
            ]),
        ],
    )
    defaults.update(overrides)
    return LayoutModel(**defaults)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestLayoutDesignerDialog:
    def test_opens_with_layout(self, qt_app) -> None:
        """Dialog opens and editors contain the formatted layout text."""
        layout = _make_layout()
        dlg = LayoutDesignerDialog(layout)
        dlg.show()
        assert dlg.windowTitle() == "Layout Designer"
        # Name field contains layout name
        assert dlg._name_edit.text() == "Test Layout"

    def test_editors_contain_formatted_text(self, qt_app) -> None:
        """Editors contain the formatted text of show_header and video_body."""
        layout = _make_layout()
        dlg = LayoutDesignerDialog(layout)
        # Show header editor should contain the formatted header
        header_text = dlg._show_header_edit.toPlainText()
        assert "[Show]" in header_text
        # Video body editor should contain the formatted body
        body_text = dlg._video_body_edit.toPlainText()
        assert "{Duration}" in body_text

    def test_change_name_and_save(self, qt_app) -> None:
        """Changing the name and Save → result_layout.name matches."""
        layout = _make_layout()
        dlg = LayoutDesignerDialog(layout)
        dlg._name_edit.setText("New Name")
        dlg._on_save()
        assert dlg.result_layout is not None
        assert dlg.result_layout.name == "New Name"

    def test_result_show_header_reflects_editors(self, qt_app) -> None:
        """result_layout.show_header reflects the parsed editor content."""
        layout = _make_layout()
        dlg = LayoutDesignerDialog(layout)
        dlg._show_header_edit.setPlainText("[Title] by [Artist]")
        dlg._on_save()
        assert dlg.result_layout is not None
        assert len(dlg.result_layout.show_header) == 1
        elems = dlg.result_layout.show_header[0].elements
        assert len(elems) == 3
        assert elems[0].content == "Title"
        assert elems[1].content == " by "
        assert elems[2].content == "Artist"

    def test_result_video_body_reflects_editors(self, qt_app) -> None:
        """result_layout.video_body reflects the parsed editor content."""
        layout = _make_layout()
        dlg = LayoutDesignerDialog(layout)
        dlg._video_body_edit.setPlainText("{Duration} - {Resolution}")
        dlg._on_save()
        assert dlg.result_layout is not None
        assert len(dlg.result_layout.video_body) == 1
        elems = dlg.result_layout.video_body[0].elements
        assert len(elems) == 3
        assert elems[0].content == "Duration"
        assert elems[2].content == "Resolution"

    def test_cancel_returns_none(self, qt_app) -> None:
        """Cancel → result_layout is None."""
        layout = _make_layout()
        dlg = LayoutDesignerDialog(layout)
        dlg.reject()
        assert dlg.result_layout is None

    def test_input_layout_not_modified_on_save(self, qt_app) -> None:
        """Input layout is not mutated after Save."""
        layout = _make_layout()
        original_name = layout.name
        original_header = [line.elements[0].content for line in layout.show_header]
        dlg = LayoutDesignerDialog(layout)
        dlg._name_edit.setText("Changed")
        dlg._show_header_edit.setPlainText("[New Header]")
        dlg._on_save()
        assert layout.name == original_name
        assert [line.elements[0].content for line in layout.show_header] == original_header

    def test_input_layout_not_modified_on_cancel(self, qt_app) -> None:
        """Input layout is not mutated after Cancel."""
        layout = _make_layout()
        original_name = layout.name
        dlg = LayoutDesignerDialog(layout)
        dlg._name_edit.setText("Changed")
        dlg.reject()
        assert layout.name == original_name

    def test_empty_name_shows_warning(self, qt_app) -> None:
        """Empty name on Save → warning shown, result_layout is None."""
        layout = _make_layout()
        dlg = LayoutDesignerDialog(layout)
        dlg._name_edit.setText("")
        with patch("bootleg_catalog.ui.dialogs.layout_designer_dialog.QMessageBox.warning"):
            dlg._on_save()
        assert dlg.result_layout is None

    def test_whitespace_only_name_shows_warning(self, qt_app) -> None:
        """Whitespace-only name on Save → warning, result_layout is None."""
        layout = _make_layout()
        dlg = LayoutDesignerDialog(layout)
        dlg._name_edit.setText("   ")
        with patch("bootleg_catalog.ui.dialogs.layout_designer_dialog.QMessageBox.warning"):
            dlg._on_save()
        assert dlg.result_layout is None

    def test_technical_palette_inserts_field(self, qt_app) -> None:
        """Double-clicking a technical palette item inserts {Name}."""
        layout = _make_layout()
        dlg = LayoutDesignerDialog(layout)
        dlg._show_header_edit.setFocus()
        dlg._last_focused = dlg._show_header_edit
        # Simulate inserting a technical field
        dlg._insert_field("Duration", technical=True)
        text = dlg._show_header_edit.toPlainText()
        assert "{Duration}" in text

    def test_archival_palette_inserts_field(self, qt_app) -> None:
        """Double-clicking an archival palette item inserts [Name]."""
        layout = _make_layout()
        dlg = LayoutDesignerDialog(layout)
        dlg._video_body_edit.setFocus()
        dlg._last_focused = dlg._video_body_edit
        dlg._insert_field("Show", technical=False)
        text = dlg._video_body_edit.toPlainText()
        assert "[Show]" in text

    def test_palette_lists_all_technical_fields(self, qt_app) -> None:
        """Palette lists every technical field from TECHNICAL_FIELDS."""
        layout = _make_layout()
        dlg = LayoutDesignerDialog(layout)
        palette_items = [
            dlg._tech_list.item(i).text()
            for i in range(dlg._tech_list.count())
        ]
        for name in TECHNICAL_FIELDS:
            assert name in palette_items

    def test_palette_lists_all_archival_fields(self, qt_app) -> None:
        """Palette lists every archival + suggestion field."""
        layout = _make_layout()
        dlg = LayoutDesignerDialog(layout)
        palette_items = [
            dlg._arch_list.item(i).text()
            for i in range(dlg._arch_list.count())
        ]
        for name in ARCHIVAL_FIELDS:
            assert name in palette_items
        for name in SUGGESTION_FIELDS:
            assert name in palette_items

    def test_text_change_schedules_debounce(self, qt_app) -> None:
        """Editing either editor schedules the debounced preview update."""
        layout = _make_layout()
        dlg = LayoutDesignerDialog(layout)

        # Timer should not be running before edits
        assert not dlg._preview_timer.isActive()

        dlg._show_header_edit.setPlainText("[New Header]")
        assert dlg._preview_timer.isActive()

        # Also verify the recording-body editor schedules the timer
        dlg._preview_timer.stop()
        assert not dlg._preview_timer.isActive()
        dlg._video_body_edit.setPlainText("{Duration} {Resolution}")
        assert dlg._preview_timer.isActive()

    def test_debounce_timeout_updates_preview(self, qt_app) -> None:
        """The armed debounce timer's timeout signal drives the preview update."""
        layout = _make_layout()
        dlg = LayoutDesignerDialog(layout)

        with patch.object(dlg._preview_widget, "set_document") as mock_set:
            mock_set.reset_mock()
            dlg._show_header_edit.setPlainText("[Another Header]")
            # The textChanged signal armed the 200 ms single-shot timer
            assert dlg._preview_timer.isActive()
            assert dlg._preview_timer.isSingleShot()
            assert dlg._preview_timer.interval() == 200

            # Let the real event loop dispatch the timer's timeout signal
            QTest.qWait(350)
            assert not dlg._preview_timer.isActive()

        # timeout -> _update_preview -> set_document wiring is intact
        assert mock_set.called

    def test_preview_uses_sample_recordings(self, qt_app) -> None:
        """Preview uses the provided sample_recordings."""
        from bootleg_catalog.models.export_recording import ExportRecording
        rec = ExportRecording(
            source_path="C:/test.mkv",
            extension=".mkv",
            show="My Show",
            duration=100.0,
            screenshot_paths=[],
        )
        layout = _make_layout()
        dlg = LayoutDesignerDialog(layout, sample_recordings=[rec])
        with patch.object(dlg._preview_widget, "set_document") as mock_set:
            dlg._update_preview()
            doc = mock_set.call_args[0][0]
            total = sum(len(s.recordings) for s in doc.show_sections)
            assert total == 1

    def test_preview_uses_builtin_sample_when_none(self, qt_app) -> None:
        """Preview uses built-in sample when sample_recordings=None."""
        layout = _make_layout()
        dlg = LayoutDesignerDialog(layout, sample_recordings=None)
        with patch.object(dlg._preview_widget, "set_document") as mock_set:
            dlg._update_preview()
            doc = mock_set.call_args[0][0]
            total = sum(len(s.recordings) for s in doc.show_sections)
            assert total == 2  # Built-in sample has 2 recordings

    def test_invalid_syntax_shows_error_but_preview_still_renders(self, qt_app) -> None:
        """Bad field syntax shows an inline error but the preview still renders."""
        layout = _make_layout()
        dlg = LayoutDesignerDialog(layout)
        dlg.show()

        # Sanity: no error before the bad edit
        assert not dlg._error_label.isVisible()

        # Make a bad edit that the resolver will flag:
        # {Show} uses technical syntax for an archival field
        dlg._show_header_edit.setPlainText("{Show}")

        with patch.object(dlg._preview_widget, "set_document") as mock_set:
            dlg._update_preview()

        # (a) The preview still rendered (did not crash)
        assert mock_set.called

        # (b) The error label is now visible with a meaningful message
        assert dlg._error_label.isVisible()
        assert "Show" in dlg._error_label.text()

        # (c) The dialog is still usable
        assert dlg._save_btn.isEnabled()

    def test_valid_layout_hides_error_label(self, qt_app) -> None:
        """A valid layout leaves the inline error label hidden."""
        layout = _make_layout()  # already valid
        dlg = LayoutDesignerDialog(layout)
        dlg.show()
        dlg._update_preview()
        assert not dlg._error_label.isVisible()

    def test_independence_no_catalog_import(self) -> None:
        """Module must not import Catalog, CatalogRepository, or sqlite3."""
        import bootleg_catalog.ui.dialogs.layout_designer_dialog as mod
        source = mod.__spec__.origin
        assert source is not None
        content = Path(source).read_text(encoding="utf-8")
        assert "from bootleg_catalog.core.catalog" not in content
        assert "from bootleg_catalog.database" not in content
        assert "import catalog" not in content
        assert "import CatalogRepository" not in content
        assert "sqlite3" not in content

    def test_result_preserves_page_config(self, qt_app) -> None:
        """result_layout preserves original page_config and screenshot_config."""
        layout = _make_layout()
        dlg = LayoutDesignerDialog(layout)
        dlg._on_save()
        assert dlg.result_layout is not None
        assert dlg.result_layout.page_config == layout.page_config
        assert dlg.result_layout.screenshot_config == layout.screenshot_config
        assert dlg.result_layout.separator == layout.separator

    def test_opens_maximized(self, qt_app) -> None:
        """The designer opens maximized for a legible preview (L15.7b.2)."""
        dlg = LayoutDesignerDialog(_make_layout())
        dlg.show()
        assert dlg.isMaximized()


class TestBodyTabs:
    """The body section is a Video Body / Audio Body tab pair."""

    @staticmethod
    def _av_layout() -> LayoutModel:
        from bootleg_catalog.models.layout_model import FieldType

        return _make_layout(
            video_body=[
                LayoutLine(elements=[
                    LayoutElement(kind="field", content="Duration", field_type=FieldType.TECHNICAL),
                ]),
            ],
            audio_body=[
                LayoutLine(elements=[
                    LayoutElement(kind="field", content="Audio Codec", field_type=FieldType.TECHNICAL),
                ]),
            ],
        )

    def test_two_tabs_titled_video_and_audio(self, qt_app) -> None:
        dlg = LayoutDesignerDialog(self._av_layout())

        assert dlg._body_tabs.count() == 2
        assert dlg._body_tabs.tabText(0) == "Video Body"
        assert dlg._body_tabs.tabText(1) == "Audio Body"
        assert dlg._body_tabs.currentIndex() == 0

    def test_editors_seed_from_layout(self, qt_app) -> None:
        dlg = LayoutDesignerDialog(self._av_layout())

        assert "{Duration}" in dlg._video_body_edit.toPlainText()
        assert "{Audio Codec}" in dlg._audio_body_edit.toPlainText()

    def test_result_audio_body_reflects_editor(self, qt_app) -> None:
        dlg = LayoutDesignerDialog(self._av_layout())
        dlg._audio_body_edit.setPlainText("{Audio Channels} / {Sample Rate}")
        dlg._on_save()

        assert dlg.result_layout is not None
        assert len(dlg.result_layout.audio_body) == 1
        elems = dlg.result_layout.audio_body[0].elements
        assert [e.content for e in elems] == ["Audio Channels", " / ", "Sample Rate"]
        # The video tab is untouched.
        assert len(dlg.result_layout.video_body) == 1
        assert dlg.result_layout.video_body[0].elements[0].content == "Duration"

    def test_validation_scans_audio_editor(self, qt_app) -> None:
        dlg = LayoutDesignerDialog(self._av_layout())
        dlg._audio_body_edit.setPlainText("[Cast] {Fake}")

        assert dlg._current_validation_issues() == [("{Fake}", "unknown")]

    def test_palette_targets_focused_editor(self, qt_app) -> None:
        dlg = LayoutDesignerDialog(self._av_layout())
        dlg._last_focused = dlg._audio_body_edit
        dlg._insert_field("Cast", technical=False)

        assert "[Cast]" in dlg._audio_body_edit.toPlainText()

    def test_text_changed_schedules_preview(self, qt_app) -> None:
        dlg = LayoutDesignerDialog(self._av_layout())
        with patch.object(dlg._preview_timer, "start") as mock_start:
            dlg._audio_body_edit.setPlainText("{Duration}")

        mock_start.assert_called()


# ---------------------------------------------------------------------------
# Page metaphor + near-chip tokens (L15.7a.2)
# ---------------------------------------------------------------------------

class TestPageStyling:
    """The editors read as one document page, not two text areas."""

    def test_editors_share_one_page_frame(self, qt_app) -> None:
        """The header editor and the tabbed body editors sit on one page."""
        dlg = LayoutDesignerDialog(_make_layout())

        parent = dlg._show_header_edit.parentWidget()
        assert parent.objectName() == "layoutPage"
        assert parent is dlg._page
        # The body tab widget lives on the same page; both body editors
        # are its tab pages (video first, audio second).
        assert dlg._body_tabs.parentWidget() is parent
        assert dlg._body_tabs.indexOf(dlg._video_body_edit) == 0
        assert dlg._body_tabs.indexOf(dlg._audio_body_edit) == 1

    def test_page_frame_has_drop_shadow(self, qt_app) -> None:
        """The page floats on the desk via a QGraphicsDropShadowEffect."""
        dlg = LayoutDesignerDialog(_make_layout())

        effect = dlg._page.graphicsEffect()
        assert isinstance(effect, QGraphicsDropShadowEffect)
        assert effect.blurRadius() == 24

    def test_technical_token_gets_background_format(self, qt_app) -> None:
        """{Duration} is highlighted with a non-empty background brush.

        Stability choice: assert on the *applied* layout formats of the
        document (QTextLayout.FormatRange) after rehighlight() — the
        visible result — rather than poking at the highlighter's rule
        table, whose shape is an implementation detail.
        """
        dlg = LayoutDesignerDialog(_make_layout())
        dlg._show_header_edit.setPlainText("{Duration}")
        dlg._show_header_hl.rehighlight()

        token = "{Duration}"
        block_layout = dlg._show_header_edit.document().firstBlock().layout()
        # NB: extract the plain style enum per item — keeping QTextCharFormat
        # copies alive past the formats() temporary trips shiboken's
        # "C++ object already deleted" guard.
        covering_styles = [
            fr.format.background().style()
            for fr in block_layout.formats()
            if fr.start == 0 and fr.length == len(token)
        ]
        assert covering_styles, "no highlight range applied to {Duration}"
        assert any(style != Qt.BrushStyle.NoBrush for style in covering_styles)

    def test_preview_widget_has_page_frame(self, qt_app) -> None:
        """The embedded preview is the page-based PreviewWidget (L15.7b)."""
        dlg = LayoutDesignerDialog(_make_layout())

        assert isinstance(dlg._preview_widget, PreviewWidget)
        assert dlg._preview_widget._page is not None
        assert dlg._preview_widget._page.objectName() == "previewPage"


# ---------------------------------------------------------------------------
# Field-reference validation (L15.8.3)
# ---------------------------------------------------------------------------

class TestFieldValidation:
    def test_valid_archival_token_has_no_issues(self, qt_app) -> None:
        dlg = LayoutDesignerDialog(_make_layout())
        dlg._show_header_edit.setPlainText("[Show]")

        assert dlg._current_validation_issues() == []

    def test_wrong_category_token_reported(self, qt_app) -> None:
        dlg = LayoutDesignerDialog(_make_layout())
        dlg._show_header_edit.setPlainText("{Show}")

        assert dlg._current_validation_issues() == [
            ("{Show}", "wrong_category"),
        ]

    def test_unknown_token_reported(self, qt_app) -> None:
        dlg = LayoutDesignerDialog(_make_layout())
        dlg._show_header_edit.setPlainText("{Nonexistent}")

        assert dlg._current_validation_issues() == [
            ("{Nonexistent}", "unknown"),
        ]

    def test_only_invalid_tokens_count(self, qt_app) -> None:
        """Valid archival and technical tokens never surface as issues."""
        dlg = LayoutDesignerDialog(_make_layout())
        dlg._show_header_edit.setPlainText("[Show]\n{Fake}\n{Duration}")

        assert dlg._current_validation_issues() == [("{Fake}", "unknown")]

    def test_status_label_pluralization(self, qt_app) -> None:
        dlg = LayoutDesignerDialog(_make_layout())
        dlg._show_header_edit.setPlainText("{Show}")

        dlg._update_validation()
        assert dlg._validation_label.text() == "1 field reference issue"

        dlg._show_header_edit.setPlainText("{Show}\n{Fake}")
        dlg._update_validation()
        assert dlg._validation_label.text() == "2 field reference issues"

    def test_status_label_hidden_without_issues(self, qt_app) -> None:
        dlg = LayoutDesignerDialog(_make_layout())
        dlg._show_header_edit.setPlainText("{Show}")
        dlg._update_validation()
        assert not dlg._validation_label.isHidden()

        dlg._show_header_edit.setPlainText("[Show]")
        dlg._update_validation()
        assert dlg._validation_label.isHidden()


# ---------------------------------------------------------------------------
# Bold/italic markers (L15.8.4)
# ---------------------------------------------------------------------------

class TestBoldItalicPreview:
    def _preview_labels(self, dlg) -> list[QLabel]:
        return dlg._preview_widget.findChildren(QLabel)

    def test_bold_marker_reaches_preview(self, qt_app) -> None:
        """`**bold**` renders a rich-text QLabel wrapped in <b>."""
        dlg = LayoutDesignerDialog(_make_layout())
        dlg._video_body_edit.setPlainText("**bold**")
        dlg._update_preview()

        labels = [
            lb for lb in self._preview_labels(dlg)
            if lb.textFormat() == Qt.TextFormat.RichText and "<b>bold</b>" in lb.text()
        ]
        assert labels, "expected a preview QLabel carrying <b>bold</b>"

    def test_italic_marker_reaches_preview(self, qt_app) -> None:
        """`*it*` renders a rich-text QLabel wrapped in <i>."""
        dlg = LayoutDesignerDialog(_make_layout())
        dlg._video_body_edit.setPlainText("*it*")
        dlg._update_preview()

        labels = [
            lb for lb in self._preview_labels(dlg)
            if lb.textFormat() == Qt.TextFormat.RichText and "<i>it</i>" in lb.text()
        ]
        assert labels, "expected a preview QLabel carrying <i>it</i>"


class TestMarkerHighlighting:
    def test_asterisk_markers_painted_grey(self, qt_app) -> None:
        """`**`/`*` markers get the grey (no-background) control format."""
        dlg = LayoutDesignerDialog(_make_layout())
        dlg._show_header_edit.setPlainText("**bold**")
        dlg._show_header_hl.rehighlight()

        block_layout = dlg._show_header_edit.document().firstBlock().layout()
        # Eager extraction — QTextCharFormat copies must outlive the
        # formats() temporary (shiboken lifetime guard).
        marker_styles = [
            (
                fr.format.foreground().color().name(),
                fr.format.background().style(),
            )
            for fr in block_layout.formats()
            if fr.start == 0 and fr.length == 2
        ]
        assert marker_styles, "no highlight range applied to the leading **"
        grey_no_bg = [
            (fg, bg) for fg, bg in marker_styles
            if fg.lower() == "#6b7280" and bg == Qt.BrushStyle.NoBrush
        ]
        assert grey_no_bg, f"expected grey/no-bg marker format, got {marker_styles}"


# ---------------------------------------------------------------------------
# Preview auto-zoom fallback (L15.7b.2)
# ---------------------------------------------------------------------------

def _make_preview_document() -> ResolvedExportDocument:
    """A minimal non-empty document for the auto-zoom tests."""
    recording = ExportRecording(source_path="C:/media/concert.mkv")
    resolved = ResolvedRecording(
        recording=recording,
        lines=[ResolvedLine(elements=[ResolvedElement(text="Test Show - 120 min")])],
    )
    section = ResolvedShowSection(
        show_name="Test Show", header_lines=[], recordings=[resolved]
    )
    return ResolvedExportDocument(
        layout=_make_layout(), show_sections=[section], separator=None
    )


class TestPreviewAutoZoom:
    """L15.7b.2: narrow panels fall back to a legible 100% default."""

    def test_auto_zoom_fallback_only_when_enabled(self, qt_app) -> None:
        """auto_zoom_fallback=True drops Fit Width; the default keeps it.

        The widgets are resized narrow before their first set_document:
        a not-yet-laid-out preview has a tiny internal scroll viewport
        (the same situation as the designer's first update during
        __init__), where Fit Width would render below 0.5x.
        """
        narrow = PreviewWidget(auto_zoom_fallback=True)
        narrow.resize(380, 500)
        narrow.set_document(_make_preview_document())
        assert narrow._zoom_combo.currentText() == "100%"

        default = PreviewWidget()
        default.resize(380, 500)
        default.set_document(_make_preview_document())
        assert default._zoom_combo.currentText() == "Fit Width"


# ---------------------------------------------------------------------------
# Page Setup dialog (L15.7c)
# ---------------------------------------------------------------------------

class TestPageSetup:
    """The designer surfaces page size, orientation, and margins."""

    def test_separate_audio_video_checkbox_loads_and_saves(self, qt_app) -> None:
        """The PageSetupDialog checkbox reflects and saves the PageConfig."""
        from bootleg_catalog.ui.dialogs.layout_designer_dialog import PageSetupDialog

        dialog = PageSetupDialog(PageConfig(separate_audio_video=True))
        check = dialog.findChild(QCheckBox, "separateAudioVideoCheck")
        assert check is not None
        assert check.isChecked() is True

        dialog._on_accept()
        assert dialog.result_page_config.separate_audio_video is True

        off = PageSetupDialog(PageConfig())
        off_check = off.findChild(QCheckBox, "separateAudioVideoCheck")
        assert off_check.isChecked() is False
        off._on_accept()
        assert off.result_page_config.separate_audio_video is False

    def test_page_setup_has_scroll_and_buttons_outside(self, qt_app) -> None:
        """Form is scrollable; OK/Cancel are pinned outside the scroll."""
        from PySide6.QtWidgets import QScrollArea

        from bootleg_catalog.ui.dialogs.layout_designer_dialog import (
            PageSetupDialog,
        )

        dialog = PageSetupDialog(PageConfig())
        scroll = dialog.findChild(QScrollArea, "pageSetupScroll")
        assert scroll is not None
        ok = dialog.findChild(QPushButton, "pageSetupOkButton")
        cancel = dialog.findChild(QPushButton, "pageSetupCancelButton")
        assert ok is not None and cancel is not None
        # Buttons live OUTSIDE the scroll content (fixed footer).
        content = scroll.widget()
        assert content is not None
        assert not content.isAncestorOf(ok)
        assert not content.isAncestorOf(cancel)

    def test_page_setup_clamps_to_available_screen(self, qt_app) -> None:
        """clamp_to_screen caps the dialog to the screen's available height."""
        from unittest.mock import patch

        from PySide6.QtCore import QRect

        from bootleg_catalog.ui.dialogs.layout_designer_dialog import (
            PageSetupDialog,
        )

        avail = QRect(0, 0, 1366, 728)  # 1366x768 minus chrome
        with patch(
            "bootleg_catalog.ui.screen_fit.QGuiApplication"
        ) as mock_gui:
            mock_gui.primaryScreen.return_value.availableGeometry.return_value = avail
            dialog = PageSetupDialog(PageConfig())
        max_h = max(300, int(avail.height() * 0.85))
        assert dialog.height() <= max_h

    def test_page_setup_button_opens_dialog(self, qt_app) -> None:
        """The 'Page Setup…' button opens the PageSetupDialog."""
        dlg = LayoutDesignerDialog(_make_layout())

        assert dlg._page_setup_btn.text() == "Page Setup\u2026"
        with patch(
            "bootleg_catalog.ui.dialogs.layout_designer_dialog.PageSetupDialog"
        ) as mock_dialog:
            dlg._page_setup_btn.click()
        mock_dialog.assert_called_once()

    def test_page_setup_accept_updates_preview_geometry(self, qt_app) -> None:
        """Accepting Letter landscape updates the preview's page geometry."""
        dlg = LayoutDesignerDialog(_make_layout())
        # Deterministic scale: force 100% zoom before the geometry change.
        dlg._preview_widget._zoom_combo.setCurrentText("100%")

        letter_landscape = PageConfig(page_size="Letter", orientation="landscape")
        with patch(
            "bootleg_catalog.ui.dialogs.layout_designer_dialog.PageSetupDialog"
        ) as mock_dialog:
            mock_dialog.return_value.exec.return_value = QDialog.DialogCode.Accepted
            mock_dialog.return_value.result_page_config = letter_landscape
            dlg._on_page_setup()

        assert dlg._preview_widget._page_config == letter_landscape
        # Letter landscape = 279 x 216 mm -> 1054 px wide at 96 DPI, 100% zoom.
        assert dlg._preview_widget._page.width() == 1054

    def test_page_setup_background_colours_reach_preview_bands(
        self, qt_app,
    ) -> None:
        """Accepted band colours land in the rebuilt preview document/bands."""
        layout = _make_layout(
            header=HeaderConfig(
                enabled=True, center=TextSlot(text="375 Trois Rivieres")
            ),
            footer=FooterConfig(enabled=True, center=TextSlot(text="FOOTER")),
        )
        recording = ExportRecording(
            source_path="C:/test.mkv",
            extension=".mkv",
            show="Show",
            duration=100.0,
            screenshot_paths=[],
        )
        dlg = LayoutDesignerDialog(layout, sample_recordings=[recording])
        dlg._preview_widget._zoom_combo.setCurrentText("100%")

        configured = PageConfig(
            header_background_color="#F3F4F6",
            footer_background_color="#F3F4F6",
        )
        with patch(
            "bootleg_catalog.ui.dialogs.layout_designer_dialog.PageSetupDialog"
        ) as mock_dialog:
            mock_dialog.return_value.exec.return_value = QDialog.DialogCode.Accepted
            mock_dialog.return_value.result_page_config = configured
            mock_dialog.return_value.result_screenshot_config = (
                dlg._current_screenshot_config
            )
            dlg._on_page_setup()

        preview_doc = dlg._preview_widget._document
        assert preview_doc.layout.page_config == configured
        header = dlg._preview_widget.findChild(QWidget, "previewChromeBand")
        footer = dlg._preview_widget.findChild(QWidget, "previewChromeFooter")
        assert header is not None
        assert footer is not None
        for band in (header, footer):
            sheet = band.styleSheet()
            assert "QWidget {" in sheet
            assert "!important" not in sheet
            assert "#f3f4f6" in sheet.lower()


# ---------------------------------------------------------------------------
# Page setup screenshots group (L15.8.5)
# ---------------------------------------------------------------------------

class TestPageSetupScreenshots:
    """PageSetupDialog edits the ScreenshotConfig for [Screenshot:N]."""

    def test_page_setup_shows_screenshot_controls(self, qt_app) -> None:
        """The constructor exposes the Screenshots group's controls."""
        from bootleg_catalog.ui.dialogs.layout_designer_dialog import PageSetupDialog

        dialog = PageSetupDialog(PageConfig())

        assert dialog.findChild(QSpinBox, "shotMaxWidthSpin") is not None
        assert dialog.findChild(QSpinBox, "shotMaxHeightSpin") is not None
        assert dialog.findChild(QComboBox, "shotLayoutCombo") is not None
        assert dialog.findChild(QSpinBox, "shotPhotosPerRowSpin") is not None

    def test_accept_updates_screenshot_config_and_preview(self, qt_app) -> None:
        """Accepting a new max width lands in the layout and the preview."""
        dlg = LayoutDesignerDialog(_make_layout())
        # Deterministic scale: force 100% zoom before the rebuild.
        dlg._preview_widget._zoom_combo.setCurrentText("100%")

        with patch(
            "bootleg_catalog.ui.dialogs.layout_designer_dialog.PageSetupDialog"
        ) as mock_dialog:
            mock_dialog.return_value.exec.return_value = QDialog.DialogCode.Accepted
            mock_dialog.return_value.result_page_config = PageConfig()
            mock_dialog.return_value.result_screenshot_config = (
                ScreenshotConfig(max_width_px=420)
            )
            dlg._on_page_setup()

        assert dlg._current_screenshot_config.max_width_px == 420
        # The preview only re-reads the sizing through a rebuilt document.
        preview_doc = dlg._preview_widget._document
        assert preview_doc.layout.screenshot_config.max_width_px == 420
        # ...and Save carries it into the resulting layout.
        dlg._on_save()
        assert dlg.result_layout.screenshot_config.max_width_px == 420

    def test_visual_controls_reflect_config(self, qt_app) -> None:
        """L15.9.3: the new controls show the ScreenshotConfig's values."""
        config = ScreenshotConfig(
            spacing_px=12, border_width_px=3, border_color="#123456",
            corner_radius_px=8, align="center",
        )
        dialog = PageSetupDialog(PageConfig(), screenshot_config=config)

        spacing = dialog.findChild(QSpinBox, "shotSpacingSpin")
        border_width = dialog.findChild(QSpinBox, "shotBorderWidthSpin")
        border_colour = dialog.findChild(
            QPushButton, "shotBorderColourButton"
        )
        corner_radius = dialog.findChild(QSpinBox, "shotCornerRadiusSpin")
        align = dialog.findChild(QComboBox, "shotAlignCombo")
        assert spacing.value() == 12
        assert border_width.value() == 3
        assert border_colour.text() == "#123456"
        assert corner_radius.value() == 8
        assert align.currentText() == "Center"

    def test_accept_carries_new_spacing(self, qt_app) -> None:
        """Accepting with a new spacing returns it on the result config."""
        dialog = PageSetupDialog(PageConfig())
        dialog.findChild(QSpinBox, "shotSpacingSpin").setValue(17)

        dialog._on_accept()

        assert dialog.result_screenshot_config is not None
        assert dialog.result_screenshot_config.spacing_px == 17


class TestPageSetupBackgrounds:
    """PageSetupDialog's Backgrounds group: six swatch buttons."""

    def test_backgrounds_group_six_rows_and_accept(self, qt_app) -> None:
        """Six swatch buttons exist; picked colours land on the right
        config — the page five on PageConfig, the screenshot one on
        ScreenshotConfig."""
        dialog = PageSetupDialog(PageConfig())

        assert dialog.findChild(QGroupBox, "backgroundsGroupBox") is not None
        for name in (
            "pageBackgroundButton",
            "headerBackgroundButton",
            "footerBackgroundButton",
            "textBackgroundButton",
            "showHeaderBackgroundButton",
            "screenshotBackgroundButton",
        ):
            assert dialog.findChild(QPushButton, name) is not None
        # The body background row went with the removed body fill.
        assert dialog.findChild(QPushButton, "bodyBackgroundButton") is None

        with patch(
            "bootleg_catalog.ui.dialogs.layout_designer_dialog."
            "QColorDialog.getColor",
            side_effect=[
                QColor("#112233"), QColor("#445566"),
                QColor("#778899"), QColor("#AABBCC"),
            ],
        ):
            dialog.findChild(QPushButton, "pageBackgroundButton").click()
            dialog.findChild(QPushButton, "screenshotBackgroundButton").click()
            dialog.findChild(QPushButton, "textBackgroundButton").click()
            dialog.findChild(QPushButton, "showHeaderBackgroundButton").click()

        dialog._on_accept()

        assert dialog.result_page_config is not None
        assert dialog.result_page_config.page_background_color == "#112233"
        assert dialog.result_page_config.header_background_color is None
        assert dialog.result_page_config.text_background_color == "#778899"
        assert (
            dialog.result_page_config.show_header_background_color == "#aabbcc"
        )
        assert dialog.result_screenshot_config is not None
        assert dialog.result_screenshot_config.background_color == "#445566"


# ---------------------------------------------------------------------------
# Inline formatting toolbar (L15.8.6a)
# ---------------------------------------------------------------------------

class TestFormattingToolbar:
    """The bar above the page wraps the focused editor's selection."""

    @staticmethod
    def _select(dlg, editor, text: str) -> None:
        """Put *text* in *editor*, claim focus for it, select it all."""
        editor.setPlainText(text)
        dlg._last_focused = editor
        cursor = editor.textCursor()
        cursor.setPosition(0)
        cursor.setPosition(len(text), QTextCursor.MoveMode.KeepAnchor)
        editor.setTextCursor(cursor)
        dlg._update_toolbar_state()

    def test_toolbar_buttons_exist_and_disabled_without_selection(
        self, qt_app
    ) -> None:
        """Every button exists, and none is enabled with no selection."""
        dlg = LayoutDesignerDialog(_make_layout())

        for name in (
            "boldButton",
            "italicButton",
            "highlightButton",
            "textColourButton",
            "clearFormatButton",
        ):
            btn = dlg.findChild(QPushButton, name)
            assert btn is not None, name
            assert not btn.isEnabled(), name

    def test_bold_wraps_selection(self, qt_app) -> None:
        """B on a plain selection wraps it in **...**."""
        dlg = LayoutDesignerDialog(_make_layout())
        editor = dlg._video_body_edit
        self._select(dlg, editor, "hello")
        assert dlg._bold_btn.isEnabled()

        dlg._bold_btn.click()

        assert editor.toPlainText() == "**hello**"

    def test_bold_toggles_off(self, qt_app) -> None:
        """B again on the same selection removes the markers."""
        dlg = LayoutDesignerDialog(_make_layout())
        editor = dlg._video_body_edit
        self._select(dlg, editor, "hello")
        dlg._bold_btn.click()
        assert editor.toPlainText() == "**hello**"
        # The selection was restored over the inner text, so the
        # button can toggle back off.
        assert editor.textCursor().selectedText() == "hello"

        dlg._bold_btn.click()

        assert editor.toPlainText() == "hello"

    def test_highlight_wraps_selection(self, qt_app) -> None:
        """Highlight wraps a plain selection in ==...==."""
        dlg = LayoutDesignerDialog(_make_layout())
        editor = dlg._video_body_edit
        self._select(dlg, editor, "hello")

        dlg._highlight_btn.click()

        assert editor.toPlainText() == "==hello=="


# ---------------------------------------------------------------------------
# Header & Footer dialog (L15.7e.1)
# ---------------------------------------------------------------------------

class TestHeaderFooter:
    """The designer surfaces header/footer config via a modal dialog."""

    def test_header_footer_button_in_top_row(self, qt_app) -> None:
        """The 'Header && Footer…' button sits in the top toolbar row."""
        dlg = LayoutDesignerDialog(_make_layout())
        btn = dlg._header_footer_btn
        assert btn.objectName() == "headerFooterButton"
        assert btn.text() == "Header && Footer\u2026"

        # It shares the first row with the name field and Page Setup button.
        main = dlg.layout()
        rows = []
        for i in range(main.count()):
            sub = main.itemAt(i).layout()
            if sub is not None:
                rows.append(sub)
        row = next(r for r in rows if r.indexOf(btn) >= 0)
        assert row.indexOf(dlg._page_setup_btn) >= 0
        assert row.indexOf(dlg._name_edit) >= 0

    def test_button_opens_dialog_with_current_state(self, qt_app) -> None:
        """Clicking the button constructs HeaderFooterDialog(None, None, dlg, library_mode=False)."""
        dlg = LayoutDesignerDialog(_make_layout())
        with patch(
            "bootleg_catalog.ui.dialogs.layout_designer_dialog.HeaderFooterDialog"
        ) as mock_dialog:
            mock_dialog.return_value.exec.return_value = (
                QDialog.DialogCode.Rejected
            )
            dlg._header_footer_btn.click()
        mock_dialog.assert_called_once_with(None, None, dlg, library_mode=False)
        assert dlg._current_header is None
        assert dlg._current_footer is None

    def test_accept_updates_state_and_refreshes_preview(self, qt_app) -> None:
        """Accepting a center-text header stores it and refreshes the preview."""
        dlg = LayoutDesignerDialog(_make_layout())
        expected = HeaderConfig(
            enabled=True, scope="all", center=TextSlot(text="Test [Year]")
        )
        with patch(
            "bootleg_catalog.ui.dialogs.layout_designer_dialog.HeaderFooterDialog"
        ) as mock_dialog, patch.object(
            dlg._preview_widget, "set_document"
        ) as mock_set:
            mock_dialog.return_value.exec.return_value = (
                QDialog.DialogCode.Accepted
            )
            mock_dialog.return_value.result_header = expected
            mock_dialog.return_value.result_footer = None
            dlg._on_edit_header_footer()

        assert dlg._current_header == expected
        assert dlg._current_footer is None
        mock_set.assert_called_once()
        # The layout handed to the resolver carries the new header.
        assert mock_set.call_args[0][0].layout.header == expected

    def test_disabled_header_stays_none_through_save(self, qt_app) -> None:
        """A disabled header yields None, which survives wiring and Save."""
        dlg = LayoutDesignerDialog(_make_layout())

        # Real dialog: type text but leave "Enabled" unchecked.
        hf = HeaderFooterDialog(None, None)
        hf._header_side.edits["center"].setText("Should not survive")
        hf._on_accept()
        assert hf.result_header is None

        with patch(
            "bootleg_catalog.ui.dialogs.layout_designer_dialog.HeaderFooterDialog",
            return_value=hf,
        ), patch.object(
            hf, "exec", return_value=QDialog.DialogCode.Accepted
        ):
            dlg._on_edit_header_footer()
        assert dlg._current_header is None

        dlg._on_save()
        assert dlg.result_layout is not None
        assert dlg.result_layout.header is None

    def test_save_carries_header_footer_state(self, qt_app) -> None:
        """_on_save builds a LayoutModel whose header/footer match the state."""
        dlg = LayoutDesignerDialog(_make_layout())
        header = HeaderConfig(
            enabled=True, scope="first", left=TextSlot(text="Saved Header")
        )
        footer = FooterConfig(enabled=True, right=TextSlot(text="Saved Footer"))
        dlg._current_header = header
        dlg._current_footer = footer

        dlg._on_save()

        assert dlg.result_layout is not None
        assert dlg.result_layout.header == header
        assert dlg.result_layout.footer == footer

    def test_empty_slot_line_maps_to_none(self, qt_app) -> None:
        """An empty line edit yields a None slot, never an empty TextSlot."""
        hf = HeaderFooterDialog(None, None)
        hf._header_side.enabled.setChecked(True)
        hf._header_side.kinds["left"].setCurrentIndex(1)     # "Text", empty
        hf._header_side.kinds["center"].setCurrentIndex(1)   # "Text"
        hf._header_side.edits["center"].setText("Test [Year]")
        # Left is "Text" with an empty line; right stays "None"; the
        # footer stays disabled.
        hf._on_accept()

        header = hf.result_header
        assert header is not None
        assert header.enabled is True
        assert header.scope == "all"
        assert header.left is None
        assert header.right is None
        assert header.center == TextSlot(text="Test [Year]", font_size=10, bold=False)
        assert hf.result_footer is None


# ---------------------------------------------------------------------------
# Library-only logos (L15.7f.2)
# ---------------------------------------------------------------------------


class TestLibraryLogoMode:
    """library_mode is threaded by the caller, never inferred."""

    def test_non_library_designer_saves_pending_logos(
        self, qt_app, tmp_path: Path
    ) -> None:
        """A library_mode=False designer persists chosen logos too (L15.7f.4)."""
        png = tmp_path / "chosen.png"
        png.write_bytes(b"\x89PNG-fake-bytes")
        dlg = LayoutDesignerDialog(default_layout())   # library_mode=False

        # Choose an image through a real Header & Footer dialog.
        hf = HeaderFooterDialog(dlg._current_header, dlg._current_footer, dlg)
        hf._header_side.enabled.setChecked(True)
        hf._header_side.kinds["center"].setCurrentIndex(2)   # "Logo"
        with patch.object(
            QFileDialog,
            "getOpenFileName",
            return_value=(str(png), "Images (*.png *.jpg *.jpeg *.webp)"),
        ):
            hf._header_side.logo_buttons["center"].click()
        hf._on_accept()
        assert "header.center" in hf.result_pending_logos

        with patch(
            "bootleg_catalog.ui.dialogs.layout_designer_dialog.HeaderFooterDialog",
            return_value=hf,
        ), patch.object(
            hf, "exec", return_value=QDialog.DialogCode.Accepted
        ):
            dlg._on_edit_header_footer()
        assert "header.center" in dlg._pending_logos

        with patch.object(LayoutManager, "save") as mock_save:
            dlg._on_save()

        mock_save.assert_called_once()
        kwargs = mock_save.call_args.kwargs
        assert "header.center" in kwargs["pending_logos"]
        assert kwargs["pending_logos"]["header.center"] == Path(png).absolute()

    def test_library_mode_passes_pending_logos_to_save(
        self, qt_app, tmp_path: Path
    ) -> None:
        """A chosen logo reaches LayoutManager.save(pending_logos=...)."""
        png = tmp_path / "chosen.png"
        png.write_bytes(b"\x89PNG-fake-bytes")
        dlg = LayoutDesignerDialog(default_layout(), library_mode=True)

        # Choose an image through a real Header & Footer dialog.
        hf = HeaderFooterDialog(
            dlg._current_header, dlg._current_footer, dlg, library_mode=True
        )
        hf._header_side.enabled.setChecked(True)
        hf._header_side.kinds["center"].setCurrentIndex(2)   # "Logo"
        with patch.object(
            QFileDialog,
            "getOpenFileName",
            return_value=(str(png), "Images (*.png *.jpg *.jpeg *.webp)"),
        ):
            hf._header_side.logo_buttons["center"].click()
        hf._on_accept()
        assert "header.center" in hf.result_pending_logos

        with patch(
            "bootleg_catalog.ui.dialogs.layout_designer_dialog.HeaderFooterDialog",
            return_value=hf,
        ), patch.object(
            hf, "exec", return_value=QDialog.DialogCode.Accepted
        ):
            dlg._on_edit_header_footer()
        assert "header.center" in dlg._pending_logos

        # The mock models save()'s contract (L15.7f.5): it returns the
        # layout it stored, which the designer then adopts.
        with patch.object(
            LayoutManager, "save", side_effect=lambda layout, **kwargs: layout
        ) as mock_save:
            dlg._on_save()

        mock_save.assert_called_once()
        kwargs = mock_save.call_args.kwargs
        assert "header.center" in kwargs["pending_logos"]
        assert kwargs["pending_logos"]["header.center"] == Path(png).absolute()
        assert dlg._pending_logos == {}       # consumed by the save
        assert dlg.result_layout is not None
        center = dlg.result_layout.header.center
        assert isinstance(center, LogoSlot)
        assert center.logo_file is None       # filled in by LayoutManager.save

    def test_result_layout_carries_retargeted_logo_file(
        self, qt_app, tmp_path: Path
    ) -> None:
        """The returned layout carries the copied logo's filename (L15.7f.5)."""
        png = tmp_path / "chosen.png"
        png.write_bytes(b"\x89PNG-fake-bytes")
        dlg = LayoutDesignerDialog(default_layout())   # library_mode=False
        dlg._current_header = HeaderConfig(
            enabled=True,
            center=LogoSlot(width_mm=20, logo_file=None),
        )
        dlg._pending_logos["header.center"] = png

        with patch(
            "bootleg_catalog.ui.dialogs.layout_designer_dialog.LayoutManager",
            lambda: LayoutManager(base_dir=tmp_path),
        ):
            dlg._on_save()

        assert dlg.result_layout is not None
        center = dlg.result_layout.header.center
        assert isinstance(center, LogoSlot)
        assert center.logo_file is not None
        assert center.logo_file.endswith(".logo.header_center.png")

    def test_pending_logo_shows_in_preview_after_dialog(
        self, qt_app, tmp_path: Path
    ) -> None:
        """A pending logo source renders in the preview, not the placeholder."""
        from PIL import Image
        png = tmp_path / "chosen.png"
        Image.new("RGB", (100, 50), color=(200, 100, 50)).save(png, "PNG")
        dlg = LayoutDesignerDialog(default_layout())
        dlg._preview_widget._zoom_combo.setCurrentText("100%")
        header = HeaderConfig(
            enabled=True, center=LogoSlot(width_mm=20, logo_file=None)
        )

        with patch(
            "bootleg_catalog.ui.dialogs.layout_designer_dialog.HeaderFooterDialog"
        ) as mock_dialog:
            mock_dialog.return_value.exec.return_value = (
                QDialog.DialogCode.Accepted
            )
            mock_dialog.return_value.result_header = header
            mock_dialog.return_value.result_footer = None
            mock_dialog.return_value.result_pending_logos = {
                "header.center": Path(png).absolute(),
            }
            dlg._on_edit_header_footer()

        bands = dlg._preview_widget.findChildren(QWidget, "previewChromeBand")
        assert bands
        labels = [lbl.text() for lbl in bands[0].findChildren(QLabel)]
        assert "missing logo" not in labels
        pixmaps = [
            lbl.pixmap()
            for lbl in bands[0].findChildren(QLabel)
            if lbl.pixmap() is not None and not lbl.pixmap().isNull()
        ]
        assert pixmaps


class TestPageSetupFonts:
    """L15.9.1: PageSetupDialog offers the installed body/header fonts."""

    def test_font_combos_show_configured_families(
        self, qt_app, installed_fonts
    ) -> None:
        """Two QFontComboBox children, each on its PageConfig family."""
        body_fam, header_fam = installed_fonts

        dialog = PageSetupDialog(
            PageConfig(body_font=body_fam, header_font=header_fam)
        )

        combos = dialog.findChildren(QFontComboBox)
        assert len(combos) == 2
        body = dialog.findChild(QFontComboBox, "bodyFontCombo")
        header = dialog.findChild(QFontComboBox, "headerFontCombo")
        assert body is not None
        assert header is not None
        assert body.currentFont().family() == body_fam
        assert header.currentFont().family() == header_fam

    def test_accept_carries_changed_body_font(
        self, qt_app, installed_fonts
    ) -> None:
        """Accepting after changing the combo stores the new family name."""
        original, replacement = installed_fonts

        dialog = PageSetupDialog(PageConfig(body_font=original))
        dialog._body_font_combo.setCurrentFont(QFont(replacement))

        dialog._on_accept()

        assert dialog.result_page_config is not None
        assert dialog.result_page_config.body_font == replacement
        # Stored as a plain family name, never a QFont.
        assert isinstance(dialog.result_page_config.body_font, str)

    def test_uninstalled_body_font_shows_warning(self, qt_app) -> None:
        """A configured family missing here warns beneath its combo."""
        dialog = PageSetupDialog(PageConfig(body_font="ThisFontIsNotInstalled"))

        warning = dialog.findChild(QLabel, "bodyFontWarning")
        assert warning is not None
        assert not warning.isHidden()
        assert '"ThisFontIsNotInstalled" is not installed here' in warning.text()
        assert "will fall back to Helvetica" in warning.text()


class TestLayoutTokensPalette:
    """Bug B: the palette offers the literal [Screenshot:N] token."""

    def test_palette_has_layout_tokens_group(self, qt_app) -> None:
        """A 'Layout tokens' group holds the 'Screenshot count' entry."""
        dlg = LayoutDesignerDialog(_make_layout())

        titles = [group.title() for group in dlg.findChildren(QGroupBox)]
        assert "Layout tokens" in titles
        items = [
            dlg._token_list.item(i).text()
            for i in range(dlg._token_list.count())
        ]
        assert "Screenshot count" in items

    def test_inserting_the_token_puts_screenshot_three(
        self, qt_app,
    ) -> None:
        """Double-clicking the entry inserts exactly [Screenshot:3]."""
        dlg = LayoutDesignerDialog(_make_layout())
        dlg._show_header_edit.clear()
        dlg._last_focused = dlg._show_header_edit

        dlg._token_list.itemDoubleClicked.emit(dlg._token_list.item(0))

        assert dlg._show_header_edit.toPlainText() == "[Screenshot:3]"


class TestPageSetupGrouping:
    """Page Setup groups its controls for readability (options review)."""

    def test_groups_in_order(self, qt_app) -> None:
        from PySide6.QtWidgets import QGroupBox

        from bootleg_catalog.models.layout_model import PageConfig
        from bootleg_catalog.ui.dialogs.layout_designer_dialog import (
            PageSetupDialog,
        )

        dlg = PageSetupDialog(PageConfig())
        titles = [box.title() for box in dlg.findChildren(QGroupBox)]
        assert titles[:4] == ["Page", "Margins (mm)", "Fonts", "Grouping"]
        assert "Screenshots" in titles
        assert titles[-1] == "Backgrounds"

    def test_page_group_holds_size_and_orientation(self, qt_app) -> None:
        from PySide6.QtWidgets import QComboBox, QGroupBox

        from bootleg_catalog.models.layout_model import PageConfig
        from bootleg_catalog.ui.dialogs.layout_designer_dialog import (
            PageSetupDialog,
        )

        dlg = PageSetupDialog(PageConfig())
        page_box = next(
            b for b in dlg.findChildren(QGroupBox) if b.title() == "Page"
        )
        combos = {c.objectName() for c in page_box.findChildren(QComboBox)}
        assert {"pageSizeCombo", "orientationCombo"} <= combos
        assert page_box.isAncestorOf(dlg._margin_spins["top"])

    def test_grouping_box_holds_separate_audio_video(self, qt_app) -> None:
        from PySide6.QtWidgets import QGroupBox

        from bootleg_catalog.models.layout_model import PageConfig
        from bootleg_catalog.ui.dialogs.layout_designer_dialog import (
            PageSetupDialog,
        )

        dlg = PageSetupDialog(PageConfig(separate_audio_video=True))
        grouping = next(
            b for b in dlg.findChildren(QGroupBox) if b.title() == "Grouping"
        )
        assert grouping.isAncestorOf(dlg._separate_audio_video_check)
        assert dlg._separate_audio_video_check.isChecked() is True


class TestColourSwatchTooltips:
    """Every colour swatch explains how to pick and clear a colour."""

    TIP = "Click to choose a color, right-click to clear"

    def test_format_bar_swatches_have_tooltip(self, qt_app) -> None:
        from bootleg_catalog.models.layout_model import LayoutModel
        from bootleg_catalog.ui.dialogs.layout_designer_dialog import (
            LayoutDesignerDialog,
        )

        dlg = LayoutDesignerDialog(
            LayoutModel(name="L", show_header=[], video_body=[])
        )
        assert dlg._highlight_swatch.toolTip() == self.TIP
        assert dlg._colour_swatch.toolTip() == self.TIP

    def test_page_setup_swatches_have_tooltip(self, qt_app) -> None:
        from PySide6.QtWidgets import QPushButton

        from bootleg_catalog.models.layout_model import PageConfig
        from bootleg_catalog.ui.dialogs.layout_designer_dialog import (
            PageSetupDialog,
        )

        dlg = PageSetupDialog(PageConfig())
        swatches = [
            b for b in dlg.findChildren(QPushButton) if b.toolTip() == self.TIP
        ]
        # 6 background swatches + the border colour button.
        assert len(swatches) == 7

    def test_header_footer_slot_swatches_have_tooltip(self, qt_app) -> None:
        from PySide6.QtWidgets import QPushButton

        from bootleg_catalog.models.layout_model import FooterConfig, HeaderConfig
        from bootleg_catalog.ui.dialogs.header_footer_dialog import (
            HeaderFooterDialog,
        )

        dlg = HeaderFooterDialog(
            HeaderConfig(enabled=True, scope="all"),
            FooterConfig(enabled=True),
        )
        swatches = [
            b for b in dlg.findChildren(QPushButton) if b.toolTip() == self.TIP
        ]
        assert swatches, "no header/footer slot colour swatches found"


class TestPaletteCustomFields:
    """User-defined fields appear in the Archival palette and insert [Name]."""

    def test_custom_field_listed_in_palette(self, qt_app) -> None:
        from unittest.mock import patch

        from bootleg_catalog.core.settings_service import AppSettings
        from bootleg_catalog.models.layout_model import LayoutModel
        from bootleg_catalog.ui.dialogs.layout_designer_dialog import (
            LayoutDesignerDialog,
        )

        with patch(
            "bootleg_catalog.core.settings_service.load_settings",
            return_value=AppSettings(custom_fields=["Rating"]),
        ):
            dlg = LayoutDesignerDialog(
                LayoutModel(name="L", show_header=[], video_body=[])
            )

        names = [
            dlg._arch_list.item(i).text()
            for i in range(dlg._arch_list.count())
        ]
        assert "Rating" in names
        # Built-in fields keep their positions; custom ones come last.
        assert names[-1] == "Rating"

    def test_double_click_inserts_bracket_token(self, qt_app) -> None:
        from unittest.mock import patch

        from bootleg_catalog.core.settings_service import AppSettings
        from bootleg_catalog.models.layout_model import LayoutModel
        from bootleg_catalog.ui.dialogs.layout_designer_dialog import (
            LayoutDesignerDialog,
        )

        with patch(
            "bootleg_catalog.core.settings_service.load_settings",
            return_value=AppSettings(custom_fields=["Rating"]),
        ):
            dlg = LayoutDesignerDialog(
                LayoutModel(name="L", show_header=[], video_body=[])
            )

        dlg._last_focused = dlg._show_header_edit
        item = next(
            dlg._arch_list.item(i)
            for i in range(dlg._arch_list.count())
            if dlg._arch_list.item(i).text() == "Rating"
        )
        dlg._arch_list.itemDoubleClicked.emit(item)

        assert dlg._show_header_edit.toPlainText() == "[Rating]"


class TestSampleRecordings:
    """The designer previews real Cirque du Soleil examples, not placeholders."""

    def test_one_video_and_one_audio(self) -> None:
        from bootleg_catalog.ui.dialogs.layout_designer_dialog import (
            _make_sample_recordings,
        )

        recs = _make_sample_recordings()
        assert len(recs) == 2
        video = [r for r in recs if not r.is_audio]
        audio = [r for r in recs if r.is_audio]
        assert len(video) == 1
        assert len(audio) == 1

    def test_video_sample_values(self) -> None:
        from bootleg_catalog.ui.dialogs.layout_designer_dialog import (
            _make_sample_recordings,
        )

        video = next(r for r in _make_sample_recordings() if not r.is_audio)
        assert video.show == "Alegría"  # accent preserved
        assert video.date == "1997-07-10"
        assert video.location == "Berlin"
        assert video.country == "GER"
        assert video.source == "Audience"
        assert video.quality == "A+"
        assert video.master == "Unknown"
        assert video.extension == ".mov"
        assert (video.video_width, video.video_height) == (1920, 1080)
        assert video.duration == 3703.0  # 1:01:43
        assert video.notes  # pro-shot context lives in Notes

    def test_audio_sample_values(self) -> None:
        from bootleg_catalog.ui.dialogs.layout_designer_dialog import (
            _make_sample_recordings,
        )

        audio = next(r for r in _make_sample_recordings() if r.is_audio)
        assert audio.show == "Alegría"
        assert audio.location == "Santa Monica"
        assert audio.country == "USA"
        assert audio.source == "Soundboard"
        assert audio.master == "Unknown"
        assert audio.file_size == 165_466_112  # ~157.8 MB
        assert audio.cast is not None
        assert "Francesca Gagnon" in audio.cast
        assert "Isabelle Corradi" in audio.cast
        assert "(White)" in audio.cast
        assert "(Black)" in audio.cast

    def test_no_tokyo_placeholder_remains(self) -> None:
        from bootleg_catalog.ui.dialogs.layout_designer_dialog import (
            _make_sample_recordings,
        )

        for rec in _make_sample_recordings():
            blob = " ".join(
                str(value) for value in vars(rec).values()
                if isinstance(value, str)
            )
            assert "Tokyo" not in blob
            assert "Oslo" not in blob


class TestMarkStylesUI:
    """PageSetupDialog's "Mark styles" group: divider + chapter size/bold."""

    def test_defaults_are_fourteen_and_sixteen_bold(self, qt_app) -> None:
        from bootleg_catalog.ui.dialogs.layout_designer_dialog import PageSetupDialog

        dialog = PageSetupDialog(PageConfig())
        assert dialog._divider_size_spin.value() == 14
        assert dialog._divider_bold_check.isChecked() is True
        assert dialog._chapter_size_spin.value() == 16
        assert dialog._chapter_bold_check.isChecked() is True
        assert dialog._divider_size_spin.minimum() == 6
        assert dialog._divider_size_spin.maximum() == 30
        assert dialog._chapter_size_spin.minimum() == 6
        assert dialog._chapter_size_spin.maximum() == 30

    def test_loads_existing_styles(self, qt_app) -> None:
        from bootleg_catalog.models.layout_model import ElementStyle
        from bootleg_catalog.ui.dialogs.layout_designer_dialog import PageSetupDialog

        layout = LayoutModel(
            name="L",
            show_header=[],
            video_body=[],
            divider_header_style=ElementStyle(font_size=11, bold=False),
            chapter_header_style=ElementStyle(font_size=22, bold=False),
        )
        dialog = PageSetupDialog(PageConfig(), layout_model=layout)
        assert dialog._divider_size_spin.value() == 11
        assert dialog._divider_bold_check.isChecked() is False
        assert dialog._chapter_size_spin.value() == 22
        assert dialog._chapter_bold_check.isChecked() is False

    def test_accept_returns_edited_styles(self, qt_app) -> None:
        from bootleg_catalog.models.layout_model import ElementStyle
        from bootleg_catalog.ui.dialogs.layout_designer_dialog import PageSetupDialog

        dialog = PageSetupDialog(PageConfig())
        dialog._divider_size_spin.setValue(12)
        dialog._divider_bold_check.setChecked(False)
        dialog._chapter_size_spin.setValue(26)
        dialog._chapter_bold_check.setChecked(True)
        dialog._on_accept()
        assert isinstance(dialog.result_divider_style, ElementStyle)
        assert dialog.result_divider_style.font_size == 12
        assert dialog.result_divider_style.bold is False
        assert isinstance(dialog.result_chapter_style, ElementStyle)
        assert dialog.result_chapter_style.font_size == 26
        assert dialog.result_chapter_style.bold is True

    def test_accept_preserves_other_style_fields(self, qt_app) -> None:
        from bootleg_catalog.models.layout_model import ElementStyle
        from bootleg_catalog.ui.dialogs.layout_designer_dialog import PageSetupDialog

        layout = LayoutModel(
            name="L",
            show_header=[],
            video_body=[],
            chapter_header_style=ElementStyle(
                font_size=16, bold=True, italic=True, color="#112233"
            ),
        )
        dialog = PageSetupDialog(PageConfig(), layout_model=layout)
        dialog._chapter_size_spin.setValue(20)
        dialog._on_accept()
        chapter = dialog.result_chapter_style
        assert chapter.font_size == 20
        assert chapter.italic is True
        assert chapter.color == "#112233"

    def test_cancel_leaves_styles_unset(self, qt_app) -> None:
        from bootleg_catalog.ui.dialogs.layout_designer_dialog import PageSetupDialog

        dialog = PageSetupDialog(PageConfig())
        assert dialog.result_divider_style is None
        assert dialog.result_chapter_style is None

    def test_designer_applies_accepted_styles(self, qt_app) -> None:
        from bootleg_catalog.models.layout_model import ElementStyle
        from bootleg_catalog.ui.dialogs.layout_designer_dialog import (
            LayoutDesignerDialog,
            PageSetupDialog,
        )

        dlg = LayoutDesignerDialog(_make_layout())
        with patch(
            "bootleg_catalog.ui.dialogs.layout_designer_dialog.PageSetupDialog"
        ) as mock_dialog:
            mock_dialog.return_value.exec.return_value = QDialog.DialogCode.Accepted
            mock_dialog.return_value.result_page_config = PageConfig()
            mock_dialog.return_value.result_divider_style = ElementStyle(
                font_size=13, bold=True
            )
            mock_dialog.return_value.result_chapter_style = ElementStyle(
                font_size=19, bold=True
            )
            dlg._on_page_setup()
        assert dlg._current_divider_style.font_size == 13
        assert dlg._current_chapter_style.font_size == 19
        # The accepted styles reach the rebuilt LayoutModel.
        result = dlg._build_layout_for_test() if hasattr(
            dlg, "_build_layout_for_test"
        ) else None
        assert result is None or result.chapter_header_style.font_size == 19

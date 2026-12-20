"""Layout Designer dialog.

Interactive editor for building and editing a :class:`LayoutModel`
without touching JSON.  Uses the canonical layout parser/formatter,
the export preview widget, and the FieldRegistry.
"""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QColor, QFont, QFontDatabase, QTextCursor
from PySide6.QtWidgets import (
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFontComboBox,
    QGraphicsDropShadowEffect,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from bootleg_catalog.core.field_registry import (
    ARCHIVAL_FIELDS,
    SUGGESTION_FIELDS,
    TECHNICAL_FIELDS,
    custom_field_specs,
)
from bootleg_catalog.core.layout_manager import LayoutManager
from bootleg_catalog.core.layout_resolver import LayoutResolver
from bootleg_catalog.core.layout_text import format_layout_lines, parse_layout_lines
from bootleg_catalog.core.show_grouper import group_by_show
from bootleg_catalog.models.export_recording import ExportRecording
from bootleg_catalog.models.layout_model import (
    ElementStyle,
    LayoutModel,
    PageConfig,
    ScreenshotConfig,
    page_size_dimensions_mm,
)
from bootleg_catalog.ui.dialogs.header_footer_dialog import HeaderFooterDialog
from bootleg_catalog.ui.screen_fit import clamp_to_screen
from bootleg_catalog.ui.widgets.export_preview_widget import PreviewWidget
from bootleg_catalog.ui.widgets.layout_editor_view import (
    FIELD_TOKEN_RE,
    LayoutEditorView,
    classify_field_token,
    is_screenshot_token,
)


# ---------------------------------------------------------------------------
# Built-in sample recordings
# ---------------------------------------------------------------------------

def _make_sample_recordings() -> list[ExportRecording]:
    """Create the live-preview sample: one VIDEO and one AUDIO recording.

    These are SAMPLE ROWS for the Layout Designer's live preview, not
    application logic: the show, performers and dates below are fictional
    placeholder content chosen to look like a realistic archival entry
    (long cast/notes lines wrap, which exercises the layout).  Nothing
    here is consulted when a real export runs — the exporter renders
    whatever the user's document contains.  The audio entry sets
    ``is_audio`` so the preview renders the Audio Body template rather
    than the Video Body one.
    """
    return [
        # --- VIDEO: Berlin, 10 July 1997, audience shot ---
        ExportRecording(
            source_path="C:/media/bootleg-alegria-1997-07-10-berlin.mov",
            extension=".mov",
            file_size=4_500_000_000,
            duration=3703.0,  # 1:01:43
            container_format="mov,mp4,m4a,3gp,3g2,mj2",
            video_codec="h264",
            video_width=1920,
            video_height=1080,
            frame_rate=29.97,
            audio_codec="aac",
            audio_channels=2,
            audio_sample_rate=48000,
            audio_bitrate=320000,
            title="Alegría",
            year=1997,
            date="1997-07-10",
            venue="Grand Chapiteau",
            location="Berlin",
            country="GER",
            show="Alegría",
            source="Audience",
            type="Video",
            quality="A+",
            master="Unknown",
            notes="Pro-shot quality audience recording; full show.",
            screenshot_paths=[],
        ),
        # --- AUDIO: Santa Monica, October 1994, soundboard ---
        ExportRecording(
            source_path="C:/media/bootleg-alegria-1994-10-santa-monica.flac",
            extension=".flac",
            is_audio=True,
            file_size=165_466_112,  # ~157.8 MB
            duration=3480.0,
            container_format="flac",
            audio_codec="flac",
            audio_channels=2,
            audio_sample_rate=44100,
            title="Alegría",
            year=1994,
            date="1994-10",
            venue="Santa Monica",
            location="Santa Monica",
            country="USA",
            show="Alegría",
            source="Soundboard",
            type="Audio",
            quality="A+",
            master="Unknown",
            cast=(
                "Singers: Francesca Gagnon (White), "
                "Isabelle Corradi (Black)"
            ),
            screenshot_paths=[],
        ),
    ]


# ---------------------------------------------------------------------------
# Dialog
# ---------------------------------------------------------------------------

class LayoutDesignerDialog(QDialog):
    """Modal dialog for editing a LayoutModel via plain text.

    Parameters
    ----------
    layout:
        The layout to edit.  Not mutated.
    parent:
        Parent widget.
    sample_recordings:
        Optional recordings for the live preview.
    library_mode:
        True when the layout lives in the library (opened via
        "Edit Layout…"); False for the startup "New Session" flow.
        The CALLER decides whether the accepted layout is saved to the
        library; it is never inferred from the layout name.
    """

    def __init__(
        self,
        layout: LayoutModel,
        parent: QWidget | None = None,
        *,
        sample_recordings: list[ExportRecording] | None = None,
        library_mode: bool = False,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(self.tr("Layout Designer"))
        self.setMinimumSize(600, 480)
        self.setModal(True)

        self._input_layout = layout
        self._current_page_config = replace(layout.page_config)
        self._current_screenshot_config = replace(layout.screenshot_config)
        self._current_header = layout.header
        self._current_footer = layout.footer
        # Mark styles are layout-level (not PageConfig); the Page Setup
        # dialog edits them and these fields feed the rebuilt result.
        self._current_divider_style = layout.divider_header_style
        self._current_chapter_style = layout.chapter_header_style
        self._result_layout: LayoutModel | None = None
        self._sample_recordings = sample_recordings or _make_sample_recordings()
        self._last_focused: QPlainTextEdit | None = None
        self._library_mode = library_mode
        # slot id -> absolute image path, accumulated from accepted
        # Header & Footer dialogs and written by LayoutManager.save().
        self._pending_logos: dict[str, Path] = {}

        main_layout = QVBoxLayout(self)

        # --- Layout name + page setup ---
        name_row = QHBoxLayout()
        name_row.addWidget(QLabel(self.tr("Layout Name:")))
        self._name_edit = QLineEdit(layout.name)
        name_row.addWidget(self._name_edit, 1)
        self._page_setup_btn = QPushButton(self.tr("Page Setup\u2026"))
        self._page_setup_btn.setObjectName("pageSetupButton")
        self._page_setup_btn.clicked.connect(self._on_page_setup)
        name_row.addWidget(self._page_setup_btn)
        self._header_footer_btn = QPushButton(self.tr("Header && Footer\u2026"))
        self._header_footer_btn.setObjectName("headerFooterButton")
        self._header_footer_btn.clicked.connect(self._on_edit_header_footer)
        name_row.addWidget(self._header_footer_btn)
        main_layout.addLayout(name_row)

        # --- Three-column splitter ---
        splitter = QSplitter(Qt.Orientation.Horizontal)

        # Left: palette
        splitter.addWidget(self._build_palette())

        # Center: editors
        splitter.addWidget(self._build_editors())

        # Right: preview
        splitter.addWidget(self._build_preview())

        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setStretchFactor(2, 1)
        splitter.setSizes([200, 400, 400])
        main_layout.addWidget(splitter, 1)

        # --- Buttons ---
        btn_layout = QHBoxLayout()
        btn_layout.addStretch()
        self._save_btn = QPushButton(self.tr("Save"))
        self._save_btn.setDefault(True)
        self._save_btn.clicked.connect(self._on_save)
        self._cancel_btn = QPushButton(self.tr("Cancel"))
        self._cancel_btn.clicked.connect(self.reject)
        btn_layout.addWidget(self._save_btn)
        btn_layout.addWidget(self._cancel_btn)
        main_layout.addLayout(btn_layout)

        # --- Preview debounce timer ---
        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(200)
        self._preview_timer.timeout.connect(self._update_preview)
        # The status line reuses the same debounce — one timer
        # drives both, so typing never triggers a repaint storm.
        self._preview_timer.timeout.connect(self._update_validation)

        # Connect text changes to debounced preview
        self._show_header_edit.textChanged.connect(self._schedule_preview)
        self._video_body_edit.textChanged.connect(self._schedule_preview)
        self._audio_body_edit.textChanged.connect(self._schedule_preview)

        # Initial preview
        self._update_preview()
        self._update_validation()

        clamp_to_screen(self)

        # Open maximized so the preview page is legible.
        self.showMaximized()

    # -- Properties --------------------------------------------------------

    @property
    def result_layout(self) -> LayoutModel | None:
        """The edited layout, or None if cancelled."""
        return self._result_layout

    # -- Build UI ----------------------------------------------------------

    def _build_palette(self) -> QWidget:
        """Build the field palette (left column)."""
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(0, 0, 0, 0)

        # Technical fields
        tech_group = QGroupBox(self.tr("Technical {…}"))
        tech_layout = QVBoxLayout(tech_group)
        self._tech_list = QListWidget()
        for spec in TECHNICAL_FIELDS.values():
            self._tech_list.addItem(spec.display_name)
        self._tech_list.itemDoubleClicked.connect(
            lambda item: self._insert_field(item.text(), technical=True)
        )
        tech_layout.addWidget(self._tech_list)
        layout.addWidget(tech_group)

        # Archival fields (archival + suggestion)
        arch_group = QGroupBox(self.tr("Archival […]"))
        arch_layout = QVBoxLayout(arch_group)
        self._arch_list = QListWidget()
        for spec in ARCHIVAL_FIELDS.values():
            self._arch_list.addItem(spec.display_name)
        for spec in SUGGESTION_FIELDS.values():
            self._arch_list.addItem(spec.display_name)
        # User-defined fields (AppSettings.custom_fields) appear last so
        # the built-in names keep a stable position in the palette.
        for spec in custom_field_specs().values():
            self._arch_list.addItem(spec.display_name)
        self._arch_list.itemDoubleClicked.connect(
            lambda item: self._insert_field(item.text(), technical=False)
        )
        arch_layout.addWidget(self._arch_list)
        layout.addWidget(arch_group)

        # Layout tokens: literal layout syntax that is not a field, so
        # it cannot come from the registry.  Appended unconditionally
        # after the two field groups; the entry inserts a starting
        # point the user edits in place (no spinbox).
        tokens_group = QGroupBox(self.tr("Layout tokens"))
        tokens_layout = QVBoxLayout(tokens_group)
        self._token_list = QListWidget()
        self._token_list.addItem(self.tr("Screenshot count"))
        self._token_list.itemDoubleClicked.connect(
            lambda item: self._insert_text("[Screenshot:3]")
        )
        tokens_layout.addWidget(self._token_list)
        layout.addWidget(tokens_group)

        return widget

    def _build_editors(self) -> QWidget:
        """Build the text editors (center column, one floating page).

        The header editor and the tabbed video/audio body editors all
        live inside a single ``layoutPage`` frame — a white sheet with
        a hairline border and a soft drop shadow, floating on a grey
        desk.
        """
        widget = QWidget()
        widget.setStyleSheet("background-color: #F3F4F6;")
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(24, 24, 24, 24)

        # Inline formatting toolbar, directly above the page.
        # Built before the editors exist so an early FocusIn can already
        # reach _update_toolbar_state safely.
        self._format_toolbar = self._build_format_toolbar()
        layout.addWidget(self._format_toolbar)

        self._page = QFrame(widget)
        self._page.setObjectName("layoutPage")
        self._page.setStyleSheet(
            "#layoutPage {"
            "  background-color: #FFFFFF;"
            "  border: 1px solid #E5E7EB;"
            "  border-radius: 4px;"
            "}"
        )
        shadow = QGraphicsDropShadowEffect(self._page)
        shadow.setBlurRadius(24)
        shadow.setOffset(0, 2)
        shadow.setColor(QColor(0, 0, 0, 30))
        self._page.setGraphicsEffect(shadow)

        page_layout = QVBoxLayout(self._page)
        page_layout.setContentsMargins(0, 0, 0, 0)

        # --- Show Header section (fixed minimum height) ---
        page_layout.addWidget(self._make_section_label(self.tr("Show Header")))
        self._show_header_edit = LayoutEditorView(self._page)
        self._show_header_edit.setPlainText(
            format_layout_lines(self._input_layout.show_header)
        )
        self._show_header_edit.setMinimumHeight(160)
        self._show_header_edit.setTabChangesFocus(True)
        self._show_header_edit.installEventFilter(self)
        page_layout.addWidget(self._show_header_edit)

        page_layout.addWidget(self._make_divider())

        # --- Body section: Video Body / Audio Body tabs (expands) ---
        # Both body editors live on the same page frame, one per tab;
        # the tab bar itself carries the section label.
        self._body_tabs = QTabWidget(self._page)
        self._body_tabs.setObjectName("bodyTabs")

        self._video_body_edit = LayoutEditorView(self._body_tabs)
        self._video_body_edit.setPlainText(
            format_layout_lines(self._input_layout.video_body)
        )
        self._video_body_edit.setTabChangesFocus(True)
        self._video_body_edit.installEventFilter(self)
        self._body_tabs.addTab(self._video_body_edit, self.tr("Video Body"))

        self._audio_body_edit = LayoutEditorView(self._body_tabs)
        self._audio_body_edit.setPlainText(
            format_layout_lines(self._input_layout.audio_body)
        )
        self._audio_body_edit.setTabChangesFocus(True)
        self._audio_body_edit.installEventFilter(self)
        self._body_tabs.addTab(self._audio_body_edit, self.tr("Audio Body"))

        page_layout.addWidget(self._body_tabs, 1)

        # Field-reference status line: hidden until an editor
        # contains wrong-category or unknown tokens.
        self._validation_label = QLabel(self._page)
        self._validation_label.setObjectName("validationStatusLabel")
        self._validation_label.setWordWrap(True)
        self._validation_label.hide()
        page_layout.addWidget(self._validation_label)

        # The formatting toolbar enables on a live selection in
        # whichever editor last had focus — header or either body tab.
        self._show_header_edit.selectionChanged.connect(
            self._update_toolbar_state
        )
        self._video_body_edit.selectionChanged.connect(
            self._update_toolbar_state
        )
        self._audio_body_edit.selectionChanged.connect(
            self._update_toolbar_state
        )

        layout.addWidget(self._page, 1)

        # Syntax highlighting lives on the views.
        self._show_header_hl = self._show_header_edit.highlighter
        self._video_body_hl = self._video_body_edit.highlighter
        self._audio_body_hl = self._audio_body_edit.highlighter

        return widget

    @staticmethod
    def _make_section_label(text: str) -> QLabel:
        """An uppercase, letter-spaced section label."""
        label = QLabel(text)
        font = label.font()
        font.setPointSize(10)
        font.setCapitalization(QFont.Capitalization.AllUppercase)
        font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 105.0)
        label.setFont(font)
        label.setStyleSheet("QLabel { color: #6B7280; padding-bottom: 8px; }")
        return label

    @staticmethod
    def _make_divider() -> QWidget:
        """A 1px hairline between the sections, 24px apart vertically."""
        holder = QWidget()
        holder_layout = QVBoxLayout(holder)
        holder_layout.setContentsMargins(0, 24, 0, 24)
        line = QFrame(holder)
        line.setFixedHeight(1)
        line.setStyleSheet("background-color: #E5E7EB;")
        holder_layout.addWidget(line)
        return holder

    def _build_preview(self) -> QWidget:
        """Build the live preview (right column)."""
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(0, 0, 0, 0)

        layout.addWidget(QLabel(self.tr("Preview:")))

        # The preview scrolls internally — no outer QScrollArea.
        # auto_zoom_fallback: the narrow column would render Fit Width
        # below 0.5x, so the initial mode may drop to "100%" instead.
        self._preview_widget = PreviewWidget(
            page_config=self._current_page_config,
            auto_zoom_fallback=True,
        )
        layout.addWidget(self._preview_widget, 1)

        # Error label (hidden by default)
        self._error_label = QLabel()
        self._error_label.setStyleSheet("color: #c0392b; font-size: 11px;")
        self._error_label.setWordWrap(True)
        self._error_label.setVisible(False)
        layout.addWidget(self._error_label)

        return widget

    # -- Event filter for focus tracking -----------------------------------

    def eventFilter(self, obj, event):
        if event.type() == event.Type.FocusIn and isinstance(obj, QPlainTextEdit):
            self._last_focused = obj
            self._update_toolbar_state()
        return super().eventFilter(obj, event)

    # -- Palette insertion -------------------------------------------------

    def _insert_field(self, field_name: str, *, technical: bool) -> None:
        """Insert a field token into the focused editor."""
        token = f"{{{field_name}}}" if technical else f"[{field_name}]"
        self._insert_text(token)

    def _insert_text(self, text: str) -> None:
        """Insert literal *text* at the cursor of the focused editor."""
        editor = self._last_focused
        if editor is None:
            editor = self._show_header_edit

        cursor = editor.textCursor()
        cursor.insertText(text)
        editor.setFocus()

    # -- Inline formatting toolbar ------------------------------------------

    _DEFAULT_HIGHLIGHT_COLOUR = "#FFFF00"

    def _build_format_toolbar(self) -> QWidget:
        """The inline formatting bar shown directly above the page.

        Every button wraps (or unwraps) the selection of whichever
        editor last had focus — the same ``_last_focused`` the palette
        uses.  With no live selection the whole bar is disabled.
        """
        bar = QWidget(self)
        bar.setObjectName("formatToolbar")
        row = QHBoxLayout(bar)
        row.setContentsMargins(0, 0, 0, 8)
        row.setSpacing(6)

        self._bold_btn = QPushButton("B", bar)
        self._bold_btn.setObjectName("boldButton")
        self._bold_btn.setCheckable(True)
        self._bold_btn.setFixedWidth(28)
        self._bold_btn.clicked.connect(
            lambda: self._toggle_markers("**", "**")
        )
        row.addWidget(self._bold_btn)

        self._italic_btn = QPushButton("I", bar)
        self._italic_btn.setObjectName("italicButton")
        self._italic_btn.setCheckable(True)
        self._italic_btn.setFixedWidth(28)
        self._italic_btn.clicked.connect(
            lambda: self._toggle_markers("*", "*")
        )
        row.addWidget(self._italic_btn)
        row.addSpacing(10)

        self._highlight_default = self._DEFAULT_HIGHLIGHT_COLOUR
        self._highlight_btn = QPushButton(self.tr("Highlight"), bar)
        self._highlight_btn.setObjectName("highlightButton")
        self._highlight_btn.clicked.connect(self._on_highlight_clicked)
        row.addWidget(self._highlight_btn)
        self._highlight_swatch = QLabel(bar)
        self._highlight_swatch.setObjectName("highlightSwatch")
        self._highlight_swatch.setToolTip(
            self.tr("Click to choose a color, right-click to clear")
        )
        self._set_swatch_color(self._highlight_swatch, self._highlight_default)
        row.addWidget(self._highlight_swatch)

        self._colour_last = "#000000"
        self._colour_btn = QPushButton(self.tr("Text colour"), bar)
        self._colour_btn.setObjectName("textColourButton")
        self._colour_btn.clicked.connect(self._on_colour_clicked)
        row.addWidget(self._colour_btn)
        self._colour_swatch = QLabel(bar)
        self._colour_swatch.setObjectName("textColourSwatch")
        self._colour_swatch.setToolTip(
            self.tr("Click to choose a color, right-click to clear")
        )
        self._set_swatch_color(self._colour_swatch, self._colour_last)
        row.addWidget(self._colour_swatch)

        self._clear_btn = QPushButton(self.tr("Clear"), bar)
        self._clear_btn.setObjectName("clearFormatButton")
        self._clear_btn.clicked.connect(self._clear_selection_formatting)
        row.addWidget(self._clear_btn)
        row.addStretch(1)

        # Right-click re-picks the colours without wrapping anything.
        self._highlight_btn.setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu
        )
        self._highlight_btn.customContextMenuRequested.connect(
            self._pick_highlight_colour
        )
        self._colour_btn.setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu
        )
        self._colour_btn.customContextMenuRequested.connect(
            self._pick_last_colour
        )

        # Nothing focused yet.
        self._update_toolbar_state()
        return bar

    @staticmethod
    def _set_swatch_color(label: QLabel, colour: str) -> None:
        label.setStyleSheet(
            f"background-color: {colour}; border: 1px solid #9CA3AF;"
        )

    def _update_toolbar_state(self) -> None:
        """Enable the formatting buttons only while a selection is live.

        The bar reflects the editor that last had focus; with none, or
        with an empty selection, every button is disabled.
        """
        editor = self._last_focused
        enabled = editor is not None and bool(
            editor.textCursor().hasSelection()
        )
        for btn in (
            self._bold_btn,
            self._italic_btn,
            self._highlight_btn,
            self._colour_btn,
            self._clear_btn,
        ):
            btn.setEnabled(enabled)
        if not enabled:
            self._bold_btn.setChecked(False)
            self._italic_btn.setChecked(False)
            return
        cursor = editor.textCursor()
        start, end = cursor.selectionStart(), cursor.selectionEnd()
        text = editor.toPlainText()
        before = text[max(0, start - 2):start]
        after = text[end:end + 2]
        self._bold_btn.setChecked(before == "**" and after == "**")
        self._italic_btn.setChecked(
            before[-1:] == "*" and before[-2:-1] != "*"
            and after[:1] == "*" and after[1:2] != "*"
        )

    def _toggle_markers(self, open_tok: str, close_tok: str) -> None:
        """Wrap the focused selection in a marker pair — or unwrap it.

        The selection is left covering the same text afterwards, so a
        second click on the same button removes the markers again.
        """
        editor = self._last_focused
        if editor is None:
            return
        cursor = editor.textCursor()
        if not cursor.hasSelection():
            return
        start, end = cursor.selectionStart(), cursor.selectionEnd()
        length = end - start
        text = editor.toPlainText()
        o, c = len(open_tok), len(close_tok)
        if (
            text[max(0, start - o):start] == open_tok
            and text[end:end + c] == close_tok
        ):
            # Already wrapped: drop the closer first (higher offset).
            cursor.setPosition(end)
            cursor.setPosition(end + c, QTextCursor.MoveMode.KeepAnchor)
            cursor.removeSelectedText()
            cursor.setPosition(start - o)
            cursor.setPosition(start, QTextCursor.MoveMode.KeepAnchor)
            cursor.removeSelectedText()
            new_start = start - o
        else:
            cursor.setPosition(end)
            cursor.insertText(close_tok)
            cursor.setPosition(start)
            cursor.insertText(open_tok)
            new_start = start + o
        cursor.setPosition(new_start)
        cursor.setPosition(new_start + length, QTextCursor.MoveMode.KeepAnchor)
        editor.setTextCursor(cursor)
        self._update_toolbar_state()

    def _clear_selection_formatting(self) -> None:
        """Remove every marker pair that fully encloses the selection."""
        editor = self._last_focused
        if editor is None:
            return
        cursor = editor.textCursor()
        if not cursor.hasSelection():
            return
        start, end = cursor.selectionStart(), cursor.selectionEnd()
        length = end - start
        text = editor.toPlainText()
        spans: list[tuple[int, int]] = []

        before = text[max(0, start - 2):start]
        after2 = text[end:end + 2]
        if before == "**" and after2 == "**":
            spans += [(start - 2, start), (end, end + 2)]
        elif text[max(0, start - 1):start] == "*" and text[end:end + 1] == "*":
            spans += [(start - 1, start), (end, end + 1)]
        if before == "==" and after2 == "==":
            spans += [(start - 2, start), (end, end + 2)]
        for pattern, close in (
            (r"\[mark=#[0-9A-Fa-f]{6}\]", "[/mark]"),
            (r"\[color=#[0-9A-Fa-f]{6}\]", "[/color]"),
        ):
            m = re.search(pattern + r"\Z", text[:start])
            if m is not None and text[end:end + len(close)] == close:
                spans.append((m.start(), m.end()))
                spans.append((end, end + len(close)))
        if not spans:
            return

        # Delete highest-offset spans first so the others stay valid.
        for s, e in sorted(spans, key=lambda p: -p[0]):
            cur = editor.textCursor()
            cur.setPosition(s)
            cur.setPosition(e, QTextCursor.MoveMode.KeepAnchor)
            cur.removeSelectedText()
        removed_before = sum(e - s for s, e in spans if e <= start)
        new_start = start - removed_before
        cur = editor.textCursor()
        cur.setPosition(new_start)
        cur.setPosition(new_start + length, QTextCursor.MoveMode.KeepAnchor)
        editor.setTextCursor(cur)
        self._update_toolbar_state()

    def _on_highlight_clicked(self) -> None:
        """Wrap in ``==`` for the default colour, ``[mark=…]`` otherwise."""
        if self._highlight_default == self._DEFAULT_HIGHLIGHT_COLOUR:
            self._toggle_markers("==", "==")
        else:
            self._toggle_markers(
                f"[mark={self._highlight_default}]", "[/mark]"
            )

    def _on_colour_clicked(self) -> None:
        """Pick a colour and wrap the selection in ``[color=…]``."""
        colour = QColorDialog.getColor(
            QColor(self._colour_last), self, self.tr("Text colour")
        )
        if not colour.isValid():
            return
        self._colour_last = colour.name().upper()
        self._set_swatch_color(self._colour_swatch, self._colour_last)
        self._toggle_markers(f"[color={self._colour_last}]", "[/color]")

    def _pick_highlight_colour(self, _pos) -> None:
        """Right-click on Highlight: change the default highlight colour."""
        colour = QColorDialog.getColor(
            QColor(self._highlight_default), self, self.tr("Highlight colour")
        )
        if not colour.isValid():
            return
        self._highlight_default = colour.name().upper()
        self._set_swatch_color(self._highlight_swatch, self._highlight_default)

    def _pick_last_colour(self, _pos) -> None:
        """Right-click on Text colour: change the last-used colour."""
        colour = QColorDialog.getColor(
            QColor(self._colour_last), self, self.tr("Text colour")
        )
        if not colour.isValid():
            return
        self._colour_last = colour.name().upper()
        self._set_swatch_color(self._colour_swatch, self._colour_last)

    # -- Preview -----------------------------------------------------------

    def _schedule_preview(self) -> None:
        """Debounce the preview update by 200 ms."""
        self._preview_timer.start()

    def _current_validation_issues(self) -> list[tuple[str, str]]:
        """Return the list of (token_text, kind) issues currently present,
        where kind is "wrong_category" or "unknown"."""
        issues: list[tuple[str, str]] = []
        for editor in (
            self._show_header_edit,
            self._video_body_edit,
            self._audio_body_edit,
        ):
            it = FIELD_TOKEN_RE.globalMatch(editor.toPlainText())
            while it.hasNext():
                token = it.next().captured()
                if is_screenshot_token(token):
                    continue  # not a field reference
                kind = classify_field_token(token)
                if kind in ("wrong_category", "unknown"):
                    issues.append((token, kind))
        return issues

    def _update_validation(self) -> None:
        """Refresh the field-reference status line under the editors.

        Runs on the shared 200 ms debounce timer, so the registry
        lookups happen at most once per pause in typing.
        """
        issues = self._current_validation_issues()
        if not issues:
            self._validation_label.hide()
            self._validation_label.setToolTip("")
            return
        count = len(issues)
        self._validation_label.setText(
            f"{count} field reference "
            f"{'issue' if count == 1 else 'issues'}"
        )
        # Amber when every issue is a wrong delimiter pair; red as soon
        # as one token names no registered field at all.
        has_unknown = any(kind == "unknown" for _, kind in issues)
        self._validation_label.setStyleSheet(
            f"color: {'#991B1B' if has_unknown else '#92400E'};"
        )
        lines = []
        for token, kind in issues[:10]:
            if kind == "unknown":
                lines.append(f"{token} → unknown field")
            else:
                inner = token[1:-1]
                suggestion = f"[{inner}]" if token[:1] == "{" else f"{{{inner}}}"
                lines.append(f"{token} → use {suggestion}")
        self._validation_label.setToolTip("\n".join(lines))
        self._validation_label.show()

    def _update_preview(self) -> None:
        """Rebuild the live preview from current editor content."""
        try:
            show_header = parse_layout_lines(self._show_header_edit.toPlainText())
            video_body = parse_layout_lines(self._video_body_edit.toPlainText())
            audio_body = parse_layout_lines(self._audio_body_edit.toPlainText())

            layout = replace(
                self._input_layout,
                name=self._name_edit.text().strip() or "Untitled",
                show_header=show_header,
                video_body=video_body,
                audio_body=audio_body,
                # Page Setup edits live in _current_page_config; without
                # this the preview document would keep the stale copy on
                # _input_layout and lose e.g. the band background colours.
                page_config=self._current_page_config,
                screenshot_config=self._current_screenshot_config,
                header=self._current_header,
                footer=self._current_footer,
            )

            groups = group_by_show(self._sample_recordings)
            document = LayoutResolver().resolve(layout, groups)
            self._preview_widget.set_document(document)

            if document.errors:
                msgs = [e.message for e in document.errors[:3]]
                self._error_label.setText("Layout warnings: " + "; ".join(msgs))
                self._error_label.setVisible(True)
            else:
                self._error_label.setVisible(False)
        except Exception as exc:
            self._error_label.setText(f"Preview error: {exc}")
            self._error_label.setVisible(True)

    # -- Page Setup ---------------------------------------------------------

    def _on_page_setup(self) -> None:
        """Open the Page Setup dialog and apply the accepted config."""
        dialog = PageSetupDialog(
            self._current_page_config,
            screenshot_config=self._current_screenshot_config,
            layout_model=replace(
                self._input_layout,
                divider_header_style=self._current_divider_style,
                chapter_header_style=self._current_chapter_style,
            ),
            parent=self,
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        result = dialog.result_page_config
        if result is not None:
            self._current_page_config = result
            self._preview_widget.set_page_config(result)
        # Mark styles live on the layout; apply them so the preview (and
        # a saved layout) picks up the new divider/chapter sizes.
        divider_style = getattr(dialog, "result_divider_style", None)
        chapter_style = getattr(dialog, "result_chapter_style", None)
        if isinstance(divider_style, ElementStyle):
            self._current_divider_style = divider_style
        if isinstance(chapter_style, ElementStyle):
            self._current_chapter_style = chapter_style
        # A style change alters the preview's mark block sizes, so rebuild
        # the preview the same way a page-config change does.
        if (
            isinstance(divider_style, ElementStyle)
            or isinstance(chapter_style, ElementStyle)
        ):
            self._update_preview()
        # The screenshot sizing and the band background colours both live
        # in the preview document, so only a rebuilt document picks them
        # up.  The isinstance guard keeps a partially-mocked dialog from
        # feeding a non-config into the preview.
        shot = dialog.result_screenshot_config
        if isinstance(shot, ScreenshotConfig):
            self._current_screenshot_config = shot
        if result is not None or isinstance(shot, ScreenshotConfig):
            self._update_preview()

    # -- Header & Footer ----------------------------------------------------

    def _on_edit_header_footer(self) -> None:
        """Open the Header & Footer dialog and apply the accepted config."""
        dialog = HeaderFooterDialog(
            self._current_header,
            self._current_footer,
            self,
            library_mode=self._library_mode,
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self._current_header = dialog.result_header
        self._current_footer = dialog.result_footer
        # Logo choices made in this session travel to LayoutManager.save
        # when the designer saves.
        self._pending_logos.update(dialog.result_pending_logos)
        # The chosen sources are not on disk yet — hand them to the
        # preview so it renders them immediately.
        self._preview_widget.set_pending_logos(dict(self._pending_logos))
        # Rebuild the preview so the new header/footer slots render.
        self._update_preview()

    # -- Save / Cancel -----------------------------------------------------

    def _on_save(self) -> None:
        """Validate and accept."""
        name = self._name_edit.text().strip()
        if not name:
            QMessageBox.warning(self, self.tr("Layout Designer"), self.tr("Layout name cannot be empty."))
            return

        show_header = parse_layout_lines(self._show_header_edit.toPlainText())
        video_body = parse_layout_lines(self._video_body_edit.toPlainText())
        audio_body = parse_layout_lines(self._audio_body_edit.toPlainText())

        def _build_result() -> LayoutModel:
            return replace(
                self._input_layout,
                name=name,
                show_header=show_header,
                video_body=video_body,
                audio_body=audio_body,
                page_config=self._current_page_config,
                screenshot_config=self._current_screenshot_config,
                header=self._current_header,
                footer=self._current_footer,
                divider_header_style=self._current_divider_style,
                chapter_header_style=self._current_chapter_style,
            )

        self._result_layout = _build_result()
        # Persist to the library when the caller asked for it (window
        # flow) OR whenever this session chose logo images — in the
        # New-session flow (library_mode=False) the pending image must
        # still be copied and the JSON written with its logo_file, or
        # the saved layout would carry a dead reference.
        if self._library_mode or self._pending_logos:
            # Chosen logos are copied into the library directory and the
            # stored JSON picks up their <layout>.logo.<slot> filenames.
            # A snapshot is passed so the local dict can be
            # cleared after the write without aliasing what was saved.
            retargeted = LayoutManager().save(
                self._result_layout, pending_logos=dict(self._pending_logos)
            )
            self._pending_logos.clear()
            # Pending sources are on disk now (the retargeted layout
            # carries their logo_file); the preview goes back to plain
            # disk resolution.
            self._preview_widget.set_pending_logos({})
            # Adopt the retargeted header/footer and rebuild the result
            # so the layout we return to the caller carries the copied
            # files' logo_file references, not the original Nones
            # — otherwise the session/preview would hold a
            # layout whose logos resolve to nothing.
            self._current_header = retargeted.header
            self._current_footer = retargeted.footer
            self._result_layout = _build_result()
        self.accept()


# ---------------------------------------------------------------------------
# Page Setup dialog
# ---------------------------------------------------------------------------

class PageSetupDialog(QDialog):
    """Modal editor for a layout's :class:`PageConfig` and
    :class:`ScreenshotConfig`.

    Edits the page size, orientation, per-side margins, the body and
    header font families (chosen from the fonts installed on this
    machine), and the screenshot sizing used by inline
    ``[Screenshot:N]`` blocks.  On accept, :attr:`result_page_config`
    is a NEW :class:`PageConfig` with the edited fields and
    width/height recalculated from page size + orientation, and
    :attr:`result_screenshot_config` is a NEW
    :class:`ScreenshotConfig`; all other fields are preserved.  Both
    are ``None`` until the dialog is accepted.

    The font combos hold a family name (``str``), never a ``QFont``.
    A configured family that is not installed here is shown with a
    warning beneath the combo; the exporter falls back to Helvetica
    for it at export time.
    """

    def __init__(
        self,
        page_config: PageConfig,
        parent: QWidget | None = None,
        *,
        screenshot_config: ScreenshotConfig | None = None,
        layout_model: LayoutModel | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(self.tr("Page Setup"))
        self.setModal(True)
        self._initial = page_config
        self._initial_screenshots = (
            screenshot_config if screenshot_config is not None else ScreenshotConfig()
        )
        # Mark styles live on the layout (not PageConfig); a caller that
        # passes the layout gets an editor for them, otherwise the
        # defaults (divider 14 bold, chapter 16 bold) are shown.
        self._initial_layout = layout_model
        self._result_divider_style: ElementStyle | None = None
        self._result_chapter_style: ElementStyle | None = None
        self._result_page_config: PageConfig | None = None
        self._result_screenshot_config: ScreenshotConfig | None = None

        # The full form (Page + Fonts + Grouping + Screenshots +
        # Backgrounds + Mark styles) is taller than a 1366x768 screen, so
        # the fields live inside a scroll area while the OK/Cancel row
        # stays pinned below it — always reachable, never scrolled away.
        outer_layout = QVBoxLayout(self)
        outer_layout.setContentsMargins(0, 0, 0, 0)
        self._scroll = QScrollArea(self)
        self._scroll.setObjectName("pageSetupScroll")
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll_content = QWidget()
        self._scroll.setWidget(scroll_content)
        outer_layout.addWidget(self._scroll, 1)

        layout = QVBoxLayout(scroll_content)

        # --- Page: size, orientation, margins ---
        page_box = QGroupBox(self.tr("Page"))
        page_layout = QVBoxLayout(page_box)

        size_row = QHBoxLayout()
        size_row.addWidget(QLabel(self.tr("Page Size:")))
        self._size_combo = QComboBox(self)
        self._size_combo.setObjectName("pageSizeCombo")
        self._size_combo.addItems(["A4", "Letter", "A3"])
        self._size_combo.setCurrentText(page_config.page_size)
        size_row.addWidget(self._size_combo)
        size_row.addStretch()
        page_layout.addLayout(size_row)

        orient_row = QHBoxLayout()
        orient_row.addWidget(QLabel(self.tr("Orientation:")))
        self._orientation_combo = QComboBox(self)
        self._orientation_combo.setObjectName("orientationCombo")
        self._orientation_combo.addItems(["Portrait", "Landscape"])
        self._orientation_combo.setCurrentText(page_config.orientation.capitalize())
        orient_row.addWidget(self._orientation_combo)
        orient_row.addStretch()
        page_layout.addLayout(orient_row)

        margins_box = QGroupBox(self.tr("Margins (mm)"))
        margins_layout = QGridLayout(margins_box)
        effective = page_config.effective_margins_mm()
        self._margin_spins: dict[str, QDoubleSpinBox] = {}
        for row, (side, value) in enumerate(
            zip(("top", "right", "bottom", "left"), effective)
        ):
            margins_layout.addWidget(QLabel(self.tr(side.capitalize()) + ":"), row, 0)
            spin = QDoubleSpinBox(self)
            spin.setObjectName(f"margin{side.capitalize()}Spin")
            spin.setRange(0.0, 50.0)
            spin.setSingleStep(0.5)
            spin.setDecimals(1)
            spin.setValue(value)
            self._margin_spins[side] = spin
            margins_layout.addWidget(spin, row, 1)
        page_layout.addWidget(margins_box)

        reset_btn = QPushButton(self.tr("Reset margins to uniform"))
        reset_btn.setObjectName("resetMarginsButton")
        reset_btn.clicked.connect(self._on_reset_margins)
        page_layout.addWidget(reset_btn)
        layout.addWidget(page_box)

        # --- Fonts ---
        # QFontComboBox lists the fonts installed on this machine (no
        # filter — it already shows scalable fonts only).  What is
        # stored on accept is the family name (a plain str), never a
        # QFont.  setCurrentFont() does not need the family to be
        # installed: when it is not, the combo stays on its default
        # and the warning label beneath it says so.
        # QFontDatabase is a static-style class in Qt ≥ 6.8; the
        # instance constructor it replaced is deprecated.
        self._installed_fonts = {
            name.lower() for name in QFontDatabase.families()
        }
        fonts_box = QGroupBox(self.tr("Fonts"))
        fonts_layout = QGridLayout(fonts_box)

        fonts_layout.addWidget(QLabel(self.tr("Body font:")), 0, 0)
        self._body_font_combo = QFontComboBox(self)
        self._body_font_combo.setObjectName("bodyFontCombo")
        self._body_font_combo.setCurrentFont(QFont(page_config.body_font))
        fonts_layout.addWidget(self._body_font_combo, 0, 1)
        self._body_font_warning = QLabel("", self)
        self._body_font_warning.setObjectName("bodyFontWarning")
        self._body_font_warning.setWordWrap(True)
        self._body_font_warning.setStyleSheet("color: #B45309; font-size: 10px;")
        fonts_layout.addWidget(self._body_font_warning, 1, 0, 1, 2)

        fonts_layout.addWidget(QLabel(self.tr("Header font:")), 2, 0)
        self._header_font_combo = QFontComboBox(self)
        self._header_font_combo.setObjectName("headerFontCombo")
        self._header_font_combo.setCurrentFont(QFont(page_config.header_font))
        fonts_layout.addWidget(self._header_font_combo, 2, 1)
        self._header_font_warning = QLabel("", self)
        self._header_font_warning.setObjectName("headerFontWarning")
        self._header_font_warning.setWordWrap(True)
        self._header_font_warning.setStyleSheet("color: #B45309; font-size: 10px;")
        fonts_layout.addWidget(self._header_font_warning, 3, 0, 1, 2)

        # Warning state reflects the CONFIGURED family (what the
        # dialog loaded), not the combo's displayed selection.
        self._update_font_warning(
            self._body_font_warning, page_config.body_font
        )
        self._update_font_warning(
            self._header_font_warning, page_config.header_font
        )
        # The combos only offer installed fonts, so any user selection
        # clears a warning left over from the loaded configuration.
        self._body_font_combo.currentFontChanged.connect(
            lambda font: self._update_font_warning(
                self._body_font_warning, font.family()
            )
        )
        self._header_font_combo.currentFontChanged.connect(
            lambda font: self._update_font_warning(
                self._header_font_warning, font.family()
            )
        )

        # Show-header block size (the "Alegria" title above each show's
        # recordings).  Independent of the chrome header band's fixed size.
        fonts_layout.addWidget(
            QLabel(self.tr("Show header size (pt):")), 4, 0
        )
        self._show_header_size_spin = QSpinBox(self)
        self._show_header_size_spin.setObjectName("showHeaderSizeSpin")
        self._show_header_size_spin.setRange(8, 24)
        self._show_header_size_spin.setSingleStep(1)
        self._show_header_size_spin.setValue(
            int(round(getattr(page_config, "show_header_font_size_pt", 12)))
        )
        fonts_layout.addWidget(self._show_header_size_spin, 4, 1)
        layout.addWidget(fonts_box)

        # --- Grouping ---
        grouping_box = QGroupBox(self.tr("Grouping"))
        grouping_layout = QVBoxLayout(grouping_box)
        self._separate_audio_video_check = QCheckBox(
            self.tr("Separate audio and video recordings")
        )
        self._separate_audio_video_check.setObjectName("separateAudioVideoCheck")
        self._separate_audio_video_check.setChecked(
            bool(page_config.separate_audio_video)
        )
        grouping_layout.addWidget(self._separate_audio_video_check)

        # Gap between consecutive recordings.  One value drives the
        # PDF wrapper margin and the Preview spacer, so the two views
        # stay in step.
        gap_row = QHBoxLayout()
        gap_row.addWidget(QLabel(self.tr("Recording gap (px)")))
        self._recording_gap_spin = QSpinBox()
        self._recording_gap_spin.setObjectName("recordingGapSpin")
        self._recording_gap_spin.setRange(0, 200)
        self._recording_gap_spin.setSingleStep(2)
        self._recording_gap_spin.setValue(
            max(0, int(page_config.recording_gap_px))
        )
        gap_row.addWidget(self._recording_gap_spin)
        gap_row.addStretch(1)
        grouping_layout.addLayout(gap_row)
        layout.addWidget(grouping_box)

        # --- Mark styles: divider and chapter headings ---
        # Both mark kinds render as a shaded full-width block; a chapter
        # is typically larger so it reads as a section break.  Size + bold
        # are the only knobs the PDF/DOCX/Preview paths consume.
        marks_box = QGroupBox(self.tr("Mark styles"))
        marks_layout = QVBoxLayout(marks_box)

        divider_style = getattr(self._initial_layout, "divider_header_style", None)
        chapter_style = getattr(self._initial_layout, "chapter_header_style", None)

        divider_row = QHBoxLayout()
        divider_row.addWidget(QLabel(self.tr("Divider font size:")))
        self._divider_size_spin = QSpinBox()
        self._divider_size_spin.setObjectName("dividerFontSizeSpin")
        self._divider_size_spin.setRange(6, 30)
        self._divider_size_spin.setValue(
            int(getattr(divider_style, "font_size", None) or 14)
        )
        divider_row.addWidget(self._divider_size_spin)
        self._divider_bold_check = QCheckBox(self.tr("Bold"))
        self._divider_bold_check.setObjectName("dividerBoldCheck")
        self._divider_bold_check.setChecked(
            True if divider_style is None else bool(divider_style.bold)
        )
        divider_row.addWidget(self._divider_bold_check)
        divider_row.addStretch(1)
        marks_layout.addLayout(divider_row)

        chapter_row = QHBoxLayout()
        chapter_row.addWidget(QLabel(self.tr("Chapter font size:")))
        self._chapter_size_spin = QSpinBox()
        self._chapter_size_spin.setObjectName("chapterFontSizeSpin")
        self._chapter_size_spin.setRange(6, 30)
        self._chapter_size_spin.setValue(
            int(getattr(chapter_style, "font_size", None) or 16)
        )
        chapter_row.addWidget(self._chapter_size_spin)
        self._chapter_bold_check = QCheckBox(self.tr("Bold"))
        self._chapter_bold_check.setObjectName("chapterBoldCheck")
        self._chapter_bold_check.setChecked(
            True if chapter_style is None else bool(chapter_style.bold)
        )
        chapter_row.addWidget(self._chapter_bold_check)
        chapter_row.addStretch(1)
        marks_layout.addLayout(chapter_row)
        layout.addWidget(marks_box)

        # --- Screenshots ---
        # Sizing for inline [Screenshot:N] blocks, shared by the preview
        # and the PDF exporter.
        shots_box = QGroupBox(self.tr("Screenshots"))
        shots_layout = QGridLayout(shots_box)
        shots = self._initial_screenshots

        shots_layout.addWidget(QLabel(self.tr("Max width (px):")), 0, 0)
        self._shot_width_spin = QSpinBox(self)
        self._shot_width_spin.setObjectName("shotMaxWidthSpin")
        self._shot_width_spin.setRange(50, 1000)
        self._shot_width_spin.setSingleStep(10)
        self._shot_width_spin.setValue(shots.max_width_px)
        shots_layout.addWidget(self._shot_width_spin, 0, 1)

        shots_layout.addWidget(QLabel(self.tr("Max height (px):")), 1, 0)
        self._shot_height_spin = QSpinBox(self)
        self._shot_height_spin.setObjectName("shotMaxHeightSpin")
        self._shot_height_spin.setRange(50, 1000)
        self._shot_height_spin.setSingleStep(10)
        self._shot_height_spin.setValue(shots.max_height_px)
        shots_layout.addWidget(self._shot_height_spin, 1, 1)

        shots_layout.addWidget(QLabel(self.tr("Layout:")), 2, 0)
        self._shot_layout_combo = QComboBox(self)
        self._shot_layout_combo.setObjectName("shotLayoutCombo")
        self._shot_layout_combo.addItems(["row", "grid"])
        self._shot_layout_combo.setCurrentText(shots.layout)
        self._shot_layout_combo.currentTextChanged.connect(
            self._on_shot_layout_changed
        )
        shots_layout.addWidget(self._shot_layout_combo, 2, 1)

        self._shot_per_row_label = QLabel(self.tr("Photos per row:"))
        shots_layout.addWidget(self._shot_per_row_label, 3, 0)
        self._shot_per_row_spin = QSpinBox(self)
        self._shot_per_row_spin.setObjectName("shotPhotosPerRowSpin")
        self._shot_per_row_spin.setRange(1, 6)
        self._shot_per_row_spin.setValue(shots.photos_per_row)
        shots_layout.addWidget(self._shot_per_row_spin, 3, 1)

        # Visual knobs (L15.9.3): gap, border, corner radius, alignment.
        shots_layout.addWidget(QLabel(self.tr("Spacing (px):")), 4, 0)
        self._shot_spacing_spin = QSpinBox(self)
        self._shot_spacing_spin.setObjectName("shotSpacingSpin")
        self._shot_spacing_spin.setRange(0, 40)
        self._shot_spacing_spin.setSingleStep(1)
        self._shot_spacing_spin.setValue(shots.spacing_px)
        shots_layout.addWidget(self._shot_spacing_spin, 4, 1)

        shots_layout.addWidget(QLabel(self.tr("Border width (px):")), 5, 0)
        self._shot_border_width_spin = QSpinBox(self)
        self._shot_border_width_spin.setObjectName("shotBorderWidthSpin")
        self._shot_border_width_spin.setRange(0, 10)
        self._shot_border_width_spin.setSingleStep(1)
        self._shot_border_width_spin.setValue(shots.border_width_px)
        shots_layout.addWidget(self._shot_border_width_spin, 5, 1)

        self._shot_border_color = shots.border_color
        shots_layout.addWidget(QLabel(self.tr("Border colour:")), 6, 0)
        self._shot_border_colour_button = QPushButton(self)
        self._shot_border_colour_button.setObjectName("shotBorderColourButton")
        self._shot_border_colour_button.setToolTip(
            self.tr("Click to choose a color, right-click to clear")
        )
        self._update_shot_border_swatch()
        self._shot_border_colour_button.clicked.connect(
            self._on_shot_border_colour_clicked
        )
        shots_layout.addWidget(self._shot_border_colour_button, 6, 1)

        shots_layout.addWidget(QLabel(self.tr("Corner radius (px):")), 7, 0)
        self._shot_corner_radius_spin = QSpinBox(self)
        self._shot_corner_radius_spin.setObjectName("shotCornerRadiusSpin")
        self._shot_corner_radius_spin.setRange(0, 40)
        self._shot_corner_radius_spin.setSingleStep(1)
        self._shot_corner_radius_spin.setValue(shots.corner_radius_px)
        shots_layout.addWidget(self._shot_corner_radius_spin, 7, 1)

        shots_layout.addWidget(QLabel(self.tr("Alignment:")), 8, 0)
        self._shot_align_combo = QComboBox(self)
        self._shot_align_combo.setObjectName("shotAlignCombo")
        self._shot_align_combo.addItems(["Left", "Center", "Right"])
        self._shot_align_combo.setCurrentText(shots.align.capitalize())
        shots_layout.addWidget(self._shot_align_combo, 8, 1)

        # Only meaningful for a grid; hidden while "row" is selected.
        self._on_shot_layout_changed(shots.layout)
        layout.addWidget(shots_box)

        # --- Backgrounds ---
        # One swatch-button per background colour, same widget shape as
        # the border-colour control above: the button text and background
        # show the current colour ("None" when unset).  Left-click picks
        # a colour; right-click clears back to None.  The screenshot
        # colour belongs to the ScreenshotConfig, the other five to the
        # PageConfig — see _on_accept.
        bg_box = QGroupBox(self.tr("Backgrounds"))
        bg_box.setObjectName("backgroundsGroupBox")
        bg_layout = QGridLayout(bg_box)
        self._bg_colors: dict[str, str | None] = {
            "page": page_config.page_background_color,
            "header": page_config.header_background_color,
            "footer": page_config.footer_background_color,
            "text": page_config.text_background_color,
            "show_header": page_config.show_header_background_color,
            "screenshot": shots.background_color,
        }
        self._bg_buttons: dict[str, QPushButton] = {}
        for row, (key, label_text, object_name) in enumerate((
            ("page", self.tr("Page background"), "pageBackgroundButton"),
            ("header", self.tr("Header background"), "headerBackgroundButton"),
            ("footer", self.tr("Footer background"), "footerBackgroundButton"),
            ("text", self.tr("Text background"), "textBackgroundButton"),
            ("show_header", self.tr("Show header background"), "showHeaderBackgroundButton"),
            ("screenshot", self.tr("Screenshot background"), "screenshotBackgroundButton"),
        )):
            bg_layout.addWidget(QLabel(label_text + ":"), row, 0)
            button = QPushButton(self)
            button.setObjectName(object_name)
            button.setToolTip(
                self.tr("Click to choose a color, right-click to clear")
            )
            button.clicked.connect(
                lambda _checked=False, k=key: self._on_bg_clicked(k)
            )
            button.setContextMenuPolicy(
                Qt.ContextMenuPolicy.CustomContextMenu
            )
            button.customContextMenuRequested.connect(
                lambda _pos, k=key: self._on_bg_cleared(k)
            )
            self._bg_buttons[key] = button
            bg_layout.addWidget(button, row, 1)
            self._update_bg_swatch(key)
        layout.addWidget(bg_box)

        # --- Buttons (pinned below the scroll, never scrolled away) ---
        self._ok_btn = QPushButton(self.tr("OK"))
        self._ok_btn.setObjectName("pageSetupOkButton")
        self._ok_btn.setDefault(True)
        self._ok_btn.clicked.connect(self._on_accept)
        self._cancel_btn = QPushButton(self.tr("Cancel"))
        self._cancel_btn.setObjectName("pageSetupCancelButton")
        self._cancel_btn.clicked.connect(self.reject)
        button_bar = QWidget()
        btn_row = QHBoxLayout(button_bar)
        btn_row.addStretch()
        btn_row.addWidget(self._ok_btn)
        btn_row.addWidget(self._cancel_btn)
        outer_layout.addWidget(button_bar)

        # Shrink to fit small screens (1366x768): the scroll area keeps
        # the fields reachable even when the clamped height is short.
        clamp_to_screen(self)

    @property
    def result_page_config(self) -> PageConfig | None:
        """The accepted PageConfig, or None if cancelled."""
        return self._result_page_config

    @property
    def result_screenshot_config(self) -> ScreenshotConfig | None:
        """The accepted ScreenshotConfig, or None if cancelled."""
        return self._result_screenshot_config

    @property
    def result_divider_style(self) -> ElementStyle | None:
        """The accepted divider ElementStyle, or None if cancelled."""
        return self._result_divider_style

    @property
    def result_chapter_style(self) -> ElementStyle | None:
        """The accepted chapter ElementStyle, or None if cancelled."""
        return self._result_chapter_style

    def _on_shot_layout_changed(self, value: str) -> None:
        """Show the photos-per-row control only for a grid layout."""
        is_grid = value == "grid"
        self._shot_per_row_label.setVisible(is_grid)
        self._shot_per_row_spin.setVisible(is_grid)

    def _update_shot_border_swatch(self) -> None:
        """Show the border colour as the button's background swatch."""
        self._shot_border_colour_button.setText(self._shot_border_color)
        self._shot_border_colour_button.setStyleSheet(
            f"background-color: {self._shot_border_color};"
        )

    def _on_shot_border_colour_clicked(self) -> None:
        """Pick the screenshot border colour with the colour dialog."""
        colour = QColorDialog.getColor(
            QColor(self._shot_border_color), self, self.tr("Border colour")
        )
        if not colour.isValid():
            return
        # QColor.name() already returns the lowercase "#rrggbb" form.
        self._shot_border_color = colour.name()
        self._update_shot_border_swatch()

    def _update_bg_swatch(self, key: str) -> None:
        """Show one background colour as its button's swatch (or "None")."""
        colour = self._bg_colors[key]
        button = self._bg_buttons[key]
        if colour is None:
            button.setText("None")
            button.setStyleSheet(
                "background-color: #FFFFFF; color: #6B7280;"
                " border: 1px solid #9CA3AF;"
            )
        else:
            button.setText(colour)
            button.setStyleSheet(
                f"background-color: {colour}; border: 1px solid #9CA3AF;"
            )

    def _on_bg_clicked(self, key: str) -> None:
        """Pick one background colour with the colour dialog."""
        current = self._bg_colors[key] or "#FFFFFF"
        colour = QColorDialog.getColor(
            QColor(current), self, self.tr("Background colour")
        )
        if not colour.isValid():
            return
        # QColor.name() already returns the lowercase "#rrggbb" form.
        self._bg_colors[key] = colour.name()
        self._update_bg_swatch(key)

    def _on_bg_cleared(self, key: str) -> None:
        """Clear one background colour back to None (right-click)."""
        self._bg_colors[key] = None
        self._update_bg_swatch(key)

    def _update_font_warning(self, label: QLabel, family: str) -> None:
        """Show *label* beneath a font combo only for a missing family.

        A family counts as missing when this machine does not have it.
        "Helvetica" is excluded on purpose: it is the fpdf built-in and
        the fallback family itself, so it is never at risk (a warning
        claiming Helvetica falls back to Helvetica would be noise).
        """
        missing = bool(family) and family.lower() != "helvetica" \
            and family.lower() not in self._installed_fonts
        label.setText(
            f'"{family}" is not installed here \u2014 '
            "will fall back to Helvetica."
        )
        label.setVisible(missing)

    def _on_reset_margins(self) -> None:
        """Set all four margin spin boxes back to the uniform margin."""
        for spin in self._margin_spins.values():
            spin.setValue(self._initial.margin_mm)

    def _on_accept(self) -> None:
        """Build the result PageConfig and accept."""
        orientation = self._orientation_combo.currentText().lower()
        # width_mm/height_mm are re-derived from page_size + orientation
        # by PageConfig.__post_init__; passing them explicitly is redundant
        # but documents the source of truth.
        width_mm, height_mm = page_size_dimensions_mm(
            self._size_combo.currentText(), orientation
        )
        self._result_page_config = replace(
            self._initial,
            page_size=self._size_combo.currentText(),
            orientation=orientation,
            width_mm=width_mm,
            height_mm=height_mm,
            margin_top_mm=self._margin_spins["top"].value(),
            margin_right_mm=self._margin_spins["right"].value(),
            margin_bottom_mm=self._margin_spins["bottom"].value(),
            margin_left_mm=self._margin_spins["left"].value(),
            # Family names (str) as displayed by the combos.
            body_font=self._body_font_combo.currentFont().family(),
            header_font=self._header_font_combo.currentFont().family(),
            page_background_color=self._bg_colors["page"],
            header_background_color=self._bg_colors["header"],
            footer_background_color=self._bg_colors["footer"],
            text_background_color=self._bg_colors["text"],
            show_header_background_color=self._bg_colors["show_header"],
            separate_audio_video=(
                self._separate_audio_video_check.isChecked()
            ),
            recording_gap_px=self._recording_gap_spin.value(),
            show_header_font_size_pt=float(
                self._show_header_size_spin.value()
            ),
        )
        # Mark styles: build a full ElementStyle carrying the initial
        # style's other fields (color/italic) when one existed, otherwise
        # a fresh style with just size + bold (the only knobs the UI edits).
        base_divider = getattr(self._initial_layout, "divider_header_style", None)
        base_chapter = getattr(self._initial_layout, "chapter_header_style", None)
        divider_kwargs = (
            base_divider.to_dict() if base_divider is not None else {}
        )
        chapter_kwargs = (
            base_chapter.to_dict() if base_chapter is not None else {}
        )
        self._result_divider_style = ElementStyle(
            **{
                **divider_kwargs,
                "font_size": self._divider_size_spin.value(),
                "bold": self._divider_bold_check.isChecked(),
            }
        )
        self._result_chapter_style = ElementStyle(
            **{
                **chapter_kwargs,
                "font_size": self._chapter_size_spin.value(),
                "bold": self._chapter_bold_check.isChecked(),
            }
        )
        self._result_screenshot_config = replace(
            self._initial_screenshots,
            max_width_px=self._shot_width_spin.value(),
            max_height_px=self._shot_height_spin.value(),
            layout=self._shot_layout_combo.currentText(),
            photos_per_row=self._shot_per_row_spin.value(),
            spacing_px=self._shot_spacing_spin.value(),
            border_width_px=self._shot_border_width_spin.value(),
            border_color=self._shot_border_color,
            corner_radius_px=self._shot_corner_radius_spin.value(),
            align=self._shot_align_combo.currentText().lower(),
            background_color=self._bg_colors["screenshot"],
        )
        self.accept()

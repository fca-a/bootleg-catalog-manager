"""Settings dialog for configuring language, FFmpeg paths, and suggestions."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from bootleg_catalog.core.settings_service import AppSettings
from bootleg_catalog.ui.screen_fit import clamp_to_screen


class SettingsDialog(QDialog):
    """Modal dialog for editing global application settings.

    Use :attr:`settings` to retrieve the (possibly modified) settings
    object after the dialog is accepted.
    """

    def __init__(self, settings: AppSettings, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(self.tr("Settings"))
        self.setMinimumWidth(520)
        self._language_at_open = settings.language

        self._settings = AppSettings(
            ffmpeg_path=settings.ffmpeg_path,
            ffprobe_path=settings.ffprobe_path,
            theme=settings.theme,
            type_suggestions=list(settings.type_suggestions),
            source_suggestions=list(settings.source_suggestions),
            quality_suggestions=list(settings.quality_suggestions),
            trade_status_suggestions=list(settings.trade_status_suggestions),
            nft_until_text=settings.nft_until_text,
            language=settings.language,
            last_dirs=dict(settings.last_dirs),
            custom_fields=list(settings.custom_fields),
        )

        # Suggestion list -> its Remove button (enabled only with a row
        # selected).  Kept for discoverability and tests.
        self._remove_buttons: dict[QListWidget, QPushButton] = {}

        # Scrollable content: at 1366x768 the full form is taller than the
        # screen, so the Save/Cancel row must remain reachable by scrolling.
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self._scroll = QScrollArea(self)
        self._scroll.setObjectName("settingsScroll")
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        # Vertical scrolling only: a single-column form never needs a
        # horizontal scrollbar, and one would just clip the labels.
        self._scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        self._scroll.setWidget(content)
        outer.addWidget(self._scroll)

        # --- General ---
        general_box = QGroupBox(self.tr("General"))
        general_layout = QVBoxLayout(general_box)

        general_layout.addWidget(QLabel(self.tr("Language:")))
        self._language_combo = QComboBox(self)
        self._language_combo.addItem(self.tr("English"), "en")
        self._language_combo.addItem(self.tr("Español"), "es")
        current_language = self._language_combo.findData(
            self._settings.language,
        )
        if current_language >= 0:
            self._language_combo.setCurrentIndex(current_language)
        general_layout.addWidget(self._language_combo)

        general_layout.addWidget(QLabel(self.tr("Theme:")))
        self._theme_combo = QComboBox(self)
        self._theme_combo.addItem(self.tr("White"), "white")
        self._theme_combo.addItem(self.tr("Modern"), "modern")
        self._theme_combo.addItem(self.tr("Dark"), "dark")
        current_theme = self._theme_combo.findData(self._settings.theme)
        if current_theme >= 0:
            self._theme_combo.setCurrentIndex(current_theme)
        general_layout.addWidget(self._theme_combo)
        layout.addWidget(general_box)

        # --- Paths ---
        paths_box = QGroupBox(self.tr("Paths"))
        paths_layout = QVBoxLayout(paths_box)

        paths_layout.addWidget(QLabel(self.tr("FFmpeg executable path (optional):")))
        ffmpeg_row = QHBoxLayout()
        self._ffmpeg_edit = QLineEdit(self._settings.ffmpeg_path)
        self._ffmpeg_edit.setPlaceholderText(
            self.tr("Leave empty to use system PATH"),
        )
        ffmpeg_row.addWidget(self._ffmpeg_edit, stretch=1)
        ffmpeg_browse = QPushButton(self.tr("Browse..."))
        ffmpeg_browse.clicked.connect(self._browse_ffmpeg)
        ffmpeg_row.addWidget(ffmpeg_browse)
        paths_layout.addLayout(ffmpeg_row)

        paths_layout.addWidget(QLabel(self.tr("FFprobe executable path (optional):")))
        ffprobe_row = QHBoxLayout()
        self._ffprobe_edit = QLineEdit(self._settings.ffprobe_path)
        self._ffprobe_edit.setPlaceholderText(
            self.tr("Leave empty to use system PATH"),
        )
        ffprobe_row.addWidget(self._ffprobe_edit, stretch=1)
        ffprobe_browse = QPushButton(self.tr("Browse..."))
        ffprobe_browse.clicked.connect(self._browse_ffprobe)
        ffprobe_row.addWidget(ffprobe_browse)
        paths_layout.addLayout(ffprobe_row)
        layout.addWidget(paths_box)

        # --- Trade ---
        trade_box = QGroupBox(self.tr("Trade"))
        trade_layout = QVBoxLayout(trade_box)

        trade_layout.addWidget(QLabel(self.tr("NFT 'until' text:")))
        self._nft_until_edit = QLineEdit(self._settings.nft_until_text)
        self._nft_until_edit.setPlaceholderText("until")
        trade_layout.addWidget(self._nft_until_edit)

        self._trade_status_list, self._trade_status_edit = (
            self._build_suggestion_section(
                trade_layout, self.tr("Trade Status suggestions:"),
                self._settings.trade_status_suggestions,
            )
        )
        layout.addWidget(trade_box)

        # --- Suggestion lists ---
        suggestions_box = QGroupBox(self.tr(
            "Suggestion lists (autocomplete only - free text is always allowed):"
        ))
        suggestions_layout = QVBoxLayout(suggestions_box)
        self._type_list, self._type_edit = self._build_suggestion_section(
            suggestions_layout, self.tr("Type suggestions:"),
            self._settings.type_suggestions,
        )
        self._source_list, self._source_edit = self._build_suggestion_section(
            suggestions_layout, self.tr("Source suggestions:"),
            self._settings.source_suggestions,
        )
        self._quality_list, self._quality_edit = self._build_suggestion_section(
            suggestions_layout, self.tr("Quality suggestions:"),
            self._settings.quality_suggestions,
        )
        layout.addWidget(suggestions_box)

        # --- User-defined archival fields ---
        custom_box = QGroupBox(self.tr("Custom fields:"))
        custom_layout = QVBoxLayout(custom_box)
        custom_layout.addWidget(QLabel(self.tr(
            "Extra archival fields; each one adds a [Name] token to the "
            "layout palette and a box in Edit Recording."
        )))
        self._custom_list, self._custom_edit = self._build_suggestion_section(
            custom_layout, "", self._settings.custom_fields,
            reject_duplicates=True,
        )
        layout.addWidget(custom_box)

        # --- Buttons ---
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        cancel_btn = QPushButton(self.tr("Cancel"))
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)
        save_btn = QPushButton(self.tr("Save"))
        save_btn.setObjectName("saveButton")
        save_btn.setDefault(True)
        save_btn.clicked.connect(self._on_save)
        btn_row.addWidget(save_btn)
        layout.addLayout(btn_row)

        clamp_to_screen(self)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @property
    def settings(self) -> AppSettings:
        return self._settings

    # ------------------------------------------------------------------
    # Slots
    # ------------------------------------------------------------------

    def _browse_ffmpeg(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, self.tr("Select FFmpeg Executable"), "",
            self.tr("Executables (*.exe);;All files (*.*)"),
        )
        if path:
            self._ffmpeg_edit.setText(path)

    def _browse_ffprobe(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, self.tr("Select FFprobe Executable"), "",
            self.tr("Executables (*.exe);;All files (*.*)"),
        )
        if path:
            self._ffprobe_edit.setText(path)

    def _on_save(self) -> None:
        ffmpeg = self._ffmpeg_edit.text().strip()
        ffprobe = self._ffprobe_edit.text().strip()

        # Validate non-empty paths
        if ffmpeg and not Path(ffmpeg).is_file():
            QMessageBox.warning(
                self,
                self.tr("Invalid Path"),
                self.tr("FFmpeg executable not found:\n%1").replace(
                    "%1", ffmpeg,
                ),
            )
            return
        if ffprobe and not Path(ffprobe).is_file():
            QMessageBox.warning(
                self,
                self.tr("Invalid Path"),
                self.tr("FFprobe executable not found:\n%1").replace(
                    "%1", ffprobe,
                ),
            )
            return

        self._settings.ffmpeg_path = ffmpeg
        self._settings.ffprobe_path = ffprobe
        self._settings.theme = self._theme_combo.currentData() or "modern"
        self._settings.type_suggestions = self._read_suggestions(self._type_list)
        self._settings.source_suggestions = self._read_suggestions(self._source_list)
        self._settings.quality_suggestions = self._read_suggestions(self._quality_list)
        self._settings.trade_status_suggestions = self._read_suggestions(
            self._trade_status_list
        )
        self._settings.custom_fields = self._read_suggestions(self._custom_list)
        self._settings.nft_until_text = (
            self._nft_until_edit.text().strip() or "until"
        )
        self._settings.language = self._language_combo.currentData() or "en"
        language_changed = self._settings.language != self._language_at_open
        self.accept()
        if language_changed:
            # Restart-only switch: no dynamic retranslation in this build.
            QMessageBox.information(
                self,
                self.tr("Language changed"),
                self.tr(
                    "Restart the application to apply the new language.",
                ),
            )

    # ------------------------------------------------------------------
    # Suggestion sections
    # ------------------------------------------------------------------

    def _build_suggestion_section(
        self,
        layout: QVBoxLayout,
        title: str,
        values: list[str],
        *,
        reject_duplicates: bool = False,
    ) -> tuple[QListWidget, QLineEdit]:
        if title:
            layout.addWidget(QLabel(title))
        list_widget = QListWidget()
        list_widget.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        list_widget.setMinimumHeight(72)
        list_widget.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        list_widget.addItems(values)
        layout.addWidget(list_widget)

        def add() -> None:
            self._add_suggestion(
                list_widget, edit, reject_duplicates=reject_duplicates,
            )

        row = QHBoxLayout()
        edit = QLineEdit()
        edit.setPlaceholderText(self.tr("New value..."))
        edit.returnPressed.connect(add)
        row.addWidget(edit, stretch=1)
        add_btn = QPushButton(self.tr("Add"))
        add_btn.clicked.connect(add)
        row.addWidget(add_btn)
        remove_btn = QPushButton(self.tr("Remove"))
        remove_btn.setObjectName("removeSuggestionButton")
        # Remove is only meaningful with a selected row.
        remove_btn.setEnabled(False)
        remove_btn.clicked.connect(lambda: self._remove_suggestion(list_widget))
        list_widget.itemSelectionChanged.connect(
            lambda: remove_btn.setEnabled(list_widget.currentRow() >= 0)
        )
        row.addWidget(remove_btn)
        layout.addLayout(row)
        self._remove_buttons[list_widget] = remove_btn
        return list_widget, edit

    @staticmethod
    def _add_suggestion(
        list_widget: QListWidget,
        edit: QLineEdit,
        *,
        reject_duplicates: bool = False,
    ) -> None:
        text = edit.text().strip()
        if not text:
            return
        if reject_duplicates:
            existing = {
                list_widget.item(i).text()
                for i in range(list_widget.count())
            }
            if text in existing:
                # A repeated custom field name would render twice in the
                # palette and collide in the recording's value dict.
                return
        list_widget.addItem(text)
        edit.clear()

    @staticmethod
    def _remove_suggestion(list_widget: QListWidget) -> None:
        row = list_widget.currentRow()
        if row >= 0:
            list_widget.takeItem(row)

    @staticmethod
    def _read_suggestions(list_widget: QListWidget) -> list[str]:
        return [
            list_widget.item(i).text()
            for i in range(list_widget.count())
        ]

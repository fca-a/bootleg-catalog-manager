"""Export Preview window.

Non-modal main window that shows a live preview of an ExportSession and
provides Add/Edit/Remove/Export actions plus session persistence
(New / Open / Save / Save As).  Completely isolated from the catalog,
repository, SQLite, and Recording.
"""

from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QModelIndex, QThread, Qt, Signal
from PySide6.QtGui import QAction, QCloseEvent, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from bootleg_catalog import __version__
from bootleg_catalog.core.debug_report import build_debug_report
from bootleg_catalog.core.export_session import ExportSessionError
from bootleg_catalog.core.export_session_service import (
    ExportSessionService,
    ExportSessionServiceError,
)
from bootleg_catalog.core.layout_manager import (
    LayoutManager,
    LayoutManagerError,
    default_layout,
)
from bootleg_catalog.core.layout_pdf_exporter import export_layout_pdf
from bootleg_catalog.core.layout_docx_exporter import export_layout_docx
from bootleg_catalog.core.layout_xlsx_exporter import LayoutXLSXExportError, export_layout_xlsx
from bootleg_catalog.core.multi_part import aggregate_parts, apply_resolutions
from bootleg_catalog.core.recent_sessions import RecentSessions, RecentSessionsError
from bootleg_catalog.core.rip_scanner import (
    RipScanError,
    RipScanResult,
    scan_rip_folder,
)
from bootleg_catalog.core.session_store import SessionStoreError
from bootleg_catalog.core.settings_service import (
    SETTINGS_FILE,
    load_settings,
    save_settings,
)
from bootleg_catalog.core.scanner import VIDEO_FILE_FILTER
from bootleg_catalog.models.export_recording import ExportRecording
from bootleg_catalog.ui.dialogs.about_dialog import AboutDialog
from bootleg_catalog.ui.dialogs.divergence_resolution_dialog import (
    DivergenceResolutionDialog,
)
from bootleg_catalog.ui.dialogs.export_recording_dialog import (
    AddRecordingDialog,
    EditExportRecordingDialog,
)
from bootleg_catalog.ui.dialogs.layout_designer_dialog import LayoutDesignerDialog
from bootleg_catalog.ui.dialogs.part_order_dialog import PartOrderDialog
from bootleg_catalog.ui.dialogs.rip_metadata_dialog import (
    RipMetadataDialog,
    parse_duration_text,
)
from bootleg_catalog.ui.dialogs.screenshot_manager_dialog import ScreenshotManagerDialog
from bootleg_catalog.ui.dialogs.settings_dialog import SettingsDialog
from bootleg_catalog.ui.dir_memory import (
    ADD_VIDEO,
    ADD_AUDIO,
    DEBUG_REPORT,
    EXPORT_DOCX,
    EXPORT_PDF,
    EXPORT_XLSX,
    OPEN_SESSION,
    SAVE_SESSION,
    last_dir,
    remember_dir,
)
from bootleg_catalog.ui.theme import apply_theme
from bootleg_catalog.ui.widgets.export_preview_widget import PreviewWidget
from bootleg_catalog.ui.widgets.flow_layout import FlowLayout
from bootleg_catalog.core.export_session import SessionMark
from bootleg_catalog.ui.widgets.recording_table_model import RecordingTableModel
from bootleg_catalog.ui.workers.probe_worker import ProbeWorker
from bootleg_catalog.ui.workers.rip_scan_worker import BatchProbeWorker, RipScanWorker
from bootleg_catalog.utils.logging import get_logger
from bootleg_catalog.utils.paths import app_data_dir, format_file_size

# Characters forbidden in Windows filenames (also problematic on other
# OSes when files are moved across).
_FORBIDDEN_CHARS = frozenset('\\/:*?"<>|')


def _plural(count: int, singular: str, plural: str) -> str:
    """Return *singular* for a count of 1, otherwise *plural*."""
    return singular if count == 1 else plural


def _make_toolbar_gap(parent: QWidget) -> QWidget:
    """Return an invisible 14 px spacer between toolbar groups."""
    gap = QWidget(parent)
    gap.setFixedWidth(14)
    gap.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
    gap.setStyleSheet("background-color: transparent;")
    return gap


#: File-dialog filter for "+ Add Audio Recording…" single-file mode
#: (mirrors the video filter on _on_add_recording's picker).
_AUDIO_FILE_FILTER = (
    "Audio files (*.mp3 *.flac *.m4a *.aac *.ogg *.opus *.wav *.wma "
    "*.aiff *.ape *.alac);;All files (*)"
)


class AddMediaSourceDialog(QDialog):
    """Ask where a new recording comes from.

    Shared by "+ Add Video Recording…" and "+ Add Audio Recording…".
    Video offers a single file, a rip folder, or a multi-part rip
    (several rip folders merged into one recording); audio offers a
    single file or a folder.  :attr:`result_choice` returns ``"file"``,
    ``"folder"`` or (video only) ``"multipart"`` after ``Accepted`` and
    ``None`` otherwise, mirroring :class:`RipMetadataDialog`'s
    result-accessor style.
    """

    def __init__(self, kind: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._kind = kind
        self._choice: str | None = None
        self.setWindowTitle(self.tr("Add %1 recording").replace("%1", kind))

        layout = QVBoxLayout(self)
        if kind == "video":
            label_text = self.tr(
                "Add a video recording from a single file, a rip folder, "
                "or multiple rip folders.",
            )
        else:
            label_text = self.tr(
                "Add an audio recording from a single file or a folder.",
            )
        layout.addWidget(QLabel(label_text, self))

        self._buttons = QDialogButtonBox(parent=self)
        file_btn = self._buttons.addButton(
            self.tr("Single file\u2026"),
            QDialogButtonBox.ButtonRole.AcceptRole,
        )
        folder_label = (
            self.tr("Rip Folder\u2026") if kind == "video" else self.tr("Folder\u2026")
        )
        folder_btn = self._buttons.addButton(
            folder_label,
            QDialogButtonBox.ButtonRole.AcceptRole,
        )
        multipart_btn = None
        if kind == "video":
            multipart_btn = self._buttons.addButton(
                self.tr("Multi-Part Rip\u2026"),
                QDialogButtonBox.ButtonRole.AcceptRole,
            )
        self._buttons.addButton(QDialogButtonBox.StandardButton.Cancel)
        # One click = one decision: the choice is recorded and the
        # dialog accepted right away, so ``accepted`` needs no wiring.
        file_btn.clicked.connect(
            lambda _checked=False: self._choose("file"),
        )
        folder_btn.clicked.connect(
            lambda _checked=False: self._choose("folder"),
        )
        if multipart_btn is not None:
            multipart_btn.clicked.connect(
                lambda _checked=False: self._choose("multipart"),
            )
        self._buttons.rejected.connect(self.reject)
        layout.addWidget(self._buttons)

    def _choose(self, choice: str) -> None:
        """Record the pick and accept."""
        self._choice = choice
        self.accept()

    @property
    def result_choice(self) -> str | None:
        """``"file"``/``"folder"``/``"multipart"`` after accept; else ``None``."""
        if self.result() != QDialog.DialogCode.Accepted:
            return None
        return self._choice


class ExportPreviewWindow(QMainWindow):
    """Main window for previewing and exporting an export session.

    Parameters
    ----------
    service:
        An initialized :class:`ExportSessionService`.
    parent:
        Parent widget.
    """

    edit_layout_requested = Signal()

    def __init__(
        self,
        service: ExportSessionService,
        parent: QWidget | None = None,
        *,
        initial_path: Path | None = None,
    ) -> None:
        super().__init__(parent)
        self.setMinimumSize(700, 500)
        # Keep the familiar opening size; the minimum above is only the
        # floor for small screens.
        self.resize(900, 650)

        self._service = service
        self._current_path: Path | None = (
            Path(initial_path) if initial_path is not None else None
        )

        # Background probe state — one operation at a time;
        # the toolbar stays locked while a probe is running.
        self._probe_thread: QThread | None = None
        self._probe_worker: ProbeWorker | None = None

        # Rip scan + batch probe state, same single-operation
        # rule: the toolbar stays locked until the flow finishes.
        self._rip_thread: QThread | None = None
        self._rip_worker: RipScanWorker | None = None
        self._batch_thread: QThread | None = None
        self._batch_worker: BatchProbeWorker | None = None
        # Multi-part add state: two files probed as one
        # recording, same single-operation rule as the other threads.
        self._multipart_thread: QThread | None = None
        self._multipart_worker: BatchProbeWorker | None = None
        # Rip accepted by the user, waiting for its single probe to
        # finish (one recording per rip).  ``None`` outside
        # that window.
        self._pending_rip: RipScanResult | None = None
        # Format label + user-typed duration from RipMetadataDialog,
        # stashed together with the pending rip.  The probed
        # duration of the first VOB is a partial chunk and never used.
        self._pending_rip_format: str | None = None
        self._pending_rip_duration: float | None = None
        # Multi-part rip: several rip folders merged into ONE recording.
        self._multipart_rip_thread: QThread | None = None
        self._multipart_rip_worker: BatchProbeWorker | None = None
        self._pending_multipart_rip_results: list[RipScanResult] = []
        self._pending_multipart_rip_format: str | None = None
        self._pending_multipart_rip_duration: float | None = None

        # --- Central widget: toolbar row, table, preview (unchanged layout) ---
        central = QWidget(self)
        layout = QVBoxLayout(central)

        # --- Toolbar ---
        toolbar_container = QWidget(self)
        toolbar = FlowLayout(toolbar_container)

        self._add_video_btn = QPushButton(self.tr("+ Add Video Recording\u2026"))
        self._add_video_btn.clicked.connect(self._on_add_video_recording)
        toolbar.addWidget(self._add_video_btn)
        # Backwards-compatible alias for the original attribute name.
        self._add_btn = self._add_video_btn

        self._add_audio_btn = QPushButton(self.tr("+ Add Audio Recording\u2026"))
        self._add_audio_btn.clicked.connect(self._on_add_audio_recording)
        toolbar.addWidget(self._add_audio_btn)

        toolbar.addWidget(_make_toolbar_gap(toolbar_container))

        self._edit_layout_btn = QPushButton(self.tr("Edit Layout\u2026"))
        self._edit_layout_btn.clicked.connect(self.edit_layout_requested)
        self._edit_layout_btn.clicked.connect(self._on_edit_layout)
        toolbar.addWidget(self._edit_layout_btn)

        self._edit_btn = QPushButton(self.tr("Edit Recording\u2026"))
        self._edit_btn.clicked.connect(self._on_edit_selected)
        self._edit_btn.setEnabled(False)
        toolbar.addWidget(self._edit_btn)

        self._remove_btn = QPushButton(self.tr("Remove Recording"))
        self._remove_btn.clicked.connect(self._on_remove_selected)
        # _on_remove_selected only runs while the table has
        # focus (so Delete/Backspace never fire mid-edit elsewhere), so
        # the button must not steal focus when clicked.
        self._remove_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._remove_btn.setEnabled(False)
        toolbar.addWidget(self._remove_btn)

        toolbar.addWidget(_make_toolbar_gap(toolbar_container))

        # --- Marks group: free-position dividers and chapters ---
        # Unlabelled on purpose: the group reads as just two buttons
        # separated from the neighbours by the invisible toolbar gaps.
        self._add_divider_btn = QPushButton(self.tr("+ Add Divider\u2026"))
        self._add_divider_btn.clicked.connect(self._on_add_divider)
        toolbar.addWidget(self._add_divider_btn)

        self._add_chapter_btn = QPushButton(self.tr("+ Add Chapter\u2026"))
        self._add_chapter_btn.clicked.connect(self._on_add_chapter)
        toolbar.addWidget(self._add_chapter_btn)

        toolbar.addWidget(_make_toolbar_gap(toolbar_container))

        self._move_up_btn = QPushButton(self.tr("Move Up"))
        self._move_up_btn.clicked.connect(lambda: self._move_selected_mark(-1))
        self._move_up_btn.setEnabled(False)
        toolbar.addWidget(self._move_up_btn)

        self._move_down_btn = QPushButton(self.tr("Move Down"))
        self._move_down_btn.clicked.connect(lambda: self._move_selected_mark(1))
        self._move_down_btn.setEnabled(False)
        toolbar.addWidget(self._move_down_btn)

        toolbar.addWidget(_make_toolbar_gap(toolbar_container))

        # Manual screenshot attachment; selection-driven like
        # Edit/Remove.
        self._screenshots_btn = QPushButton(self.tr("Screenshots\u2026"))
        self._screenshots_btn.clicked.connect(self._on_manage_screenshots)
        self._screenshots_btn.setEnabled(False)
        toolbar.addWidget(self._screenshots_btn)

        toolbar.addWidget(_make_toolbar_gap(toolbar_container))

        self._export_pdf_btn = QPushButton(self.tr("Export PDF\u2026"))
        self._export_pdf_btn.clicked.connect(self._on_export_pdf)
        toolbar.addWidget(self._export_pdf_btn)

        self._export_xlsx_btn = QPushButton(self.tr("Export XLSX\u2026"))
        self._export_xlsx_btn.clicked.connect(self._on_export_xlsx)
        toolbar.addWidget(self._export_xlsx_btn)

        self._export_docx_btn = QPushButton(self.tr("Export DOCX\u2026"))
        self._export_docx_btn.clicked.connect(self._on_export_docx)
        toolbar.addWidget(self._export_docx_btn)

        toolbar.addWidget(_make_toolbar_gap(toolbar_container))

        self._close_btn = QPushButton(self.tr("Close"))
        self._close_btn.clicked.connect(self.close)
        toolbar.addWidget(self._close_btn)

        self._busy_label = QLabel("")
        self._busy_label.hide()
        toolbar.addWidget(self._busy_label)

        layout.addWidget(toolbar_container)
        self._toolbar = toolbar_container

        # --- Recordings table ---
        self._table_model = RecordingTableModel(self)
        self._table_model.set_mark_reorder_handler(self._handle_mark_reorder)
        self._table_model.drop_completed.connect(self._refresh)
        self._table = QTableView(self)
        self._table.setModel(self._table_model)
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._table.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self._table.setDefaultDropAction(Qt.DropAction.MoveAction)
        self._table.setDragEnabled(True)
        self._table.setAcceptDrops(True)
        self._table.setDropIndicatorShown(True)
        self._table.verticalHeader().setVisible(False)
        self._table.horizontalHeader().setStretchLastSection(True)
        self._table.setMaximumHeight(200)
        self._table.selectionModel().selectionChanged.connect(
            self._on_selection_changed,
        )
        self._table.doubleClicked.connect(self._on_row_double_clicked)
        layout.addWidget(self._table)

        # Delete/Backspace remove the selected rows. Bind them to the
        # table with WidgetWithChildrenShortcut so they only fire while
        # the table (or a child of it) has focus — text fields elsewhere
        # keep their own Delete/Backspace and undo/cut handling.
        self._delete_shortcut = QShortcut(
            QKeySequence.StandardKey.Delete, self._table,
        )
        self._delete_shortcut.setContext(
            Qt.ShortcutContext.WidgetWithChildrenShortcut
        )
        self._delete_shortcut.activated.connect(self._on_remove_selected)
        self._backspace_shortcut = QShortcut(
            QKeySequence(Qt.Key.Key_Backspace), self._table,
        )
        self._backspace_shortcut.setContext(
            Qt.ShortcutContext.WidgetWithChildrenShortcut
        )
        self._backspace_shortcut.activated.connect(self._on_remove_selected)

        # --- Preview area ---
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self._preview_widget = PreviewWidget()
        scroll.setWidget(self._preview_widget)
        layout.addWidget(scroll, 1)

        self.setCentralWidget(central)

        self._build_menus()
        self._install_shortcuts()

        # Initial refresh (also sets the window title)
        self._refresh()

    # -- Menus --------------------------------------------------------------

    def _build_menus(self) -> None:
        file_menu = self.menuBar().addMenu(self.tr("File"))
        file_menu.addAction(
            self._action(self.tr("New"), self._on_new, QKeySequence.StandardKey.New),
        )
        file_menu.addAction(
            self._action(self.tr("Open\u2026"), self._on_open, QKeySequence.StandardKey.Open),
        )
        self._recent_menu = file_menu.addMenu(self.tr("Open Recent"))
        self._recent_menu.setObjectName("openRecentMenu")
        # Rebuild lazily so the list is always current without every
        # save/open path having to remember to repopulate it.
        self._recent_menu.aboutToShow.connect(self._populate_recent_menu)
        self._populate_recent_menu()
        file_menu.addAction(
            self._action(self.tr("Save"), self._on_save, QKeySequence.StandardKey.Save),
        )
        file_menu.addAction(
            self._action(
                self.tr("Save As\u2026"), self._on_save_as, QKeySequence.StandardKey.SaveAs,
            ),
        )
        file_menu.addSeparator()
        settings_action = self._action(self.tr("Settings\u2026"), self._on_settings)
        settings_action.setObjectName("settingsAction")
        # Keep Settings in the File menu on macOS.  With the default
        # heuristic role Qt relocates any "Settings…"/"Preferences"
        # action into the application menu, where it disappeared from
        # File; NoRole pins it to the menu we built.
        settings_action.setMenuRole(QAction.MenuRole.NoRole)
        file_menu.addAction(settings_action)
        file_menu.addAction(
            self._action(self.tr("Exit"), self.close, QKeySequence.StandardKey.Quit),
        )

        help_menu = self.menuBar().addMenu(self.tr("Help"))
        help_menu.addAction(self._action(self.tr("About"), self._on_about))
        help_menu.addAction(
            self._action(
                self.tr("Generate Debug Report"), self._on_generate_debug_report,
            ),
        )

    def _action(self, text: str, slot, shortcut=None) -> QAction:
        action = QAction(text, self)
        action.triggered.connect(slot)
        if shortcut is not None:
            action.setShortcut(shortcut)
        return action

    # -- Keyboard shortcuts -------------------------------------------------

    def _install_shortcuts(self) -> None:
        """Register the window-level keyboard shortcuts.

        Strings (not StandardKey enums) are used so Qt maps Ctrl to Cmd
        on macOS automatically.  Everything lives on ``self`` with the
        default WindowShortcut context except the table's Delete /
        Backspace, which are scoped to the table so text editors keep
        their own key handling (undo, cut, Backspace).
        """
        self._shortcuts: dict[str, QShortcut] = {}

        bindings = [
            ("settings", "Ctrl+,", self._on_settings),
            ("add_video", "Ctrl+Shift+V", self._on_add_video_recording),
            ("add_audio", "Ctrl+Shift+A", self._on_add_audio_recording),
            ("add_divider", "Ctrl+Shift+D", self._on_add_divider),
            ("add_chapter", "Ctrl+Shift+H", self._on_add_chapter),
            ("move_up", "Alt+Up", lambda: self._move_selected_mark(-1)),
            ("move_down", "Alt+Down", lambda: self._move_selected_mark(1)),
            ("theme_white", "Ctrl+1", lambda: self._on_theme_shortcut("white")),
            ("theme_modern", "Ctrl+2", lambda: self._on_theme_shortcut("modern")),
            ("theme_dark", "Ctrl+3", lambda: self._on_theme_shortcut("dark")),
        ]
        for name, key, slot in bindings:
            shortcut = QShortcut(QKeySequence(key), self)
            shortcut.activated.connect(slot)
            self._shortcuts[name] = shortcut

    def _on_theme_shortcut(self, theme: str) -> None:
        """Apply and persist a theme chosen by Ctrl+1/2/3.

        Settings are re-read first so an unrelated field is never
        clobbered by the shortcut.
        """
        settings = load_settings()
        settings.theme = theme
        save_settings(settings)
        apply_theme(QApplication.instance(), theme)

    # -- Recent sessions ----------------------------------------------------

    def _populate_recent_menu(self) -> None:
        """Rebuild File ▸ Open Recent from the persisted recents list."""
        menu = self._recent_menu
        menu.clear()
        try:
            # Cap defensively: RecentSessions already trims to its own
            # MAX_ENTRIES, but a hand-edited file could exceed it.
            entries = RecentSessions().list()[:10]
        except RecentSessionsError:
            entries = []

        if not entries:
            placeholder = menu.addAction(
                self.tr("No recent sessions")
            )
            placeholder.setEnabled(False)
            return

        for entry in entries:
            action = menu.addAction(entry.display_name)
            # The display name alone is ambiguous; the tooltip carries
            # the full path so the user can tell same-named sessions apart.
            action.setToolTip(entry.path)
            action.setStatusTip(entry.path)
            action.triggered.connect(
                lambda _checked=False, path=entry.path: self._on_open_recent(path),
            )

        menu.addSeparator()
        clear_action = menu.addAction(self.tr("Clear Recent List"))
        clear_action.setObjectName("clearRecentListAction")
        clear_action.triggered.connect(self._on_clear_recent)

    def _on_open_recent(self, path: str) -> None:
        """Open a session picked from File ▸ Open Recent."""
        if not self._confirm_discard():
            return
        self._open_session_path(path)
        self._populate_recent_menu()

    def _on_clear_recent(self) -> None:
        """Forget every recent session (the files themselves are kept)."""
        try:
            RecentSessions().clear()
        except RecentSessionsError as exc:
            QMessageBox.warning(self, self.tr("Clear Recent List"), str(exc))
            return
        self._populate_recent_menu()

    # -- Title / dirty state ------------------------------------------------

    def _update_title(self) -> None:
        name = self._service.display_name or self.tr("Untitled")
        title = f"{name} \u2014 {self.tr('Bootleg Catalog Manager')}"
        if self._service.is_dirty():
            title += " *"
        self.setWindowTitle(title)

    def _confirm_discard(self) -> bool:
        """Three-button Save/Discard/Cancel prompt; ``True`` means proceed.

        Non-dirty sessions proceed without a prompt.  On Save the session
        is saved first; if that save did not actually happen (dialog
        cancelled or an error) the answer is ``False``.
        """
        if not self._service.is_dirty():
            return True
        result = QMessageBox.question(
            self,
            self.tr("Unsaved Changes"),
            self.tr("This session has unsaved changes. Save before continuing?"),
            QMessageBox.StandardButton.Save
            | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel,
        )
        if result == QMessageBox.StandardButton.Save:
            self._on_save()
            return not self._service.is_dirty()
        return result == QMessageBox.StandardButton.Discard

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._background_running():
            QMessageBox.information(
                self,
                self.tr("Please Wait"),
                self.tr("An operation is still running. "
                "Wait for it to finish before closing."),
            )
            event.ignore()
            return
        if self._confirm_discard():
            event.accept()
        else:
            event.ignore()

    def _background_running(self) -> bool:
        """True while any background worker thread is still running."""
        for thread in (
            self._probe_thread,
            self._rip_thread,
            self._batch_thread,
            self._multipart_thread,
            self._multipart_rip_thread,
        ):
            if thread is not None and thread.isRunning():
                return True
        return False

    # -- Session file operations -------------------------------------------

    def _manual_screenshot_paths(self) -> set[str]:
        """Union of manual screenshot paths across all recordings."""
        paths: set[str] = set()
        for rec in self._service.session.recordings:
            paths.update(rec.manual_paths)
        return paths

    def _all_screenshot_paths(self) -> set[str]:
        """Union of every screenshot path (manual and auto) across recordings.

        Passed as ``embed_paths`` when the user opts to embed all
        screenshots, making the ``.bootleg`` self-contained.
        """
        paths: set[str] = set()
        for rec in self._service.session.recordings:
            paths.update(rec.screenshot_paths)
        return paths

    def _on_save(self) -> None:
        """Save to the current path, falling through to Save As if none."""
        if self._current_path is None:
            self._on_save_as()
            return
        try:
            self._service.save(
                self._current_path,
                embed_paths=self._manual_screenshot_paths(),
            )
        except SessionStoreError as exc:
            QMessageBox.warning(self, self.tr("Save Error"), str(exc))
            return
        self._update_title()
        RecentSessions().add(self._service.display_name, self._current_path)
        self._populate_recent_menu()

    def _on_save_as(self) -> None:
        """Prompt for a destination and save the session there."""
        default_name = self._suggested_session_filename()
        start_dir = last_dir(SAVE_SESSION)
        initial = str(Path(start_dir) / default_name) if start_dir else default_name
        path, _ = QFileDialog.getSaveFileName(
            self,
            self.tr("Save Session As"),
            initial,
            self.tr("Bootleg sessions (*.bootleg)"),
        )
        if not path:
            return  # cancelled — _current_path unchanged
        remember_dir(SAVE_SESSION, path)
        if not path.endswith(".bootleg"):
            path += ".bootleg"

        if not self._service.display_name:
            # A display name is required for an unnamed session; an empty
            # or cancelled result aborts the save.  Named sessions are
            # never prompted here — renaming belongs to an explicit
            # Rename action.
            name, ok = QInputDialog.getText(
                self, "Session Name", "Display name:", text=Path(path).stem,
            )
            if not ok or not name.strip():
                return
            self._service.set_display_name(name.strip())
            self._update_title()

        # Ask whether to embed every screenshot (self-contained file) or
        # keep the current behaviour (embed only manual attachments and
        # reference the auto sidecars by path).
        embed_reply = QMessageBox.question(
            self,
            self.tr("Embed Screenshots"),
            self.tr("Embed all screenshots in the session file?\n\n"
            "Embedding makes the .bootleg self-contained, but the file "
            "can grow significantly if the session has many "
            "screenshots.\n\n"
            "If you choose No, screenshots are referenced by their "
            "current paths. They will be lost if the original files "
            "move or if the application cache is cleared."),
            QMessageBox.StandardButton.Yes
            | QMessageBox.StandardButton.No
            | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Yes,
        )
        if embed_reply == QMessageBox.StandardButton.Cancel:
            return  # cancelled — no file written, _current_path unchanged
        if embed_reply == QMessageBox.StandardButton.Yes:
            embed_paths = self._all_screenshot_paths()
        else:
            # No: keep the existing behaviour — embed only the manually
            # attached screenshots, reference the auto sidecars.
            embed_paths = self._manual_screenshot_paths()

        try:
            self._service.save(path, embed_paths=embed_paths)
        except SessionStoreError as exc:
            QMessageBox.warning(self, self.tr("Save Error"), str(exc))
            return  # _current_path unchanged
        self._current_path = Path(path)
        self._update_title()
        RecentSessions().add(self._service.display_name, self._current_path)
        self._populate_recent_menu()

    def _on_open(self) -> None:
        """Open an existing .bootleg session file."""
        if not self._confirm_discard():
            return
        path, _ = QFileDialog.getOpenFileName(
            self, self.tr("Open Session"), last_dir(OPEN_SESSION),
            self.tr("Bootleg sessions (*.bootleg)"),
        )
        if not path:
            return
        remember_dir(OPEN_SESSION, path)
        self._open_session_path(path)

    def _open_session_path(self, path: str | Path) -> bool:
        """Load *path* as the current session; ``True`` on success.

        Shared by File ▸ Open and File ▸ Open Recent.  Errors are
        reported but never raised.
        """
        try:
            self._service.load(str(path))
        except (SessionStoreError, ExportSessionServiceError) as exc:
            QMessageBox.warning(self, self.tr("Open Error"), str(exc))
            return False
        self._current_path = Path(path)
        self._refresh()
        RecentSessions().add(self._service.display_name, self._current_path)
        return True

    def _on_new(self) -> None:
        """Replace the session with a blank one (fresh default layout)."""
        if not self._confirm_discard():
            return
        self._service.clear()
        self._service.set_layout(default_layout())
        self._service.set_display_name("")
        self._current_path = None
        self._service.mark_clean()
        self._refresh()

    def _on_about(self) -> None:
        AboutDialog(self).exec()

    def _on_generate_debug_report(self) -> None:
        """Write a JSON support report for the current session (Help menu).

        Mirrors the export flows: file dialog first, then build and
        write inside one try so no exception escapes the slot; failures
        are logged and shown.  The report itself is pure data (see
        :func:`build_debug_report`); the real settings path is only
        looked up here, never in tests.
        """
        default_name = "bootleg-debug-report.json"
        start_dir = last_dir(DEBUG_REPORT)
        initial = str(Path(start_dir) / default_name) if start_dir else default_name
        path, _ = QFileDialog.getSaveFileName(
            self,
            self.tr("Generate Debug Report"),
            initial,
            self.tr("JSON (*.json)"),
        )
        if not path:
            return
        remember_dir(DEBUG_REPORT, path)
        if not path.lower().endswith(".json"):
            path += ".json"
        try:
            report = build_debug_report(
                version=__version__,
                settings=load_settings(),
                layout=self._service.layout,
                recordings=self._service.session.recordings,
                settings_path=app_data_dir() / SETTINGS_FILE,
                session_path=self._current_path,
            )
            Path(path).write_text(report, encoding="utf-8")
        except Exception as exc:
            get_logger().warning("Debug report failed: %s", exc)
            QMessageBox.warning(self, self.tr("Debug Report Error"), str(exc))
            return
        QMessageBox.information(
            self,
            self.tr("Debug Report"),
            self.tr("Wrote to:\n%1").replace("%1", path),
        )

    def _on_settings(self) -> None:
        """Open the Settings dialog; save on accept (no restart needed).

        The running service keeps its current ffprobe_path — only new
        probes pick up a changed value.  A changed theme is applied
        immediately.
        """
        settings = load_settings()
        dialog = SettingsDialog(settings, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            save_settings(dialog.settings)
            apply_theme(QApplication.instance(), dialog.settings.theme)

    @staticmethod
    def _sanitize_display_name(name: str) -> str:
        """Inline copy of the old MainWindow filename-sanitising rules."""
        stem = Path(name).stem  # drop extension
        cleaned = "".join("_" if c in _FORBIDDEN_CHARS else c for c in stem)
        cleaned = cleaned.strip(". ")
        return cleaned

    def _suggested_session_filename(self) -> str:
        """Default ``.bootleg`` filename derived from the display name."""
        raw = self._sanitize_display_name(self._service.display_name or "session")
        return str(Path(raw or "session").with_suffix(".bootleg"))

    # -- Refresh -----------------------------------------------------------

    def _refresh(self) -> None:
        """Rebuild the table and preview from the current session state."""
        self._refresh_table()
        self._refresh_preview()
        self._update_title()

    def _handle_mark_reorder(
        self,
        mark: SessionMark,
        before_recording: int,
        before_mark: SessionMark | None,
        after_mark: SessionMark | None,
    ) -> bool:
        """Apply a drag-and-drop mark reorder through the service."""
        self._service.reorder_mark(
            mark,
            before_recording,
            before_mark=before_mark,
            after_mark=after_mark,
        )
        return True

    def _refresh_table(self) -> None:
        """Reload the table model from the session state."""
        self._table_model.set_session(self._service.session)
        recordings = list(self._service.session.recordings)
        marks = list(self._service.session.marks)
        self._table_model.set_content(recordings, marks)
        self._table.resizeColumnsToContents()
        self._sync_action_buttons()

    def _refresh_preview(self) -> None:
        """Rebuild the preview widget from the current document."""
        try:
            document = self._service.build_document()
            self._preview_widget.set_document(document)
        except Exception:
            # Errors from the session service should not crash the preview
            pass

    def _on_selection_changed(self, _selected, _deselected) -> None:
        """Keep the Edit/Remove toolbar buttons in sync with the selection."""
        self._sync_action_buttons()

    def _sync_action_buttons(self) -> None:
        selection = self._table.selectionModel()
        rows = (
            sorted(index.row() for index in selection.selectedRows())
            if selection is not None
            else []
        )
        rec_count = len(self._selected_recordings())
        mark_rows = [
            row for row in rows
            if self._table_model.mark_index_at(row) is not None
        ]
        single_mark = (
            self._table_model.mark_index_at(rows[0])
            if len(rows) == 1
            else None
        )
        # A single recording selection can move too: up needs a previous
        # neighbour, down needs a following one.
        single_recording_index = None
        if len(rows) == 1 and single_mark is None:
            rec = self._table_model.recording_at(rows[0])
            if rec is not None:
                recordings = self._service.session.recordings
                for idx, candidate in enumerate(recordings):
                    if candidate.source_path == rec.source_path:
                        single_recording_index = idx
                        break
        recording_count = self._service.session.recording_count
        if single_mark is not None:
            move_up = True
            move_down = True
        elif single_recording_index is not None:
            move_up = single_recording_index > 0
            move_down = single_recording_index < recording_count - 1
        else:
            move_up = False
            move_down = False
        self._edit_btn.setEnabled(
            (rec_count == 1 and not mark_rows) or single_mark is not None
        )
        self._remove_btn.setEnabled(rec_count >= 1 or bool(mark_rows))
        # Screenshots apply only to a recording, never to a divider mark.
        self._screenshots_btn.setEnabled(rec_count == 1 and not mark_rows)
        self._move_up_btn.setEnabled(move_up)
        self._move_down_btn.setEnabled(move_down)

    def _selected_recording(self) -> ExportRecording | None:
        selection = self._table.selectionModel()
        if selection is None:
            return None
        rows = selection.selectedRows()
        if not rows:
            return None
        return self._table_model.recording_at(rows[0].row())

    def _selected_recordings(self) -> list[ExportRecording]:
        """Return the selected recordings in display order (row 0 first)."""
        selection = self._table.selectionModel()
        if selection is None:
            return []
        rows = sorted(index.row() for index in selection.selectedRows())
        recordings: list[ExportRecording] = []
        for row in rows:
            rec = self._table_model.recording_at(row)
            if rec is not None:
                recordings.append(rec)
        return recordings

    def _selected_mark_index(self) -> int | None:
        """Return the mark index when exactly one mark row is selected."""
        selection = self._table.selectionModel()
        if selection is None:
            return None
        rows = sorted(index.row() for index in selection.selectedRows())
        if len(rows) != 1:
            return None
        return self._table_model.mark_index_at(rows[0])

    def _mark_insert_position(self) -> int:
        """Where a new mark goes: selection, else the visible recording, else end."""
        session = self._service.session
        recordings = session.recordings
        position = len(recordings)
        selection = self._table.selectionModel()
        rows = (
            sorted(index.row() for index in selection.selectedRows())
            if selection is not None
            else []
        )
        if rows:
            row = rows[0]
            mark_index = self._table_model.mark_index_at(row)
            if mark_index is not None:
                position = session.marks[mark_index].before_recording
            else:
                rec = self._table_model.recording_at(row)
                if rec is not None:
                    for idx, candidate in enumerate(recordings):
                        if candidate.source_path == rec.source_path:
                            position = idx
                            break
        else:
            visible_idx = self._preview_widget.current_recording_index()
            if visible_idx is not None:
                position = max(0, min(visible_idx, len(recordings)))
        return position

    def _add_mark_with_prompt(self, kind: str, title: str, prompt: str) -> None:
        """Prompt for *kind* mark text and append it at the mark position."""
        position = self._mark_insert_position()
        text, ok = QInputDialog.getText(self, self.tr(title), self.tr(prompt))
        if not ok or not text.strip():
            return
        self._service.add_mark(
            SessionMark(kind=kind, text=text.strip(), before_recording=position)
        )
        self._refresh()

    def _on_add_divider(self) -> None:
        """Add a free-position divider mark at the selected boundary."""
        self._add_mark_with_prompt("divider", "Add Divider", "Divider text:")

    def _on_add_chapter(self) -> None:
        """Add a free-position chapter mark at the selected boundary."""
        self._add_mark_with_prompt("chapter", "Add Chapter", "Chapter title:")

    def _edit_mark(self, mark_index: int) -> None:
        marks = self._service.session.marks
        if not 0 <= mark_index < len(marks):
            return
        text, ok = QInputDialog.getText(
            self,
            self.tr("Edit Divider"),
            self.tr("Divider text:"),
            text=marks[mark_index].text,
        )
        if not ok:
            return
        self._service.update_mark(mark_index, text=text)
        self._refresh()

    def _move_selected_mark(self, delta: int) -> None:
        mark_index = self._selected_mark_index()
        if mark_index is not None:
            session = self._service.session
            mark = session.marks[mark_index]
            target = mark.before_recording + delta
            if target < 0 or target > session.recording_count:
                return
            self._service.move_mark_to_position(mark_index, target)
            self._refresh()
            return
        self._move_selected_recording(delta)

    def _selected_recording_index(self) -> int | None:
        """Index (in session.recordings) of the single selected recording."""
        rec = self._selected_recording()
        if rec is None:
            return None
        for idx, candidate in enumerate(self._service.session.recordings):
            if candidate.source_path == rec.source_path:
                return idx
        return None

    def _move_selected_recording(self, delta: int) -> None:
        """Swap the selected recording with its neighbour, then refresh.

        Marks keep their ``before_recording`` indices.  The moved
        recording stays selected after the table reloads.
        """
        index = self._selected_recording_index()
        if index is None:
            return
        target = index + delta
        if target < 0 or target >= self._service.session.recording_count:
            return
        moved = self._service.move_recording(index, delta)
        self._refresh()
        self._select_recording_by_path(moved.source_path)

    def _select_recording_by_path(self, source_path: str) -> None:
        """Select the recording row matching *source_path*, if present."""
        for row in range(self._table_model.rowCount()):
            rec = self._table_model.recording_at(row)
            if rec is not None and rec.source_path == source_path:
                self._table.selectRow(row)
                return

    def _on_edit_selected(self) -> None:
        mark_index = self._selected_mark_index()
        if mark_index is not None:
            self._edit_mark(mark_index)
            return
        rec = self._selected_recording()
        if rec is not None:
            self._on_edit_recording(rec.source_path)

    def _on_remove_selected(self) -> None:
        """Confirm once, then remove every selected recording.

        Runs only while the table has focus so the Delete/Backspace
        shortcuts cannot fire while the user is editing text elsewhere.
        """
        if not self._table.hasFocus():
            return
        recordings = self._selected_recordings()
        selection = self._table.selectionModel()
        selected_rows = (
            sorted(index.row() for index in selection.selectedRows())
            if selection is not None
            else []
        )
        mark_indices = [
            mark_index
            for row in selected_rows
            if (mark_index := self._table_model.mark_index_at(row)) is not None
        ]
        if not recordings and not mark_indices:
            return
        total = len(recordings) + len(mark_indices)
        if total == 1:
            text = (
                self.tr("Remove this divider?")
                if mark_indices
                else self.tr("Remove this recording?")
            )
        elif mark_indices and not recordings:
            text = self.tr("Remove %1 dividers?").replace("%1", str(total))
        elif not mark_indices:
            text = self.tr("Remove %1 recordings?").replace(
                "%1", str(total),
            )
        else:
            text = self.tr("Remove %1 items?").replace("%1", str(total))
        reply = QMessageBox.question(
            self,
            self.tr("Remove Recording"),
            text,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        for rec in recordings:
            try:
                self._service.remove_recording(rec.source_path)
            except Exception:
                pass
        for mark_index in sorted(mark_indices, reverse=True):
            try:
                self._service.remove_mark(mark_index)
            except Exception:
                pass
        self._refresh()

    def _on_manage_screenshots(self) -> None:
        """Open the Screenshot Manager for the selected recording.

        On Accepted the dialog's results replace the recording via
        ``service.update_recording`` and the table is refreshed so the
        model picks up the replaced object.
        """
        rec = self._selected_recording()
        if rec is None:
            return
        dialog = ScreenshotManagerDialog(rec, parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        updated = replace(
            rec,
            screenshot_paths=dialog.result_screenshot_paths,
            manual_paths=dialog.result_manual_paths,
            screenshot_split=dialog.result_screenshot_split,
        )
        self._service.update_recording(rec.source_path, updated)
        self._refresh()

    def _on_row_double_clicked(self, index: QModelIndex) -> None:
        mark_index = self._table_model.mark_index_at(index.row())
        if mark_index is not None:
            self._edit_mark(mark_index)
            return
        rec = self._table_model.recording_at(index.row())
        if rec is not None:
            self._on_edit_recording(rec.source_path)

    # -- Add Recording flow ------------------------------------------------

    def _on_add_recording(self) -> None:
        """Open the multi-file picker and route files to a probe flow.

        One file follows the original single-probe path; two or more
        files open the part-order dialog then probe them as one
        recording.  The picker order is the initial part order.
        """
        paths, _ = QFileDialog.getOpenFileNames(
            self,
            self.tr("Select Media File"),
            last_dir(ADD_VIDEO),
            VIDEO_FILE_FILTER,
        )
        if not paths:
            return
        remember_dir(ADD_VIDEO, paths[0])
        if len(paths) == 1:
            self._start_background_probe(paths[0])
            return
        self._start_multipart_add(paths)

    # -- Add Video / Audio routing ------------------------------------------

    def _on_add_video_recording(self) -> None:
        """File or folder?  Route to the existing video flows unchanged."""
        choice = self._ask_media_source("video")
        if choice == "file":
            self._on_add_recording()
        elif choice == "folder":
            self._on_add_from_folder()
        elif choice == "multipart":
            self._on_add_multipart_rip()

    def _on_add_audio_recording(self) -> None:
        """File or folder?  Probe audio, then run the shared add dialog.

        The probe runs synchronously — one pass per track at most — and
        failures (missing path, no audio files) surface as a warning
        instead of escaping the Qt slot.
        """
        choice = self._ask_media_source("audio")
        if choice == "file":
            path, _ = QFileDialog.getOpenFileName(
                self,
                self.tr("Select Audio File"),
                last_dir(ADD_AUDIO),
                _AUDIO_FILE_FILTER,
            )
        elif choice == "folder":
            path = QFileDialog.getExistingDirectory(
                self,
                self.tr("Select Album Folder"),
                last_dir(ADD_AUDIO),
            )
        else:
            return  # cancelled: result_choice is None
        if not path:
            return
        remember_dir(ADD_AUDIO, path, is_dir=(choice == "folder"))
        try:
            recording = self._service.probe_audio_recording_from_path(path)
        except ExportSessionServiceError as exc:
            QMessageBox.warning(self, self.tr("Audio Probe Error"), str(exc))
            return
        self._show_add_dialog(recording)

    def _ask_media_source(self, kind: str) -> str | None:
        """Open the file-or-folder chooser for *kind*; ``None`` on cancel."""
        dialog = AddMediaSourceDialog(kind, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        return dialog.result_choice

    def _start_background_probe(self, path: str) -> None:
        """Probe *path* on a worker thread; results arrive via slots.

        The worker does not own the thread: ``started`` runs it,
        ``finished``/``failed`` quit it, and the thread's ``finished``
        signal releases both objects.
        """
        self._set_busy("Probing\u2026")
        thread = QThread(self)
        worker = ProbeWorker(self._service, path)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.finished.connect(self._on_probe_finished)
        worker.failed.connect(self._on_probe_failed)
        worker.finished.connect(thread.quit)
        worker.failed.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        worker.failed.connect(worker.deleteLater)
        thread.finished.connect(self._on_probe_thread_finished)
        thread.finished.connect(thread.deleteLater)
        self._probe_thread = thread
        self._probe_worker = worker
        thread.start()

    def _on_probe_finished(self, recording: ExportRecording) -> None:
        """Probe succeeded: run the add dialog on the main thread."""
        self._set_busy(None)
        self._show_add_dialog(recording)

    def _show_add_dialog(self, recording: ExportRecording) -> None:
        """Open AddRecordingDialog for an already-probed recording.

        Accepted → commit through the service (dirty flag set); rejected
        → the recording is NOT added.  Either way the preview refreshes.
        """
        settings = load_settings()
        dialog = AddRecordingDialog(recording, settings, parent=self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            # Route through the service so the dirty flag is set.
            try:
                self._service.add_recording(dialog.result_recording)
            except ExportSessionError:
                # Duplicate source_path: the session is unchanged; do not
                # let the error escape the Qt slot.
                QMessageBox.information(
                    self,
                    self.tr("Already in Session"),
                    self.tr("This file is already in the session."),
                )
        # If rejected, the recording is NOT added.
        self._refresh()

    def _on_probe_failed(self, message: str) -> None:
        """Probe failed: unlock the UI and show the error."""
        self._set_busy(None)
        QMessageBox.warning(self, self.tr("Probe Error"), message)

    def _on_probe_thread_finished(self) -> None:
        """Release the worker/thread references once the thread stopped."""
        self._probe_thread = None
        self._probe_worker = None

    # -- Multi-part add flow ------------------------------------------------

    def _start_multipart_add(self, paths: list[str]) -> None:
        """Ask for the part order, then probe every file in that order.

        The chosen order decides which file becomes part 1 (and thus the
        recording's ``source_path``): the worker probes the list as
        given, so reordering here is what makes the first probed part
        the user's first part.
        """
        dialog = PartOrderDialog(paths, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        ordered = dialog.ordered_paths
        if not ordered or len(ordered) < 2:
            return  # defensive: OK is disabled below two items
        self._set_busy(f"Probing 0 / {len(ordered)}\u2026")
        thread = QThread(self)
        worker = BatchProbeWorker(self._service, ordered)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._on_multipart_progress)
        worker.finished.connect(self._on_multipart_finished)
        worker.failed.connect(self._on_multipart_failed)
        worker.finished.connect(thread.quit)
        worker.failed.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        worker.failed.connect(worker.deleteLater)
        thread.finished.connect(self._on_multipart_thread_finished)
        thread.finished.connect(thread.deleteLater)
        self._multipart_thread = thread
        self._multipart_worker = worker
        thread.start()

    def _on_multipart_progress(self, current: int, total: int) -> None:
        """Update the busy indicator with the multi-file probe progress."""
        self._busy_label.setText(f"Probing {current} / {total}\u2026")

    def _on_multipart_finished(self, probeds: list, failed_paths: list) -> None:
        """Build the N-part recording from the probed files.

        ``probeds``: list of ExportRecording, in the user's part order;
        ``failed_paths``: list[str].  Any probe failure aborts before
        the session is touched.  Exactly two parts keep the divergence
        dialog; three or more skip it and use part 1's values.
        """
        # From here on the flow is modal dialogs, not background work.
        self._set_busy(None)
        if failed_paths or len(probeds) < 2:
            QMessageBox.warning(
                self,
                self.tr("Probe Error"),
                self.tr("One or both files could not be probed. "
                "Add them individually to see the specific error."),
            )
            return

        aggregate = None
        if len(probeds) == 2:
            aggregate = aggregate_parts(probeds)
            if aggregate.divergent:
                dialog = DivergenceResolutionDialog(
                    aggregate.parts[0],
                    aggregate.parts[1],
                    aggregate.divergent,
                    self,
                )
                if dialog.exec() != QDialog.DialogCode.Accepted:
                    return
                aggregate = apply_resolutions(aggregate, dialog.resolutions)

        first = probeds[0]
        sizes = [rec.file_size for rec in probeds if rec.file_size is not None]
        durations = [rec.duration for rec in probeds if rec.duration is not None]
        extensions = {rec.extension for rec in probeds}
        recording = ExportRecording(
            source_path=first.source_path,
            extension=(
                first.extension if len(extensions) == 1 else "multi-part"
            ),
            file_size=sum(sizes) if sizes else None,
            duration=sum(durations) if durations else None,
            container_format=first.container_format,
            video_codec=(
                aggregate.video_codec if aggregate else first.video_codec
            ),
            video_width=(
                aggregate.video_width if aggregate else first.video_width
            ),
            video_height=(
                aggregate.video_height if aggregate else first.video_height
            ),
            frame_rate=first.frame_rate,
            pixel_format=first.pixel_format,
            audio_codec=(
                aggregate.audio_codec if aggregate else first.audio_codec
            ),
            audio_channels=first.audio_channels,
            audio_sample_rate=first.audio_sample_rate,
            audio_bitrate=first.audio_bitrate,
            parts=tuple(rec.source_path for rec in probeds),
        )
        settings = load_settings()
        dialog = AddRecordingDialog(recording, settings, parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            self._service.add_recording(dialog.result_recording)
        except ExportSessionError:
            QMessageBox.information(
                self,
                self.tr("Already in Session"),
                self.tr("This recording is already in the session."),
            )
            return
        self._refresh()

    def _on_multipart_failed(self, message: str) -> None:
        """Catastrophic multipart probe failure: unlock and show the error."""
        self._set_busy(None)
        QMessageBox.warning(self, self.tr("Probe Error"), message)

    def _on_multipart_thread_finished(self) -> None:
        """Release the multipart probe thread/worker references once stopped."""
        self._multipart_thread = None
        self._multipart_worker = None

    def _set_busy(self, message: str | None) -> None:
        """Show *message* in the busy indicator and lock the toolbar.

        ``None`` hides the indicator and unlocks the toolbar.
        """
        if message is None:
            self._busy_label.setText("")
            self._busy_label.hide()
            self._toolbar.setEnabled(True)
        else:
            self._busy_label.setText(message)
            self._busy_label.show()
            self._toolbar.setEnabled(False)

    # -- Multi-part rip flow -----------------------------------------------

    def _on_add_multipart_rip(self) -> None:
        """Pick N rip folders sequentially and add them as ONE recording."""
        first_folder = QFileDialog.getExistingDirectory(
            self,
            self.tr("Select the first rip folder"),
            last_dir(ADD_VIDEO),
        )
        if not first_folder:
            return
        remember_dir(ADD_VIDEO, first_folder, is_dir=True)
        first = self._scan_multipart_rip_folder(first_folder)
        if first is None:
            return
        results = [first]
        seen = {self._rip_folder_key(first.folder_path)}
        while True:
            reply = QMessageBox.question(
                self,
                self.tr("Multi-Part Rip"),
                self.tr("Add another part?"),
                QMessageBox.StandardButton.Yes
                | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.Yes,
            )
            if reply != QMessageBox.StandardButton.Yes:
                break
            folder = QFileDialog.getExistingDirectory(
                self,
                self.tr("Select another rip folder"),
                last_dir(ADD_VIDEO),
            )
            if not folder:
                return
            remember_dir(ADD_VIDEO, folder, is_dir=True)
            result = self._scan_multipart_rip_folder(folder)
            if result is None:
                return
            key = self._rip_folder_key(result.folder_path)
            if key in seen:
                QMessageBox.warning(
                    self,
                    self.tr("Multi-Part Rip"),
                    self.tr(
                        "That folder is already part of this recording."
                    ),
                )
                return
            seen.add(key)
            results.append(result)

        if len(results) == 1:
            # A single folder is a normal rip: reuse the existing flow.
            self._on_rip_scan_finished(results[0])
            return
        self._start_multipart_rip(results)

    def _scan_multipart_rip_folder(
        self, folder: str,
    ) -> RipScanResult | None:
        """Synchronous scan for the picker; warns and returns None on error."""
        try:
            result = scan_rip_folder(folder)
        except RipScanError as exc:
            QMessageBox.warning(self, self.tr("Rip Error"), str(exc))
            return None
        if not result.video_files:
            QMessageBox.warning(
                self,
                self.tr("Rip Error"),
                self.tr("No video files found in this rip."),
            )
            return None
        return result

    @staticmethod
    def _rip_folder_key(folder_path: str) -> str:
        """Normalised key for duplicate-folder detection."""
        return os.path.normcase(str(Path(folder_path).resolve()))

    def _start_multipart_rip(self, results: list[RipScanResult]) -> None:
        """Order the folders, ask for metadata, then batch-probe.

        The probe paths are each folder's first video; the folders
        themselves become the recording's ``parts``.
        """
        dialog = PartOrderDialog([r.folder_path for r in results], self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        ordered_paths = dialog.ordered_paths
        if not ordered_paths or len(ordered_paths) < 2:
            return  # defensive: OK is disabled below two items
        by_path = {r.folder_path: r for r in results}
        ordered = [by_path[p] for p in ordered_paths if p in by_path]
        if len(ordered) < 2:
            return
        meta = RipMetadataDialog(self)
        if meta.exec() != QDialog.DialogCode.Accepted:
            return
        self._pending_multipart_rip_results = ordered
        self._pending_multipart_rip_format = meta.result_format
        self._pending_multipart_rip_duration = parse_duration_text(
            meta.result_duration_text or "",
        )
        probe_paths = [r.video_files[0] for r in ordered]
        self._set_busy(f"Probing 0 / {len(probe_paths)}\u2026")
        thread = QThread(self)
        worker = BatchProbeWorker(self._service, probe_paths)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._on_multipart_progress)
        worker.finished.connect(self._on_multipart_rip_finished)
        worker.failed.connect(self._on_multipart_rip_failed)
        worker.finished.connect(thread.quit)
        worker.failed.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        worker.failed.connect(worker.deleteLater)
        thread.finished.connect(self._on_multipart_rip_thread_finished)
        thread.finished.connect(thread.deleteLater)
        self._multipart_rip_thread = thread
        self._multipart_rip_worker = worker
        thread.start()

    def _on_multipart_rip_finished(
        self, probeds: list, failed_paths: list,
    ) -> None:
        """Build ONE recording whose parts are the ordered rip folders."""
        self._set_busy(None)
        results = self._pending_multipart_rip_results
        rip_format = self._pending_multipart_rip_format
        rip_duration = self._pending_multipart_rip_duration
        self._clear_multipart_rip_state()
        if (
            failed_paths
            or len(probeds) < 2
            or len(probeds) != len(results)
        ):
            QMessageBox.warning(
                self,
                self.tr("Probe Error"),
                self.tr("One or both rips could not be probed. "
                        "Add them individually to see the specific error."),
            )
            return

        first = probeds[0]
        recording = ExportRecording(
            source_path=str(results[0].folder_path),
            extension=rip_format or "VIDEO_TS",
            file_size=sum(r.total_size_bytes for r in results),
            duration=rip_duration,
            container_format=first.container_format,
            video_codec=first.video_codec,
            video_width=first.video_width,
            video_height=first.video_height,
            frame_rate=first.frame_rate,
            pixel_format=first.pixel_format,
            audio_codec=first.audio_codec,
            audio_channels=first.audio_channels,
            audio_sample_rate=first.audio_sample_rate,
            audio_bitrate=first.audio_bitrate,
            parts=tuple(str(r.folder_path) for r in results),
            is_rip=True,
        )
        settings = load_settings()
        dialog = AddRecordingDialog(recording, settings, parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            self._service.add_recording(dialog.result_recording)
        except ExportSessionError:
            QMessageBox.information(
                self,
                self.tr("Already in Session"),
                self.tr("This recording is already in the session."),
            )
            return
        self._refresh()

    def _on_multipart_rip_failed(self, message: str) -> None:
        """Catastrophic batch failure: clear pending state and warn."""
        self._set_busy(None)
        self._clear_multipart_rip_state()
        QMessageBox.warning(self, self.tr("Probe Error"), message)

    def _on_multipart_rip_thread_finished(self) -> None:
        """Release the multi-part rip thread/worker once stopped."""
        self._multipart_rip_thread = None
        self._multipart_rip_worker = None

    def _clear_multipart_rip_state(self) -> None:
        """Drop the pending folders/format/duration of a multi-part rip."""
        self._pending_multipart_rip_results = []
        self._pending_multipart_rip_format = None
        self._pending_multipart_rip_duration = None

    # -- Add from Folder flow ----------------------------------------------

    def _on_add_from_folder(self) -> None:
        """Pick a rip folder and scan it on a worker thread."""
        directory = QFileDialog.getExistingDirectory(
            self,
            self.tr("Select Rip Folder"),
            last_dir(ADD_VIDEO),
        )
        if not directory:
            return
        remember_dir(ADD_VIDEO, directory, is_dir=True)
        self._set_busy("Scanning rip\u2026")
        thread = QThread(self)
        worker = RipScanWorker(directory)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.finished.connect(self._on_rip_scan_finished)
        worker.failed.connect(self._on_rip_scan_failed)
        worker.finished.connect(thread.quit)
        worker.failed.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        worker.failed.connect(worker.deleteLater)
        thread.finished.connect(self._on_rip_thread_finished)
        thread.finished.connect(thread.deleteLater)
        self._rip_thread = thread
        self._rip_worker = worker
        thread.start()

    def _on_rip_scan_finished(self, result: RipScanResult) -> None:
        """Confirm the scan result and probe the rip as ONE recording.

        Accepting the rip first asks for the format label and total
        duration (RipMetadataDialog), then probes only
        ``video_files[0]`` for the technical fields; the recording's
        ``source_path`` becomes the rip root and ``file_size`` the total
        of every part (see ``_on_rip_probe_finished``).
        """
        self._set_busy(None)
        if not result.video_files:
            QMessageBox.information(
                self,
                self.tr("Add from Folder"),
                self.tr("No video files found in this rip."),
            )
            return
        total = format_file_size(result.total_size_bytes)
        reply = QMessageBox.question(
            self,
            self.tr("Add from Folder"),
            self.tr("Found %1 video files (total: %2). "
                    "Add this rip to the session?").replace(
                "%1", str(len(result.video_files)),
            ).replace("%2", total),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Yes,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        meta = RipMetadataDialog(self)
        if meta.exec() != QDialog.DialogCode.Accepted:
            return  # metadata cancelled: nothing is added
        self._pending_rip = result
        self._pending_rip_format = meta.result_format
        self._pending_rip_duration = parse_duration_text(
            meta.result_duration_text or "",
        )
        self._start_rip_probe(result.video_files[0])

    def _start_rip_probe(self, path: str) -> None:
        """Probe the rip's first video on a worker thread (single recording).

        Reuses the ProbeWorker pattern; ``finished`` routes to
        ``_on_rip_probe_finished``, which folds the result into one rip
        recording instead of adding one recording per file.
        """
        self._set_busy("Probing rip\u2026")
        thread = QThread(self)
        worker = ProbeWorker(self._service, path)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.finished.connect(self._on_rip_probe_finished)
        worker.failed.connect(self._on_rip_probe_failed)
        worker.finished.connect(thread.quit)
        worker.failed.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        worker.failed.connect(worker.deleteLater)
        thread.finished.connect(self._on_probe_thread_finished)
        thread.finished.connect(thread.deleteLater)
        self._probe_thread = thread
        self._probe_worker = worker
        thread.start()

    def _on_rip_probe_finished(self, recording: ExportRecording) -> None:
        """Rip probe succeeded: build ONE rip recording and run the add dialog.

        Technical fields (codecs, resolution, frame rate…) come from
        probing ``video_files[0]``; ``source_path`` is the rip root and
        ``file_size`` the total across all parts
        (``RipScanResult.total_size_bytes``).  ``extension`` carries the
        user-chosen format label from RipMetadataDialog and ``is_rip``
        marks the recording as a rip; ``duration`` is the
        user-typed total or ``None`` — the first VOB probes only a
        partial chunk of the title, so the probed duration is dropped.
        """
        self._set_busy(None)
        rip = self._pending_rip
        rip_format = self._pending_rip_format
        rip_duration = self._pending_rip_duration
        self._pending_rip = None
        self._pending_rip_format = None
        self._pending_rip_duration = None
        if rip is None:
            return  # stale signal: no accepted rip is waiting
        rip_recording = replace(
            recording,
            source_path=str(rip.folder_path),
            extension=rip_format or "VIDEO_TS",
            is_rip=True,
            duration=rip_duration,
            file_size=rip.total_size_bytes,
            parts=(str(rip.folder_path),),
        )
        settings = load_settings()
        dialog = AddRecordingDialog(rip_recording, settings, parent=self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            try:
                self._service.add_recording(dialog.result_recording)
            except ExportSessionError:
                QMessageBox.information(
                    self,
                    self.tr("Already in Session"),
                    self.tr("This rip is already in the session."),
                )
        self._refresh()

    def _on_rip_probe_failed(self, message: str) -> None:
        """Rip probe failed: drop the pending rip and show the error."""
        self._pending_rip = None
        self._pending_rip_format = None
        self._pending_rip_duration = None
        self._on_probe_failed(message)

    def _on_rip_scan_failed(self, message: str) -> None:
        """Scan failed: unlock the UI and show the error."""
        self._set_busy(None)
        QMessageBox.warning(self, self.tr("Rip Error"), message)

    def _start_batch_probe(self, paths: list[str]) -> None:
        """Probe every scanned file on a worker thread.

        NOTE: the rip flow does not call this — accepting a rip probes
        only its first video and creates ONE recording.  The
        batch machinery is kept for the planned multi-video combining
        feature; nothing currently invokes it from the UI.
        """
        total = len(paths)
        self._set_busy(f"Probing 0 / {total}\u2026")
        thread = QThread(self)
        worker = BatchProbeWorker(self._service, paths)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.progress.connect(self._on_batch_progress)
        worker.finished.connect(self._on_batch_finished)
        worker.failed.connect(self._on_batch_failed)
        worker.finished.connect(thread.quit)
        worker.failed.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        worker.failed.connect(worker.deleteLater)
        thread.finished.connect(self._on_batch_thread_finished)
        thread.finished.connect(thread.deleteLater)
        self._batch_thread = thread
        self._batch_worker = worker
        thread.start()

    def _on_batch_progress(self, current: int, total: int) -> None:
        """Update the busy indicator with the batch probe progress."""
        self._busy_label.setText(f"Probing {current} / {total}\u2026")

    def _on_batch_finished(
        self,
        added: list[ExportRecording],
        failed_paths: list[str],
    ) -> None:
        """Commit probed recordings on the main thread, then summarize.

        Duplicates (``ExportSessionError`` from the session) are counted
        as *skipped*, distinct from ``failed_paths`` (probe failures), and
        never abort the loop.  Summary shape: any probe failure shows one
        warning whose text is the probe sentence plus — when duplicates
        were skipped too — the skip sentence; duplicates alone show an
        information with the skip sentence.
        """
        skipped = 0
        for recording in added:
            try:
                self._service.add_recording(recording)
            except ExportSessionError:
                skipped += 1
        self._refresh()
        self._set_busy(None)
        failed_count = len(failed_paths)
        total = len(added) + len(failed_paths)
        skip_sentence = (
            f"{skipped} "
            f"{_plural(skipped, 'file was', 'files were')} "
            "already in the session."
        )
        if failed_count:
            lines = [
                f"{failed_count} of {total} "
                f"{_plural(total, 'file could', 'files could')} "
                "not be probed."
            ]
            if skipped:
                lines.append(skip_sentence)
            QMessageBox.warning(self, self.tr("Add from Folder"), "\n".join(lines))
        elif skipped:
            QMessageBox.information(self, self.tr("Add from Folder"), skip_sentence)

    def _on_batch_failed(self, message: str) -> None:
        """Catastrophic batch failure: unlock the UI and show the error."""
        self._set_busy(None)
        QMessageBox.warning(self, self.tr("Rip Error"), message)

    def _on_rip_thread_finished(self) -> None:
        """Release the rip scan thread/worker references once stopped."""
        self._rip_thread = None
        self._rip_worker = None

    def _on_batch_thread_finished(self) -> None:
        """Release the batch probe thread/worker references once stopped."""
        self._batch_thread = None
        self._batch_worker = None

    # -- Edit Recording flow -----------------------------------------------

    def _on_edit_recording(self, source_path: str) -> None:
        """Open the edit dialog for a recording."""
        try:
            recording = self._service.session.get_recording(source_path)
        except Exception:
            return

        settings = load_settings()
        dialog = EditExportRecordingDialog(recording, settings, parent=self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._service.update_recording(source_path, dialog.result_recording)
        self._refresh()

    # -- Remove Recording flow ---------------------------------------------

    def _on_remove_recording(self, source_path: str) -> None:
        """Confirm and remove a recording."""
        filename = Path(source_path).name
        reply = QMessageBox.question(
            self,
            self.tr("Remove Recording"),
            self.tr("Remove %1 from the export session?").replace(
                "%1", filename,
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            try:
                self._service.remove_recording(source_path)
            except Exception:
                pass
            self._refresh()

    # -- Edit Layout flow ---------------------------------------------------

    def _on_edit_layout(self) -> None:
        """Open the Layout Designer and apply an accepted result to the session.

        Cancel leaves the session layout untouched and writes nothing.  On
        accept the new layout is applied to the session first (the session
        works without persistence), then persisted via LayoutManager — a
        save failure warns but does not roll back the in-memory change.
        """
        dialog = LayoutDesignerDialog(self._service.layout, self, library_mode=True)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return                      # Cancel: session and disk untouched
        new_layout = dialog.result_layout
        if new_layout is None:
            return
        self._service.set_layout(new_layout)
        try:
            LayoutManager().save(new_layout)
        except LayoutManagerError as exc:
            QMessageBox.warning(self, self.tr("Layout Save Error"), str(exc))
        self._refresh()

    # -- Export PDF flow ---------------------------------------------------

    def _on_export_pdf(self) -> None:
        """Export the current session as PDF.

        Everything — document build, screenshot mapping, and the export
        itself — runs inside one try: an exception that escaped this slot
        would be swallowed silently by PySide6.  Failures are
        logged and shown; a missing ``.pdf`` suffix is appended.
        """
        default_name = "bootleg-export.pdf"
        start_dir = last_dir(EXPORT_PDF)
        initial = str(Path(start_dir) / default_name) if start_dir else default_name
        path, _ = QFileDialog.getSaveFileName(
            self,
            self.tr("Export PDF"),
            initial,
            self.tr("PDF Files (*.pdf)"),
        )
        if not path:
            return
        remember_dir(EXPORT_PDF, path)
        if not path.lower().endswith(".pdf"):
            path += ".pdf"

        try:
            document = self._service.build_document()
            screenshots = self._build_screenshots_dict()
            export_layout_pdf(
                document, path, screenshot_paths_by_recording=screenshots,
            )
        except Exception as exc:
            get_logger().warning("PDF export failed: %s", exc)
            QMessageBox.warning(self, self.tr("PDF Export Error"), str(exc))
            return
        QMessageBox.information(
            self,
            self.tr("PDF Export"),
            self.tr("Exported to:\n%1").replace("%1", path),
        )

    # -- Export XLSX flow --------------------------------------------------

    def _on_export_xlsx(self) -> None:
        """Export the current session as XLSX."""
        default_name = "bootleg-export.xlsx"
        start_dir = last_dir(EXPORT_XLSX)
        initial = str(Path(start_dir) / default_name) if start_dir else default_name
        path, _ = QFileDialog.getSaveFileName(
            self,
            self.tr("Export XLSX"),
            initial,
            self.tr("XLSX Files (*.xlsx)"),
        )
        if not path:
            return
        remember_dir(EXPORT_XLSX, path)

        document = self._service.build_document()
        screenshots = self._build_screenshots_dict()

        try:
            export_layout_xlsx(
                document, path, screenshot_paths_by_recording=screenshots,
            )
            QMessageBox.information(
                self, self.tr("Export Complete"),
                self.tr("XLSX saved to:\n%1").replace("%1", path),
            )
        except LayoutXLSXExportError as exc:
            QMessageBox.warning(self, self.tr("Export Error"), str(exc))

    # -- Export DOCX flow --------------------------------------------------

    def _on_export_docx(self) -> None:
        """Export the current session as DOCX (simplified PDF rendition)."""
        reply = QMessageBox.warning(
            self,
            self.tr("DOCX export limitations"),
            self.tr(
                "The DOCX export is a simplified version of the PDF. "
                "Header/footer logos, text colors, and some styling are "
                "not included yet. Continue?"
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        default_name = "bootleg-export.docx"
        start_dir = last_dir(EXPORT_DOCX)
        initial = str(Path(start_dir) / default_name) if start_dir else default_name
        path, _ = QFileDialog.getSaveFileName(
            self,
            self.tr("Export DOCX"),
            initial,
            self.tr("Word Document (*.docx)"),
        )
        if not path:
            return
        remember_dir(EXPORT_DOCX, path)
        if not path.lower().endswith(".docx"):
            path += ".docx"

        try:
            document = self._service.build_document()
            screenshots = self._build_screenshots_dict()
            export_layout_docx(
                document, path, screenshot_paths_by_recording=screenshots,
            )
        except Exception as exc:
            get_logger().warning("DOCX export failed: %s", exc)
            QMessageBox.warning(self, self.tr("Export Error"), str(exc))
            return
        QMessageBox.information(
            self,
            self.tr("Exported"),
            self.tr("DOCX saved to:\n%1").replace("%1", path),
        )

    # -- Helpers -----------------------------------------------------------

    def _build_screenshots_dict(self) -> dict[str, list[str]]:
        """Build the screenshot_paths_by_recording dict for exporters."""
        result: dict[str, list[str]] = {}
        for rec in self._service.session.recordings:
            if rec.screenshot_paths:
                result[rec.source_path] = list(rec.screenshot_paths)
        return result

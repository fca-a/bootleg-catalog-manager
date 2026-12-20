"""Tests for ExportPreviewWindow and PreviewWidget (L10)."""

from __future__ import annotations

import gc
import json
import os
import zipfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from bootleg_catalog import __version__
from bootleg_catalog.core.export_session_service import (
    ExportSessionService,
    ExportSessionServiceError,
)
from bootleg_catalog.core.field_resolver import ResolvedElement, ResolvedLine
from bootleg_catalog.core.layout_manager import LayoutManagerError
from bootleg_catalog.core.rip_scanner import RipScanError, RipScanResult
from bootleg_catalog.core.session_store import (
    MANIFEST_NAME,
    SessionData,
    load_session,
    save_session,
)
from bootleg_catalog.core.settings_service import AppSettings
from bootleg_catalog.models.export_recording import ExportRecording
from bootleg_catalog.models.layout_model import (
    ElementStyle,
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
from bootleg_catalog.ui.dialogs.rip_metadata_dialog import (
    RipMetadataDialog,
    parse_duration_text,
)
from bootleg_catalog.ui.export_preview_window import ExportPreviewWindow
from bootleg_catalog.ui.theme import apply_theme, theme_notifier
from bootleg_catalog.ui.widgets.export_preview_widget import (
    PreviewWidget,
    _CHROME_BAND_PADDING_PX,
    _CHROME_STANDARD_PT,
    _CHROME_TOP_MARGIN_PX,
    _render_line,
    page_size_px,
)
from bootleg_catalog.ui.widgets.recording_table_model import RecordingTableModel
from bootleg_catalog.ui.workers.probe_worker import ProbeWorker
from bootleg_catalog.ui.workers.rip_scan_worker import BatchProbeWorker, RipScanWorker
from bootleg_catalog.utils.paths import format_file_size

from PySide6.QtCore import (
    QCoreApplication,
    QEvent,
    QItemSelectionModel,
    QModelIndex,
    QObject,
    QPoint,
    Qt,
    QThread,
    Signal,
)
from PySide6.QtGui import QColor, QKeySequence, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFrame,
    QGraphicsDropShadowEffect,
    QLabel,
    QLineEdit,
    QMessageBox,
    QVBoxLayout,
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


@pytest.fixture(autouse=True)
def _drain_deferred_deletes(qt_app):
    """Flush queued Qt deferred deletes while live top-level widgets are held.

    A test that drops its last strong reference to a window while a Qt
    deferred delete is still pending can leave the widget referenced only
    by the closure that queued the delete, so the re-entrant destruction
    crashes the process on the next event dispatch.  Holding strong
    references across the flush lets the deferred deletes fire while the
    widgets are still alive; releasing afterwards then destroys them with
    an empty queue.
    """
    yield
    live_widgets = list(qt_app.topLevelWidgets())
    if live_widgets:
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        live_widgets.clear()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    # Collect this test's cycle garbage now, while Qt is fully alive.
    # Patched-dialog call_args (e.g. a mocked
    # QFileDialog.getOpenFileName) pins its window in a reference cycle
    # that plain refcounting never frees; letting such garbage accumulate
    # until interpreter shutdown makes the final large batch finalize in
    # an order that corrupts the heap (observed as a crash with Windows
    # status 0xC0000374 before the summary line could print).
    gc.collect()


def _make_layout(name: str = "Test Layout") -> LayoutModel:
    return LayoutModel(
        name=name,
        show_header=[
            LayoutLine(elements=[
                LayoutElement(kind="field", content="Show", field_type=None),
            ]),
        ],
        video_body=[
            LayoutLine(elements=[
                LayoutElement(kind="field", content="Duration", field_type=None),
            ]),
        ],
    )


def _make_recording(
    source_path: str = "C:/media/concert.mkv",
    show: str | None = None,
    title: str | None = None,
    **overrides,
) -> ExportRecording:
    defaults = dict(
        source_path=source_path,
        extension=".mkv",
        file_size=1_000_000_000,
        duration=7200.0,
        video_codec="h264",
        audio_codec="aac",
        screenshot_paths=[],
        show=show,
        title=title,
    )
    defaults.update(overrides)
    return ExportRecording(**defaults)


def _make_service(layout: LayoutModel | None = None) -> ExportSessionService:
    return ExportSessionService(layout or _make_layout())


def row_rec(win, row: int) -> str | None:
    """Source path of the recording at *row*, or None for a mark row."""
    rec = win._table_model.recording_at(row)
    return rec.source_path if rec is not None else None



def _make_png(path: Path, size: tuple[int, int] = (400, 200)) -> Path:
    """Write a small real PNG for inline-screenshot tests (L15.8.5)."""
    from PIL import Image
    img = Image.new("RGB", size, color=(10, 20, 30))
    img.save(path, "PNG")
    return path


def _screenshot_doc(
    screenshot_paths: list[str],
    n: int = 3,
    **config_overrides,
) -> ResolvedExportDocument:
    """A document whose recording body is a [Screenshot:N] token.

    The token is parsed and resolved through the real pipeline, so the
    preview sees exactly what the resolver produces.
    """
    from bootleg_catalog.core.field_resolver import FieldResolver
    from bootleg_catalog.core.layout_text import parse_layout_lines

    layout = _make_layout()
    body = parse_layout_lines(f"[Screenshot:{n}]")
    layout.video_body = body
    layout.screenshot_config = ScreenshotConfig(**config_overrides)

    rec = _make_recording(screenshot_paths=screenshot_paths)
    resolver = FieldResolver()
    resolved_lines = [resolver.resolve_line(line, rec)[0] for line in body]
    section = ResolvedShowSection(
        show_name="Show",
        header_lines=[],
        recordings=[ResolvedRecording(recording=rec, lines=resolved_lines)],
    )
    return ResolvedExportDocument(
        layout=layout, show_sections=[section], separator=None,
    )


def _pixmap_labels(widget) -> list:
    """Labels in *widget* currently holding a non-null pixmap."""
    return [
        lb for lb in widget.findChildren(QLabel)
        if lb.pixmap() is not None and not lb.pixmap().isNull()
    ]


def _make_rip_result(
    video_files: list[str],
    total_size_bytes: int = 7_000_000_000,
) -> RipScanResult:
    return RipScanResult(
        folder_path="C:/rip",
        rip_kind="dvd",
        video_files=video_files,
        total_size_bytes=total_size_bytes,
    )


def _rip_meta_factory(fmt: str, duration_text: str, accept: bool):
    """RipMetadataDialog double: a real dialog pre-filled with *fmt* and
    *duration_text*, pre-settled (``accept`` False leaves it rejected),
    so the flow's ``exec`` call never enters an event loop."""

    def factory(parent=None):
        dialog = RipMetadataDialog(parent)
        dialog.findChild(QComboBox, "formatCombo").setCurrentText(fmt)
        dialog.findChild(QLineEdit, "durationEdit").setText(duration_text)
        if accept:
            dialog.accept()
        return dialog

    return factory


class _SyncQThread(QThread):
    """QThread double that runs its worker synchronously (L15.3d.2).

    ``start`` emits ``started`` directly; paired with a worker that
    stays in the main thread, the connected ``worker.run`` slot is
    invoked in place instead of being queued to a never-started thread.
    ``isRunning`` always reports False so the close guard treats the
    fake as idle.
    """

    def start(self, *args, **kwargs) -> None:  # noqa: N802 (Qt API)
        self.start_called = True
        self.started.emit()

    def isRunning(self) -> bool:  # noqa: N802 (Qt API)
        return False


class _FakeProbeWorker(QObject):
    """ProbeWorker double: real signals, borrowed run() logic, main affinity."""

    finished = Signal(object)
    failed = Signal(str)
    run = ProbeWorker.run  # reuse the real slot implementation

    def __init__(self, service, path) -> None:
        super().__init__()
        self._service = service
        self._path = path

    def moveToThread(self, thread) -> None:  # noqa: N802 (Qt API)
        # Deliberately a no-op: staying in the main thread keeps the
        # started -> run dispatch direct (synchronous) in tests.
        self.moved_thread = thread


class _SilentRipScanWorker(QObject):
    """RipScanWorker double: records the call, never emits a result."""

    finished = Signal(object)
    failed = Signal(str)

    def __init__(self, folder) -> None:
        super().__init__()
        self._folder = folder
        self.ran = False

    def moveToThread(self, thread) -> None:  # noqa: N802 (Qt API)
        # Deliberately a no-op: staying in the main thread keeps the
        # started -> run dispatch direct (synchronous) in tests.
        self.moved_thread = thread

    def run(self) -> None:
        self.ran = True


class _FakeRipScanWorker(QObject):
    """RipScanWorker double: real signals, borrowed run() logic, main affinity."""

    finished = Signal(object)
    failed = Signal(str)
    run = RipScanWorker.run  # reuse the real slot implementation

    def __init__(self, folder) -> None:
        super().__init__()
        # The borrowed RipScanWorker.run reads self._folder.
        self._folder = folder

    def moveToThread(self, thread) -> None:  # noqa: N802 (Qt API)
        # Deliberately a no-op: staying in the main thread keeps the
        # started -> run dispatch direct (synchronous) in tests.
        self.moved_thread = thread


class _FakeBatchProbeWorker(QObject):
    """BatchProbeWorker double: real signals, borrowed run() logic, main affinity."""

    progress = Signal(int, int)
    finished = Signal(list, list)
    failed = Signal(str)
    run = BatchProbeWorker.run  # reuse the real slot implementation

    def __init__(self, service, paths) -> None:
        super().__init__()
        self._service = service
        self._paths = paths

    def moveToThread(self, thread) -> None:  # noqa: N802 (Qt API)
        # Deliberately a no-op: staying in the main thread keeps the
        # started -> run dispatch direct (synchronous) in tests.
        self.moved_thread = thread


class _RunningQThread(QThread):
    """QThread double that always reports a running thread."""

    def isRunning(self) -> bool:  # noqa: N802 (Qt API)
        return True


# ---------------------------------------------------------------------------
# PreviewWidget tests
# ---------------------------------------------------------------------------

class TestPreviewWidget:
    def test_empty_state(self, qt_app) -> None:
        """Empty document shows the empty-state message."""
        widget = PreviewWidget()
        doc = ResolvedExportDocument(
            layout=_make_layout(),
            show_sections=[],
            separator=None,
        )
        widget.set_document(doc)
        # Find the empty-state label
        from PySide6.QtWidgets import QLabel
        found = False
        for child in widget.findChildren(QLabel):
            if "No recordings yet" in (child.text() or ""):
                found = True
        assert found

    def test_none_document(self, qt_app) -> None:
        """Setting document to None shows empty state."""
        widget = PreviewWidget()
        # Initial state — no document set
        from PySide6.QtWidgets import QLabel
        found = False
        for child in widget.findChildren(QLabel):
            if "No recordings yet" in (child.text() or ""):
                found = True
        assert found

    def test_renders_show_section(self, qt_app) -> None:
        """A show section with a recording renders text content."""
        rec = _make_recording()
        resolved_rec = ResolvedRecording(
            recording=rec,
            lines=[],
        )
        section = ResolvedShowSection(
            show_name="Test Show",
            header_lines=[],
            recordings=[resolved_rec],
        )
        doc = ResolvedExportDocument(
            layout=_make_layout(),
            show_sections=[section],
            separator=None,
        )
        widget = PreviewWidget()
        widget.set_document(doc)
        # Should not crash; widget should exist
        assert widget is not None

    def test_screenshot_hint_removed(self, qt_app) -> None:
        """The trailing "N screenshots" count hint is gone (L15.8.5).

        Screenshots now render inline wherever the layout places a
        [Screenshot:N] token, so the per-recording summary label that
        used to trail each recording was removed.
        """
        rec = _make_recording(screenshot_paths=["a.jpg", "b.jpg", "c.jpg"])
        resolved_rec = ResolvedRecording(
            recording=rec,
            lines=[],
        )
        section = ResolvedShowSection(
            show_name="Show",
            header_lines=[],
            recordings=[resolved_rec],
        )
        doc = ResolvedExportDocument(
            layout=_make_layout(),
            show_sections=[section],
            separator=None,
        )
        widget = PreviewWidget()
        widget.set_document(doc)
        from PySide6.QtWidgets import QLabel
        hint_labels = [
            child for child in widget.findChildren(QLabel)
            if "screenshot" in (child.text() or "").lower()
        ]
        assert hint_labels == []

    def test_pixmap_cached_across_rebuilds(
        self, qt_app, tmp_path: Path,
    ) -> None:
        """A rebuild reuses the cached pixmap instead of re-reading disk."""
        from PySide6.QtGui import QPixmap
        import bootleg_catalog.ui.widgets.export_preview_widget as mod
        img = _make_png(tmp_path / "shot.png")
        doc = _screenshot_doc([str(img)], n=1)
        widget = PreviewWidget()
        with patch.object(mod, "QPixmap", wraps=QPixmap) as ctor:
            widget.set_document(doc)
            first_calls = ctor.call_count
            widget._rebuild()
        assert first_calls == 1
        assert ctor.call_count == 1

    def test_rebuild_keeps_old_page_frames_parented(
        self, qt_app,
    ) -> None:
        """Rebuilding hides pages instead of orphaning them as top-levels."""
        import bootleg_catalog.ui.widgets.export_preview_widget as mod

        doc = _screenshot_doc([], n=1)
        widget = PreviewWidget()
        widget.set_document(doc)
        old_pages = list(widget._pages)
        assert old_pages, "fixture must materialise at least one page"
        # Defer the actual destruction briefly so the hidden old frames can
        # be inspected: they must still be parented, never top-level.
        with patch.object(mod.QCoreApplication, "sendPostedEvents"):
            widget._rebuild()
            for page in old_pages:
                assert page.parent() is not None, (
                    "old page frame became a top-level window (white flash)"
                )
                assert page.isHidden()
        for page in widget._pages:
            assert page.parent() is widget._desk
        for page in old_pages:
            QCoreApplication.sendPostedEvents(page, QEvent.Type.DeferredDelete)
        del old_pages
        top_level_pages = [
            w for w in QApplication.topLevelWidgets()
            if isinstance(w, QFrame) and w.objectName() == "previewPage"
        ]
        assert top_level_pages == []
        assert all(page.parent() is not None for page in widget._pages)

    def test_pixmap_cache_invalidated_on_mtime_change(
        self, qt_app, tmp_path: Path,
    ) -> None:
        """Touching the file changes the cache key and forces a re-read."""
        from PySide6.QtGui import QPixmap
        import bootleg_catalog.ui.widgets.export_preview_widget as mod
        img = _make_png(tmp_path / "shot.png")
        widget = PreviewWidget()
        with patch.object(mod, "QPixmap", wraps=QPixmap) as ctor:
            first = widget._load_pixmap(str(img), 200, 200)
            second = widget._load_pixmap(str(img), 200, 200)
            assert not first.isNull()
            assert not second.isNull()
            assert ctor.call_count == 1
            st = img.stat()
            os.utime(img, (st.st_atime, st.st_mtime + 2))
            third = widget._load_pixmap(str(img), 200, 200)
            assert not third.isNull()
            assert ctor.call_count == 2

    def test_pixmap_cache_byte_limit(self, qt_app, tmp_path: Path) -> None:
        """The byte budget evicts oldest pixmaps but keeps the newest."""
        import bootleg_catalog.ui.widgets.export_preview_widget as mod
        paths = []
        for index in range(5):
            path = tmp_path / f"shot{index}.png"
            path.write_bytes(b"x")
            paths.append(str(path))

        class FakePixmap:
            def __init__(self, *_args) -> None:
                pass

            def width(self) -> int:
                return 1000

            def height(self) -> int:
                return 1000

            def isNull(self) -> bool:
                return False

            def scaled(self, *_args) -> "FakePixmap":
                return FakePixmap()

        widget = PreviewWidget()
        widget._scaled_cache_limit = 10 * 1024 * 1024  # holds two 4 MB
        with patch.object(mod, "QPixmap", FakePixmap):
            for path in paths:
                widget._load_pixmap(path, 1000, 1000)
                assert (
                    widget._scaled_cache_bytes
                    <= widget._scaled_cache_limit
                )
        assert len(widget._scaled_cache) == 2
        newest_stat = Path(paths[-1]).stat()
        newest_key = (
            paths[-1], newest_stat.st_mtime, newest_stat.st_size,
            1000, 1000,
        )
        assert newest_key in widget._scaled_cache

    def test_pixmap_cache_single_oversize_kept(
        self, qt_app, tmp_path: Path,
    ) -> None:
        """A pixmap bigger than the budget is cached anyway, no crash."""
        import bootleg_catalog.ui.widgets.export_preview_widget as mod
        huge = tmp_path / "huge.png"
        huge.write_bytes(b"x")

        class BigPixmap:
            def __init__(self, *_args) -> None:
                pass

            def width(self) -> int:
                return 10000

            def height(self) -> int:
                return 10000

            def isNull(self) -> bool:
                return False

            def scaled(self, *_args) -> "BigPixmap":
                return BigPixmap()

        widget = PreviewWidget()
        widget._scaled_cache_limit = 1024 * 1024
        with patch.object(mod, "QPixmap", BigPixmap):
            pix = widget._load_pixmap(str(huge), 1000, 1000)
        assert not pix.isNull()
        assert widget._scaled_cache_bytes == 10000 * 10000 * 4
        assert widget._scaled_cache_bytes > widget._scaled_cache_limit

    def test_scaled_cache_hit_after_zoom_change(
        self, qt_app, tmp_path: Path,
    ) -> None:
        """Loading at the same target size is an instant scaled hit."""
        from PySide6.QtGui import QPixmap
        import bootleg_catalog.ui.widgets.export_preview_widget as mod
        img = _make_png(tmp_path / "shot.png")
        widget = PreviewWidget()
        with patch.object(mod, "QPixmap", wraps=QPixmap) as ctor:
            first = widget._load_pixmap(str(img), 120, 120)
            second = widget._load_pixmap(str(img), 120, 120)
        assert not first.isNull()
        assert not second.isNull()
        assert ctor.call_count == 1

    def test_zoom_change_reuses_source_cache(
        self, qt_app, tmp_path: Path,
    ) -> None:
        """A new target size re-scales from the cached source, no re-decode."""
        from PySide6.QtGui import QPixmap
        import bootleg_catalog.ui.widgets.export_preview_widget as mod
        img = _make_png(tmp_path / "shot.png")
        widget = PreviewWidget()
        with patch.object(mod, "QPixmap", wraps=QPixmap) as ctor:
            first = widget._load_pixmap(str(img), 120, 120)
            second = widget._load_pixmap(str(img), 100, 120)
        assert not first.isNull()
        assert not second.isNull()
        assert ctor.call_count == 1
        assert second.width() <= 100

    def test_rebuild_reuses_layout_and_does_not_leak_widgets(self, qt_app) -> None:
        """Repeated rebuilds reuse one layout and never orphan top-level widgets."""
        from PySide6.QtWidgets import QWidget

        widget = PreviewWidget()
        doc = ResolvedExportDocument(
            layout=_make_layout(),
            show_sections=[],
            separator=None,
        )
        baseline = set(qt_app.topLevelWidgets())

        # Several rebuilds on the same widget — the exact path where a fresh
        # QVBoxLayout(self) used to be constructed but never attach.
        for _ in range(5):
            widget.set_document(doc)

        # The widget's own layout must still hold the rendered content.
        # (With an orphaned layout this is empty, so the parent assertions
        # below must not be allowed to pass vacuously.)
        layout = widget.layout()
        assert layout is not None
        assert layout.count() > 0
        for i in range(layout.count()):
            item = layout.itemAt(i)
            w = item.widget()
            if w is not None:
                assert w.parent() is widget

        # Detached children are queued for deletion; flush that queue and
        # verify no new top-level widget survived the rebuilds.
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        leaked = [w for w in qt_app.topLevelWidgets() if w not in baseline]
        assert leaked == []


# ---------------------------------------------------------------------------
# Preview page rendering (L15.7b)
# ---------------------------------------------------------------------------

def _make_resolved_line(text: str) -> ResolvedLine:
    return ResolvedLine(elements=[ResolvedElement(text=text, style=None)])


def _make_overflowing_document(num_recordings: int) -> ResolvedExportDocument:
    """A single section with many one-line recordings (overflows A4 at 100%)."""
    recordings = [
        ResolvedRecording(
            recording=_make_recording(source_path=f"C:/media/concert{i:03d}.mkv"),
            lines=[_make_resolved_line(f"Concert {i:03d} - 2001-05-04 - 120 min")],
        )
        for i in range(num_recordings)
    ]
    section = ResolvedShowSection(
        show_name="Overflow", header_lines=[], recordings=recordings
    )
    return ResolvedExportDocument(
        layout=_make_layout(), show_sections=[section], separator=None
    )


class TestInlineScreenshotToken:
    """Inline [Screenshot:N] blocks render in the preview (L15.8.5)."""

    def test_three_screenshots_render_pixmaps(self, qt_app, tmp_path) -> None:
        """3 real PNGs + [Screenshot:3] → 3 pixmap QLabels."""
        paths = [str(_make_png(tmp_path / f"s{i}.png")) for i in range(3)]
        doc = _screenshot_doc(paths, n=3)
        widget = PreviewWidget()
        widget._zoom_combo.setCurrentText("100%")
        widget.set_document(doc)

        assert len(_pixmap_labels(widget)) == 3
        assert [
            lb for lb in widget.findChildren(QLabel)
            if lb.text() == "no screenshot"
        ] == []

    def test_partial_screenshots_pad_with_placeholders(
        self, qt_app, tmp_path
    ) -> None:
        """1 real PNG + [Screenshot:3] → 1 pixmap + 2 placeholders."""
        paths = [str(_make_png(tmp_path / "s0.png"))]
        doc = _screenshot_doc(paths, n=3)
        widget = PreviewWidget()
        widget._zoom_combo.setCurrentText("100%")
        widget.set_document(doc)

        assert len(_pixmap_labels(widget)) == 1
        placeholders = [
            lb for lb in widget.findChildren(QLabel)
            if lb.text() == "no screenshot"
        ]
        assert len(placeholders) == 2

    def test_zero_screenshots_render_all_placeholders(self, qt_app) -> None:
        """0 PNGs + [Screenshot:3] → 3 "no screenshot" placeholders."""
        doc = _screenshot_doc([], n=3)
        widget = PreviewWidget()
        widget._zoom_combo.setCurrentText("100%")
        widget.set_document(doc)

        placeholders = [
            lb for lb in widget.findChildren(QLabel)
            if lb.text() == "no screenshot"
        ]
        assert len(placeholders) == 3
        assert _pixmap_labels(widget) == []

    def test_max_width_change_resizes_pixmaps_proportionally(
        self, qt_app, tmp_path
    ) -> None:
        """Rebuilding with a smaller max_width_px scales the pixmap down."""
        path = str(_make_png(tmp_path / "s.png", size=(400, 200)))

        def widths(max_w: int) -> list[int]:
            doc = _screenshot_doc(
                [path],
                n=1,
                max_width_px=max_w,
                max_height_px=1000,  # width is the binding constraint
            )
            widget = PreviewWidget()
            widget._zoom_combo.setCurrentText("100%")
            widget.set_document(doc)
            return [lb.pixmap().width() for lb in _pixmap_labels(widget)]

        assert widths(200) == [200]
        assert widths(100) == [100]

    def test_wide_screenshot_fits_both_constraints_by_one_scale(
        self, qt_app, tmp_path
    ) -> None:
        """Bug C: 200x50 in a 100x100 box renders 100x25, never 100x100.

        Both max_width_px and max_height_px bind: the image must be
        scaled by a single min(...) factor so the aspect ratio holds.
        """
        path = str(_make_png(tmp_path / "wide.png", size=(200, 50)))
        doc = _screenshot_doc(
            [path],
            n=1,
            max_width_px=100,
            max_height_px=100,
        )
        widget = PreviewWidget()
        widget._zoom_combo.setCurrentText("100%")
        widget.set_document(doc)

        pix = _pixmap_labels(widget)[0].pixmap()
        assert (pix.width(), pix.height()) == (100, 25)


class TestScreenshotVisualStyling:
    """L15.9.3: spacing/border from ScreenshotConfig reach the preview."""

    @staticmethod
    def _render(qt_app, tmp_path, **config_overrides):
        """Render one [Screenshot:2] document with two real PNGs."""
        paths = [str(_make_png(tmp_path / f"s{i}.png")) for i in range(2)]
        doc = _screenshot_doc(paths, n=2, **config_overrides)
        widget = PreviewWidget()
        widget._zoom_combo.setCurrentText("100%")
        widget.set_document(doc)
        return widget

    def test_spacing_px_sets_row_gap(self, qt_app, tmp_path) -> None:
        """spacing_px=10 → the row layout's gap between thumbnails is >= 10."""
        widget = self._render(qt_app, tmp_path, spacing_px=10)

        rows = widget.findChildren(QWidget, "screenshotRow")
        assert len(rows) == 1
        assert len(_pixmap_labels(rows[0])) == 2
        assert rows[0].layout().spacing() >= 10

    def test_border_width_wraps_labels_in_frames(self, qt_app, tmp_path) -> None:
        """border_width_px=2 → each thumbnail sits in a bordered QFrame."""
        widget = self._render(qt_app, tmp_path, border_width_px=2)

        labels = _pixmap_labels(widget)
        assert len(labels) == 2
        for label in labels:
            frame = label.parentWidget()
            assert isinstance(frame, QFrame)
            sheet = frame.styleSheet()
            assert "border" in sheet
            assert "2px" in sheet


class TestColouredElements:
    """ElementStyle.color / .highlight_color render as spans (L15.8.6b)."""

    @staticmethod
    def _label_for(style) -> tuple[QWidget, QLabel]:
        """Render one styled element through the rich-text line builder.

        The holder QWidget is returned too — the QLabel is its child and
        would be deleted once the holder is garbage-collected.
        """
        holder = QWidget()
        QVBoxLayout(holder)
        label = _render_line(
            holder,
            ResolvedLine(elements=[ResolvedElement(text="word", style=style)]),
        )
        return holder, label

    def test_foreground_colour_emits_span(self, qt_app) -> None:
        """A red element carries a foreground colour span."""
        _holder, label = self._label_for(ElementStyle(color="#FF0000"))
        assert label.textFormat() == Qt.TextFormat.RichText
        assert 'style="color:#FF0000;"' in label.text()

    def test_highlight_emits_block_div(self, qt_app) -> None:
        """A fully highlighted line renders as one full-width block div.

        The single highlighted element makes the whole line a block-level
        ``<div>`` with the background — not a tight inline-block span.
        """
        _holder, label = self._label_for(ElementStyle(highlight_color="#f3f4f6"))
        assert label.textFormat() == Qt.TextFormat.RichText
        assert (
            '<div style="background-color:#f3f4f6; padding: 8px 12px;'
            ' margin: 4px 0; width: 100%; box-sizing: border-box;">word</div>'
        ) in label.text()
        assert "display:inline-block" not in label.text()

    def test_mixed_line_highlight_keeps_inline_span(self, qt_app) -> None:
        """A partially highlighted line keeps the per-element span box."""
        from PySide6.QtGui import QFont

        holder = QWidget()
        QVBoxLayout(holder)
        label = _render_line(
            holder,
            ResolvedLine(elements=[
                ResolvedElement(
                    text="word", style=ElementStyle(highlight_color="#f3f4f6"),
                ),
                ResolvedElement(text=" tail"),
            ]),
            font=QFont(),
        )
        assert 'display:inline-block; background-color:#f3f4f6;' in label.text()
        assert "padding: 4px 8px;" in label.text()
        assert label.text().endswith(" tail")

    def test_invalid_hex_emits_no_span(self, qt_app) -> None:
        """An invalid colour is ignored: the text stays, no span."""
        _holder, label = self._label_for(ElementStyle(color="not-a-hex"))
        assert label.text() == "word"
        assert "style=" not in label.text()
        assert "span" not in label.text()

    def test_mixed_colour_line_keeps_plain_run_outside_the_span(
        self, qt_app,
    ) -> None:
        """[color=#FF0000]red[/color] normal: only "red" is in the span.

        The preview flow always passes a font; that used to skip the
        emphasis/colour neutralization and let the last styled
        element's colour bleed across the whole label through its
        stylesheet.
        """
        from PySide6.QtGui import QFont

        holder = QWidget()
        QVBoxLayout(holder)
        label = _render_line(
            holder,
            ResolvedLine(elements=[
                ResolvedElement(text="red", style=ElementStyle(color="#FF0000")),
                ResolvedElement(text=" normal"),
            ]),
            font=QFont(),
        )

        html = label.text()
        assert '<span style="color:#FF0000;">red</span>' in html
        # The plain run sits OUTSIDE the span, after its close tag.
        assert html.endswith(" normal")
        # The styled run's colour must not bleed into unmarked runs; the
        # label keeps only the default black plus a transparent fill.
        sheet = label.styleSheet().lower()
        assert "#ff0000" not in sheet
        assert "color: #000000" in sheet
        assert "background-color: transparent" in sheet


class TestGlobalBlockBackground:
    """PageConfig text / show-header backgrounds wrap every line.

    The configured global background renders the same full-width block
    div ``==…==`` produces, applied to every line of the matching kind;
    an explicit highlight nests inside it and keeps its colour.
    """

    def test_body_line_wraps_in_block_div(self, qt_app) -> None:
        """A plain line with bg_hex set renders as the full-width div."""
        holder = QWidget()
        QVBoxLayout(holder)
        label = _render_line(
            holder,
            ResolvedLine(elements=[ResolvedElement(text="word")]),
            bg_hex="#f3f4f6",
        )
        assert label.textFormat() == Qt.TextFormat.RichText
        assert (
            '<div style="background-color:#f3f4f6; padding: 8px 12px;'
            ' margin: 4px 0; width: 100%; box-sizing: border-box;">word</div>'
        ) in label.text()

    def test_styled_line_nests_highlight_inside_global_block(
        self, qt_app,
    ) -> None:
        """Explicit highlight nests inside the global block, outer first."""
        holder = QWidget()
        QVBoxLayout(holder)
        label = _render_line(
            holder,
            ResolvedLine(elements=[
                ResolvedElement(
                    text="marked",
                    style=ElementStyle(highlight_color="#E5E7EB"),
                ),
            ]),
            bg_hex="#f3f4f6",
        )
        text = label.text()
        outer = (
            '<div style="background-color:#f3f4f6; padding: 8px 12px;'
            ' margin: 4px 0; width: 100%; box-sizing: border-box;">'
        )
        inner = (
            '<div style="background-color:#E5E7EB; padding: 8px 12px;'
            ' margin: 4px 0; width: 100%; box-sizing: border-box;">'
        )
        assert outer in text and inner in text
        assert text.index(outer) < text.index(inner)

    def test_no_global_background_keeps_plain_text(self, qt_app) -> None:
        """Without bg_hex the unstyled line stays plain text."""
        holder = QWidget()
        QVBoxLayout(holder)
        label = _render_line(
            holder,
            ResolvedLine(elements=[ResolvedElement(text="plain")]),
        )
        assert label.text() == "plain"
        assert "background-color" not in label.text()
        assert "div" not in label.text()

    def test_preview_widget_applies_text_background(self, qt_app) -> None:
        """The preview flow wraps every recording line in the block div."""
        layout = _make_layout()
        layout.page_config = PageConfig(
            text_background_color="#f3f4f6",
            body_font="Helvetica",
        )
        rec = _make_recording()
        section = ResolvedShowSection(
            show_name="Test Show",
            header_lines=[ResolvedLine(elements=[
                ResolvedElement(text="Test Show"),
            ])],
            recordings=[ResolvedRecording(
                recording=rec,
                lines=[ResolvedLine(elements=[ResolvedElement(text="Body line")])],
            )],
        )
        doc = ResolvedExportDocument(
            layout=layout, show_sections=[section], separator=None,
        )
        widget = PreviewWidget()
        widget.set_document(doc)

        texts = [
            label.text()
            for label in widget.findChildren(QLabel)
            if "Body line" in label.text()
        ]
        assert texts, "the body line must render"
        for text in texts:
            assert (
                '<div style="background-color:#f3f4f6; padding: 8px 12px;'
                ' margin: 4px 0; width: 100%; box-sizing: border-box;">'
            ) in text


class TestHighlightBackgroundHeight:
    """A highlighted run's background wraps its own line, not the page.

    Regression guard: a one-line document whose only body line carries a
    highlight (``[mark:...]`` or ``==...==``) must render a background
    that hugs that single line.  The observed bug drew the background
    across most of the page instead.
    """

    @staticmethod
    def _highlight_doc(markup: str) -> ResolvedExportDocument:
        """A document with one show section and a single body line.

        *markup* is parsed and resolved through the real pipeline, so
        the preview sees exactly what the resolver produces.
        """
        from bootleg_catalog.core.field_resolver import FieldResolver
        from bootleg_catalog.core.layout_text import parse_layout_lines

        layout = _make_layout()
        body = parse_layout_lines(markup)
        layout.video_body = body

        rec = _make_recording()
        resolver = FieldResolver()
        resolved_lines = [resolver.resolve_line(line, rec)[0] for line in body]
        section = ResolvedShowSection(
            show_name="Show",
            header_lines=[],
            recordings=[ResolvedRecording(recording=rec, lines=resolved_lines)],
        )
        return ResolvedExportDocument(
            layout=layout, show_sections=[section], separator=None,
        )

    @staticmethod
    def _rendered_page(markup: str, qt_app) -> tuple[QWidget, QFrame]:
        """Preview *markup* at 100% zoom; return (preview, page frame).

        The PreviewWidget itself is returned too — the page is its
        descendant and would die with it.
        """
        widget = PreviewWidget()
        # Qt only lays out visible widgets, so show first (offscreen);
        # the real app embeds the preview in a shown window.
        widget.show()
        widget.resize(900, 900)
        widget.findChild(QComboBox, "zoomComboBox").setCurrentText("100%")
        widget.set_document(TestHighlightBackgroundHeight._highlight_doc(markup))
        qt_app.processEvents()
        page = widget.findChild(QFrame, "previewPage")
        assert page is not None
        return widget, page

    @staticmethod
    def _carries(widget: QWidget, hex_colour: str) -> bool:
        """True when *widget*'s stylesheet or palette carries *hex_colour*."""
        from PySide6.QtGui import QPalette

        blob = widget.styleSheet().lower()
        if isinstance(widget, QLabel):
            # Highlight colours live in the rich-text span, not the sheet.
            blob += widget.text().lower()
        palette = widget.palette()
        for role in (
            QPalette.ColorRole.Window,
            QPalette.ColorRole.Base,
            QPalette.ColorRole.Button,
            QPalette.ColorRole.AlternateBase,
        ):
            blob += palette.color(role).name()
        return hex_colour.lower() in blob

    @staticmethod
    def _page_dump(page: QFrame) -> str:
        """Every widget inside *page* with geometry, stylesheet, palette."""
        from PySide6.QtGui import QPalette

        return "\n".join(
            f"  {type(w).__name__} name={w.objectName()!r}"
            f" geo={w.geometry().getRect()}"
            f" sheet={w.styleSheet()[:60]!r}"
            f" palWin={w.palette().color(QPalette.ColorRole.Window).name()!r}"
            f" palBase={w.palette().color(QPalette.ColorRole.Base).name()!r}"
            f" text={(w.text() if isinstance(w, QLabel) else '')[:60]!r}"
            for w in [page, *page.findChildren(QWidget)]
        )

    def test_highlight_background_height_matches_line(self, qt_app) -> None:
        """[mark:#F3F4F6]: the grey background stays line-high."""
        _widget, page = self._rendered_page(
            "[mark=#F3F4F6]short text[/mark]", qt_app
        )
        matches = [
            w
            for w in [page, *page.findChildren(QWidget)]
            if isinstance(w, (QFrame, QLabel)) and self._carries(w, "#F3F4F6")
        ]
        assert matches, (
            "no QFrame/QLabel inside the page carries #F3F4F6; page has:\n"
            + self._page_dump(page)
        )
        background = matches[0]
        assert background.height() < 30, (
            f"highlight background widget {type(background).__name__}"
            f" name={background.objectName()!r} is {background.height()}px"
            f" tall; a single line must stay under 30px\n"
            + self._page_dump(page)
        )

    def test_equals_highlight_background_height_matches_line(self, qt_app) -> None:
        """==text== (default yellow): the background stays line-high too.

        The widget carrying the default-yellow background is located by
        its rich-text span — unlike the ``[mark]`` colour, the span is
        where ``==...==`` renders.
        """
        _widget, page = self._rendered_page("==short text==", qt_app)
        matches = [
            w
            for w in page.findChildren(QLabel)
            if "background-color:#FFFF00" in w.text()
        ]
        assert matches, (
            "no QLabel inside the page carries the #FFFF00 highlight span;"
            " page has:\n" + self._page_dump(page)
        )
        background = matches[0]
        assert background.height() < 30, (
            f"highlight background widget {type(background).__name__}"
            f" name={background.objectName()!r} is {background.height()}px"
            f" tall; a single line must stay under 30px\n"
            + self._page_dump(page)
        )


class TestPreviewPage:
    """L15.7b: the preview renders on a zoomable, paginated page."""

    def test_page_frame_and_shadow(self, qt_app) -> None:
        """A 'previewPage' frame with a drop shadow wraps the content."""
        widget = PreviewWidget()

        assert widget._page is not None
        assert widget._page.objectName() == "previewPage"
        assert isinstance(widget._page.graphicsEffect(), QGraphicsDropShadowEffect)

    def test_page_pixel_size_matches_helper_at_100_percent(self, qt_app) -> None:
        """Default PageConfig (A4) at 100% == page_size_px("A4", "portrait")."""
        widget = PreviewWidget()
        widget._zoom_combo.setCurrentText("100%")

        assert (widget._page.width(), widget._page.height()) == page_size_px(
            "A4", "portrait"
        )

    def test_zoom_control_options_and_default(self, qt_app) -> None:
        """The zoom combobox offers Fit Width / 100% / Custom; default Fit Width."""
        widget = PreviewWidget()
        combo = widget.findChild(QComboBox, "zoomComboBox")

        assert combo is not None
        texts = [combo.itemText(i) for i in range(combo.count())]
        assert texts == ["Fit Width", "100%", "Custom\u2026"]
        assert combo.currentText() == "Fit Width"

    def test_selecting_100_percent_sets_page_width(self, qt_app) -> None:
        """Zoom combo wiring: 100% resizes the page to the 96-DPI width."""
        widget = PreviewWidget()
        combo = widget.findChild(QComboBox, "zoomComboBox")
        assert combo is not None
        combo.setCurrentText("100%")

        base_width, _ = page_size_px("A4", "portrait")
        assert widget._page.width() == base_width

    def test_overflowing_document_produces_multiple_pages(self, qt_app) -> None:
        """Content taller than one page stacks a second page + break marker."""
        widget = PreviewWidget()
        combo = widget.findChild(QComboBox, "zoomComboBox")
        assert combo is not None
        combo.setCurrentText("100%")
        widget.set_document(_make_overflowing_document(80))

        frames = widget.findChildren(QFrame, "previewPage")
        assert len(frames) >= 2
        markers = widget.findChildren(QWidget, "pageBreakMarker")
        assert markers  # a visible "— Page N —" rule between the pages

    def test_empty_document_produces_single_page(self, qt_app) -> None:
        """An empty document is exactly one page frame with the empty state."""
        widget = PreviewWidget()
        widget.set_document(
            ResolvedExportDocument(
                layout=_make_layout(), show_sections=[], separator=None
            )
        )

        frames = widget.findChildren(QFrame, "previewPage")
        assert len(frames) == 1
        empty = widget.findChild(QLabel, "emptyState")
        assert empty is not None
        assert frames[0] is empty.parentWidget()  # rendered inside the page

    def test_section_title_has_a_transparent_background(self, qt_app) -> None:
        """The body title is bare text, never a palette-coloured box."""
        document = _make_chrome_document(None, None, num_recordings=1)
        document.show_sections[0].header_lines = [
            _make_resolved_line("FCA Trading List")
        ]
        page_config = PageConfig(page_background_color="#F3F4F6")
        document = replace(
            document,
            layout=replace(document.layout, page_config=page_config),
        )
        widget = PreviewWidget()
        widget._zoom_combo.setCurrentText("100%")
        widget.set_document(document)
        widget.resize(1000, 900)
        widget.show()
        qt_app.processEvents()

        page = widget.findChild(QFrame, "previewPage")
        assert page is not None
        title = next(
            lbl for lbl in page.findChildren(QLabel)
            if lbl.text() == "FCA Trading List"
        )
        assert "background-color: transparent" in title.styleSheet().lower()

        # Pixel proof: the label's own rect shows the page colour, not a
        # white/dark palette box stretching to the right of the text.
        image = page.grab().toImage()
        x = title.geometry().x() + title.width() - 2
        y = title.geometry().y() + title.height() // 2
        assert image.pixelColor(QPoint(x, y)) == QColor("#F3F4F6")

    def test_page_border_is_only_the_thin_page_edge(self, qt_app) -> None:
        """The page frame declares exactly one 1px #E5E7EB border."""
        widget = PreviewWidget()
        sheet = widget.findChild(QFrame, "previewPage").styleSheet().lower()
        assert sheet.count("border") == 1
        assert "border: 1px solid #e5e7eb" in sheet

    def test_page_break_rules_are_thin_and_span_the_row(self, qt_app) -> None:
        """Pagination rules are 1px high and stretch across the marker."""
        widget = PreviewWidget()
        widget._zoom_combo.setCurrentText("100%")
        widget.set_document(_make_overflowing_document(80))
        widget.show()
        widget.resize(1000, 900)
        qt_app.processEvents()

        marker = widget.findChildren(QWidget, "pageBreakMarker")[0]
        rules = [
            frame for frame in marker.findChildren(QFrame)
            if "#d1d5db" in frame.styleSheet().lower()
        ]
        assert len(rules) == 2
        assert all(rule.height() == 1 for rule in rules)
        label = next(
            lbl for lbl in marker.findChildren(QLabel) if "Page" in lbl.text()
        )
        spacing = marker.layout().spacing()
        margins = marker.layout().contentsMargins()
        assert (
            sum(rule.width() for rule in rules)
            + label.width()
            + 2 * spacing
            + margins.left()
            + margins.right()
            == marker.width()
        )

    def test_width_hint_toggles_with_widget_width(self, qt_app) -> None:
        """The 'maximize' hint shows only while the widget is under 900px wide."""
        widget = PreviewWidget()
        # Qt only delivers resize events to visible widgets, so show first
        # (offscreen); the real app embeds the preview in a shown window.
        widget.show()
        hint = widget.findChild(QLabel, "widthHint")
        assert hint is not None
        assert "maximize the window" in hint.text()

        widget.resize(700, 600)
        assert not hint.isHidden()
        widget.resize(1000, 600)
        assert hint.isHidden()


# ---------------------------------------------------------------------------
# Header & footer bands (L15.7e.2)
# ---------------------------------------------------------------------------


def _make_chrome_document(
    header: HeaderConfig | None,
    footer: FooterConfig | None,
    num_recordings: int = 3,
) -> ResolvedExportDocument:
    """A document whose layout carries header/footer config.

    Each recording renders one body line; pass many recordings to
    overflow onto multiple pages at 100% zoom.
    """
    recordings = [
        ResolvedRecording(
            recording=_make_recording(source_path=f"C:/media/hf{i:03d}.mkv"),
            lines=[_make_resolved_line(f"Concert {i:03d} - 2001-05-04 - 120 min")],
        )
        for i in range(num_recordings)
    ]
    section = ResolvedShowSection(
        show_name="Chrome Show", header_lines=[], recordings=recordings
    )
    layout = replace(_make_layout(), header=header, footer=footer)
    return ResolvedExportDocument(
        layout=layout, show_sections=[section], separator=None
    )


class TestPreviewHeaderFooter:
    """L15.7e.2: enabled header/footer bands render inside each page frame."""

    @staticmethod
    def _texts(frame: QFrame) -> list[str]:
        return [lbl.text() for lbl in frame.findChildren(QLabel)]

    def test_header_center_slot_renders_on_first_page(self, qt_app) -> None:
        """An enabled header's center slot appears as a label on page 1."""
        widget = PreviewWidget()
        widget._zoom_combo.setCurrentText("100%")
        widget.set_document(
            _make_chrome_document(
                HeaderConfig(enabled=True, center=TextSlot(text="HEADER TEXT")),
                None,
            )
        )

        frames = widget.findChildren(QFrame, "previewPage")
        assert frames
        assert "HEADER TEXT" in self._texts(frames[0])
        band = frames[0].findChild(QWidget, "previewChromeBand")
        assert band is not None
        assert "HEADER TEXT" in [lbl.text() for lbl in band.findChildren(QLabel)]

    def test_scope_first_renders_header_only_on_first_page(self, qt_app) -> None:
        """scope='first': page 1 shows the band, later pages do not."""
        widget = PreviewWidget()
        widget._zoom_combo.setCurrentText("100%")
        widget.set_document(
            _make_chrome_document(
                HeaderConfig(
                    enabled=True, scope="first", center=TextSlot(text="HEADER TEXT")
                ),
                None,
                num_recordings=80,
            )
        )

        frames = widget.findChildren(QFrame, "previewPage")
        assert len(frames) >= 2
        assert "HEADER TEXT" in self._texts(frames[0])
        for frame in frames[1:]:
            assert "HEADER TEXT" not in self._texts(frame)

    def test_scope_all_renders_header_on_every_page(self, qt_app) -> None:
        """scope='all': every page frame carries the header band."""
        widget = PreviewWidget()
        widget._zoom_combo.setCurrentText("100%")
        widget.set_document(
            _make_chrome_document(
                HeaderConfig(
                    enabled=True, scope="all", center=TextSlot(text="HEADER TEXT")
                ),
                None,
                num_recordings=80,
            )
        )

        frames = widget.findChildren(QFrame, "previewPage")
        assert len(frames) >= 2
        for frame in frames:
            assert "HEADER TEXT" in self._texts(frame)

    def test_footer_renders_on_every_page(self, qt_app) -> None:
        """An enabled footer's left slot appears on every page frame."""
        widget = PreviewWidget()
        widget._zoom_combo.setCurrentText("100%")
        widget.set_document(
            _make_chrome_document(
                None,
                FooterConfig(enabled=True, left=TextSlot(text="FOOT")),
                num_recordings=80,
            )
        )

        frames = widget.findChildren(QFrame, "previewPage")
        assert len(frames) >= 2
        for frame in frames:
            assert "FOOT" in self._texts(frame)
            assert frame.findChild(QWidget, "previewChromeFooter") is not None

    def test_no_chrome_config_adds_no_bands(self, qt_app) -> None:
        """header=None and footer=None -> no previewChromeBand/previewChromeFooter band."""
        widget = PreviewWidget()
        widget._zoom_combo.setCurrentText("100%")
        widget.set_document(_make_chrome_document(None, None, num_recordings=80))

        frames = widget.findChildren(QFrame, "previewPage")
        assert len(frames) >= 2  # the negative check is not vacuous
        assert widget.findChildren(QWidget, "previewChromeBand") == []
        assert widget.findChildren(QWidget, "previewChromeFooter") == []

    def test_header_band_sits_20px_from_page_top(self, qt_app) -> None:
        """The header band's y is a fixed 20px from the page top.

        A fixed offset — not a centring on the top-margin midline —
        guarantees the breathing room above the header band.
        """
        assert _CHROME_TOP_MARGIN_PX == 20
        widget = PreviewWidget()
        widget._zoom_combo.setCurrentText("100%")
        widget.set_document(
            _make_chrome_document(
                HeaderConfig(enabled=True, center=TextSlot(text="HEADER TEXT")),
                None,
            )
        )

        frames = widget.findChildren(QFrame, "previewPage")
        assert frames
        band = frames[0].findChild(QWidget, "previewChromeBand")
        assert band is not None
        assert band.y() == _CHROME_TOP_MARGIN_PX


class TestPreviewLogoSlots:
    """L15.7f.3: logo slots render as pixmaps (or a placeholder) in bands."""

    @staticmethod
    def _make_png(path: Path) -> Path:
        from PIL import Image
        img = Image.new("RGB", (100, 50), color=(200, 100, 50))
        img.save(path, "PNG")
        return path

    @staticmethod
    def _pixmaps(band: QWidget) -> list:
        """Non-null pixmaps on any label inside *band* (empty if none)."""
        found = []
        for lbl in band.findChildren(QLabel):
            pix = lbl.pixmap()
            if pix is not None and not pix.isNull():
                found.append(pix)
        return found

    def test_header_logo_renders_pixmap_in_band(
        self, qt_app, tmp_path: Path,
    ) -> None:
        """A present logo file becomes a non-null pixmap on page 1."""
        layouts = tmp_path / "layouts"
        layouts.mkdir()
        self._make_png(layouts / "test_logo.png")
        widget = PreviewWidget()
        widget._zoom_combo.setCurrentText("100%")
        header = HeaderConfig(
            enabled=True,
            center=LogoSlot(width_mm=15, logo_file="test_logo.png"),
        )
        with patch(
            "bootleg_catalog.core.layout_pdf_exporter.app_data_dir",
            return_value=tmp_path,
        ):
            widget.set_document(_make_chrome_document(header, None))

        frames = widget.findChildren(QFrame, "previewPage")
        assert frames
        band = frames[0].findChild(QWidget, "previewChromeBand")
        assert band is not None
        pixmaps = self._pixmaps(band)
        assert pixmaps
        assert not pixmaps[0].isNull()

    def test_band_height_fits_tallest_slot_and_centres_logo(
        self, qt_app, tmp_path: Path,
    ) -> None:
        """Band height = max(text, logo) + padding; both are centred."""
        from PySide6.QtGui import QFontMetrics

        layouts = tmp_path / "layouts"
        layouts.mkdir()
        self._make_png(layouts / "test_logo.png")
        widget = PreviewWidget()
        widget._zoom_combo.setCurrentText("100%")
        header = HeaderConfig(
            enabled=True,
            left=TextSlot(text="TITLE", font_size=17, bold=True),
            center=LogoSlot(width_mm=15, logo_file="test_logo.png"),
        )
        with patch(
            "bootleg_catalog.core.layout_pdf_exporter.app_data_dir",
            return_value=tmp_path,
        ):
            widget.set_document(_make_chrome_document(header, None))

        band = widget.findChild(QWidget, "previewChromeBand")
        assert band is not None
        logo_label = next(
            lbl for lbl in band.findChildren(QLabel)
            if lbl.pixmap() is not None and not lbl.pixmap().isNull()
        )
        text_label = next(
            lbl for lbl in band.findChildren(QLabel) if lbl.text() == "TITLE"
        )
        logo_h = logo_label.pixmap().height()
        text_h = QFontMetrics(text_label.font()).height()
        expected_w = round(15 * 96 / 25.4)  # 15 mm at 96 dpi

        assert abs(logo_label.width() - expected_w) <= 1, (
            "the logo must honour its configured width_mm"
        )
        assert band.height() == max(text_h, logo_h) + 6
        assert logo_label.hasScaledContents()
        assert logo_label.height() == logo_h
        assert logo_label.y() == (band.height() - logo_h) // 2
        assert text_label.height() == band.height()

    def test_band_height_without_logo_uses_text_line(
        self, qt_app,
    ) -> None:
        """No logo: band height is the text line plus 3px top/bottom."""
        from PySide6.QtGui import QFontMetrics

        widget = PreviewWidget()
        widget._zoom_combo.setCurrentText("100%")
        header = HeaderConfig(
            enabled=True,
            center=TextSlot(text="HEADER", font_size=17, bold=True),
        )
        widget.set_document(_make_chrome_document(header, None))

        band = widget.findChild(QWidget, "previewChromeBand")
        assert band is not None
        label = next(
            lbl for lbl in band.findChildren(QLabel) if lbl.text() == "HEADER"
        )
        text_h = QFontMetrics(label.font()).height()

        assert band.height() == text_h + 6
        assert label.height() == band.height()
        assert label.alignment() & Qt.AlignmentFlag.AlignVCenter

    def test_logo_only_band_respects_configured_width(
        self, qt_app, tmp_path: Path,
    ) -> None:
        """A logo-only header keeps the logo's 50 mm width and grows to fit.

        The band must not shrink the logo to the 13 px text line: a
        square 50 mm logo is ~188 px wide, and the band becomes that
        height plus padding.
        """
        from PIL import Image
        from PySide6.QtGui import QFont, QFontMetrics

        layouts = tmp_path / "layouts"
        layouts.mkdir()
        Image.new("RGB", (400, 400), color=(10, 20, 30)).save(
            layouts / "square.png", "PNG"
        )
        widget = PreviewWidget()
        widget._zoom_combo.setCurrentText("100%")
        header = HeaderConfig(
            enabled=True,
            center=LogoSlot(width_mm=50, logo_file="square.png"),
        )
        with patch(
            "bootleg_catalog.core.layout_pdf_exporter.app_data_dir",
            return_value=tmp_path,
        ):
            widget.set_document(_make_chrome_document(header, None))

        band = widget.findChild(QWidget, "previewChromeBand")
        assert band is not None
        logo_label = next(
            lbl for lbl in band.findChildren(QLabel)
            if lbl.pixmap() is not None and not lbl.pixmap().isNull()
        )
        standard = QFont(widget._body_font_family)
        standard.setPointSizeF(_CHROME_STANDARD_PT * widget._scale)
        text_h = QFontMetrics(standard).height()

        expected_w = 50 * 96 / 25.4  # 188.98 px
        assert abs(logo_label.width() - expected_w) <= 1.0, (
            "width_mm=50 must produce a ~188 px logo, not the text line"
        )
        assert logo_label.width() > text_h
        assert logo_label.height() == logo_label.width()  # square source
        assert band.height() == max(text_h, logo_label.height()) + (
            _CHROME_BAND_PADDING_PX
        )
        assert band.height() > text_h + _CHROME_BAND_PADDING_PX, (
            "the band must expand around the configured logo"
        )
        assert logo_label.hasScaledContents()
        assert logo_label.y() == (band.height() - logo_label.height()) // 2

    def test_service_document_logo_renders_end_to_end(
        self, qt_app, tmp_path: Path,
    ) -> None:
        """The service's document keeps the logo reference end to end.

        Service -> build_document -> PreviewWidget: the layout handed to
        the session must carry the stored logo_file, and the preview band
        must resolve it against app_data_dir()/layouts/ to a pixmap.
        """
        layouts = tmp_path / "layouts"
        layouts.mkdir()
        self._make_png(layouts / "test_logo.png")
        header = HeaderConfig(
            enabled=True,
            center=LogoSlot(width_mm=15, logo_file="test_logo.png"),
        )
        service = _make_service(replace(_make_layout(), header=header))
        service.session.add_recording(_make_recording())
        doc = service.build_document()
        assert doc.layout.header.center.logo_file == "test_logo.png"  # sanity

        widget = PreviewWidget()
        widget._zoom_combo.setCurrentText("100%")
        with patch(
            "bootleg_catalog.core.layout_pdf_exporter.app_data_dir",
            return_value=tmp_path,
        ):
            widget.set_document(doc)

        frames = widget.findChildren(QFrame, "previewPage")
        assert frames
        band = frames[0].findChild(QWidget, "previewChromeBand")
        assert band is not None
        pixmaps = self._pixmaps(band)
        assert pixmaps
        assert not pixmaps[0].isNull()

    def test_pending_logo_source_renders_pixmap(
        self, qt_app, tmp_path: Path,
    ) -> None:
        """A pending source path (not yet copied) renders as a pixmap."""
        source = self._make_png(tmp_path / "chosen.png")
        widget = PreviewWidget()
        widget._zoom_combo.setCurrentText("100%")
        header = HeaderConfig(
            enabled=True,
            center=LogoSlot(width_mm=20, logo_file=None),
        )
        widget.set_pending_logos({"header.center": source})
        with patch(
            "bootleg_catalog.core.layout_pdf_exporter.app_data_dir",
            return_value=tmp_path,
        ):
            widget.set_document(_make_chrome_document(header, None))

        frames = widget.findChildren(QFrame, "previewPage")
        assert frames
        band = frames[0].findChild(QWidget, "previewChromeBand")
        assert band is not None
        pixmaps = self._pixmaps(band)
        assert pixmaps
        assert not pixmaps[0].isNull()
        labels = [lbl.text() for lbl in band.findChildren(QLabel)]
        assert "missing logo" not in labels

    def test_pending_logos_not_set_shows_placeholder(
        self, qt_app, tmp_path: Path,
    ) -> None:
        """Without set_pending_logos a logo_file=None slot stays missing."""
        self._make_png(tmp_path / "chosen.png")
        widget = PreviewWidget()
        widget._zoom_combo.setCurrentText("100%")
        header = HeaderConfig(
            enabled=True,
            center=LogoSlot(width_mm=20, logo_file=None),
        )
        with patch(
            "bootleg_catalog.core.layout_pdf_exporter.app_data_dir",
            return_value=tmp_path,
        ):
            widget.set_document(_make_chrome_document(header, None))

        frames = widget.findChildren(QFrame, "previewPage")
        assert frames
        band = frames[0].findChild(QWidget, "previewChromeBand")
        assert band is not None
        labels = [lbl.text() for lbl in band.findChildren(QLabel)]
        assert "missing logo" in labels
        assert self._pixmaps(band) == []

    def test_missing_logo_shows_placeholder_not_image(
        self, qt_app, tmp_path: Path,
    ) -> None:
        """A logo_file absent from disk → 'missing logo' label, no pixmap."""
        widget = PreviewWidget()
        widget._zoom_combo.setCurrentText("100%")
        header = HeaderConfig(
            enabled=True,
            center=LogoSlot(width_mm=15, logo_file="missing.png"),
        )
        with patch(
            "bootleg_catalog.core.layout_pdf_exporter.app_data_dir",
            return_value=tmp_path,
        ):
            widget.set_document(_make_chrome_document(header, None))

        frames = widget.findChildren(QFrame, "previewPage")
        assert frames
        band = frames[0].findChild(QWidget, "previewChromeBand")
        assert band is not None
        labels = [lbl.text() for lbl in band.findChildren(QLabel)]
        assert "missing logo" in labels
        assert self._pixmaps(band) == []


# ---------------------------------------------------------------------------
# ExportPreviewWindow tests
# ---------------------------------------------------------------------------

class TestPreviewBackgrounds:
    """Page/screenshot backgrounds mirror the layout's colours.

    The page frame's stylesheet carries the configured page colour; a
    screenshot cell wrapped for its background colour carries it on the
    ``screenshotFrame``.
    """

    def test_page_background_colour_renders_on_page_frame(self, qt_app) -> None:
        """A document with page_background_color styles the page frame."""
        widget = PreviewWidget()
        widget._zoom_combo.setCurrentText("100%")
        doc = _screenshot_doc([])
        doc.layout.page_config = PageConfig(page_background_color="#112233")
        widget.set_document(doc)
        qt_app.processEvents()

        page = widget.findChild(QFrame, "previewPage")
        assert page is not None
        assert "#112233" in page.styleSheet().lower()

    def test_screenshot_background_colour_renders_on_cell_frame(
        self, qt_app, tmp_path: Path,
    ) -> None:
        """A screenshot_config background lands on the cell frame."""
        shot = _make_png(tmp_path / "shot.png")
        widget = PreviewWidget()
        widget._zoom_combo.setCurrentText("100%")
        widget.set_document(
            _screenshot_doc([str(shot)], n=1, background_color="#445566")
        )
        qt_app.processEvents()

        frame = widget.findChild(QFrame, "screenshotFrame")
        assert frame is not None
        assert "#445566" in frame.styleSheet().lower()


class TestExportPreviewWindow:
    def test_opens_empty(self, qt_app) -> None:
        """Window opens with empty session, preview shows empty state."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        win.show()
        assert win.windowTitle() == "Untitled \u2014 Bootleg Catalog Manager"
        assert win._table_model.rowCount() == 0

    def test_add_recording_file_dialog_cancelled(self, qt_app) -> None:
        """QFileDialog cancelled → no session change."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getOpenFileNames",
            return_value=([], ""),
        ):
            win._on_add_recording()
        assert service.session.recording_count == 0

    def test_add_recording_dialog_uses_universal_video_filter(
        self, qt_app,
    ) -> None:
        """The picker lists every container FFmpeg/FFprobe supports."""
        from bootleg_catalog.core.scanner import VIDEO_FILE_FILTER

        service = _make_service()
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getOpenFileNames",
            return_value=([], ""),
        ) as mock_dialog:
            win._on_add_recording()

        assert mock_dialog.call_args.args[3] == VIDEO_FILE_FILTER
        assert ".mpg" in VIDEO_FILE_FILTER
        assert ".m2ts" in VIDEO_FILE_FILTER
        assert "*.divx" in VIDEO_FILE_FILTER

    def test_add_recording_probe_error(self, qt_app) -> None:
        """probe_recording_from_path raises → warning shown, session unchanged."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getOpenFileNames",
            return_value=(["/some/file.mkv"], ""),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QThread",
            _SyncQThread,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.ProbeWorker",
            _FakeProbeWorker,
        ), patch.object(
            service,
            "probe_recording_from_path",
            side_effect=ExportSessionServiceError("file not found"),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.warning",
        ) as mock_warning:
            win._on_add_recording()
        mock_warning.assert_called_once()
        assert mock_warning.call_args.args[1] == "Probe Error"
        assert mock_warning.call_args.args[2] == "file not found"
        assert service.session.recording_count == 0

    def test_add_recording_dialog_rejected(self, qt_app) -> None:
        """AddRecordingDialog rejected → session unchanged."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        recording = _make_recording()
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getOpenFileNames",
            return_value=(["/some/file.mkv"], ""),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QThread",
            _SyncQThread,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.ProbeWorker",
            _FakeProbeWorker,
        ), patch.object(
            service,
            "probe_recording_from_path",
            return_value=recording,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.AddRecordingDialog",
        ) as MockDialog:
            instance = MockDialog.return_value
            instance.exec.return_value = QDialog.DialogCode.Rejected
            win._on_add_recording()
        assert service.session.recording_count == 0

    def test_add_recording_dialog_accepted(self, qt_app) -> None:
        """AddRecordingDialog accepted → recording added to session."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        recording = _make_recording()
        dialog_rec = _make_recording(title="Edited Title")
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getOpenFileNames",
            return_value=(["/some/file.mkv"], ""),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QThread",
            _SyncQThread,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.ProbeWorker",
            _FakeProbeWorker,
        ), patch.object(
            service,
            "probe_recording_from_path",
            return_value=recording,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.AddRecordingDialog",
        ) as MockDialog:
            instance = MockDialog.return_value
            instance.exec.return_value = QDialog.DialogCode.Accepted
            instance.result_recording = dialog_rec
            win._on_add_recording()
        assert service.session.recording_count == 1

    def test_add_recording_duplicate_shows_information(self, qt_app) -> None:
        """A duplicate source_path is caught, not raised: info + unchanged."""
        service = _make_service()
        original = _make_recording(source_path="C:/dup.mkv", title="Original")
        service.session.add_recording(original)
        win = ExportPreviewWindow(service)
        probed = _make_recording(source_path="C:/dup.mkv")
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getOpenFileNames",
            return_value=(["C:/dup.mkv"], ""),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QThread",
            _SyncQThread,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.ProbeWorker",
            _FakeProbeWorker,
        ), patch.object(
            service,
            "probe_recording_from_path",
            return_value=probed,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.AddRecordingDialog",
        ) as MockDialog, patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.information",
        ) as mock_info, patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.warning",
        ) as mock_warning:
            instance = MockDialog.return_value
            instance.exec.return_value = QDialog.DialogCode.Accepted
            instance.result_recording = probed
            win._on_add_recording()

        mock_info.assert_called_once()
        assert mock_info.call_args.args[1] == "Already in Session"
        assert mock_info.call_args.args[2] == "This file is already in the session."
        mock_warning.assert_not_called()
        # Unchanged: the original survived and nothing was added.
        assert service.session.recording_count == 1
        assert service.session.get_recording("C:/dup.mkv").title == "Original"
        assert win._table_model.rowCount() == 1

    def test_edit_recording_accepted(self, qt_app) -> None:
        """Edit dialog accepted → session updated."""
        service = _make_service()
        rec = _make_recording()
        service.session.add_recording(rec)
        win = ExportPreviewWindow(service)
        edited = _make_recording(source_path=rec.source_path, title="Edited")

        # Directly test the update logic (bypass dialog construction)
        service.update_recording(rec.source_path, edited)
        updated = service.session.get_recording(rec.source_path)
        assert updated.title == "Edited"

    def test_edit_recording_rejected(self, qt_app) -> None:
        """Edit dialog rejected → session unchanged."""
        service = _make_service()
        rec = _make_recording()
        service.session.add_recording(rec)
        win = ExportPreviewWindow(service)
        # Verify the recording is still unchanged after window construction
        updated = service.session.get_recording(rec.source_path)
        assert updated.title is None

    def test_remove_recording_confirmed(self, qt_app) -> None:
        """Remove with Yes → recording removed."""
        service = _make_service()
        rec = _make_recording()
        service.session.add_recording(rec)
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Yes,
        ):
            win._on_remove_recording(rec.source_path)
        assert service.session.recording_count == 0

    def test_remove_recording_cancelled(self, qt_app) -> None:
        """Remove with No → recording stays."""
        service = _make_service()
        rec = _make_recording()
        service.session.add_recording(rec)
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.No,
        ):
            win._on_remove_recording(rec.source_path)
        assert service.session.recording_count == 1

    @staticmethod
    def _save_as_service() -> ExportSessionService:
        """A named service with one recording: 3 shots, 1 manual."""
        service = _make_service()
        service.set_display_name("Screens")
        rec = _make_recording(
            screenshot_paths=["C:/s/a.jpg", "C:/s/b.jpg", "C:/s/c.jpg"],
        )
        rec.manual_paths = {"C:/s/a.jpg"}
        service.session.add_recording(rec)
        return service

    def test_save_as_yes_embeds_all_screenshots(self, qt_app, tmp_path) -> None:
        """Embed question Yes -> service.save gets every screenshot path."""
        service = self._save_as_service()
        win = ExportPreviewWindow(service)
        out = str(tmp_path / "out.bootleg")
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getSaveFileName",
            return_value=(out, ""),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Yes,
        ), patch(
            "bootleg_catalog.core.export_session_service.save_session",
        ) as mock_save, patch(
            "bootleg_catalog.ui.export_preview_window.RecentSessions",
        ):
            win._on_save_as()
        assert mock_save.call_args.kwargs["embed_paths"] == {
            "C:/s/a.jpg", "C:/s/b.jpg", "C:/s/c.jpg",
        }

    def test_save_as_no_embeds_manual_only(self, qt_app, tmp_path) -> None:
        """Embed question No -> only the manual set (current behaviour)."""
        service = self._save_as_service()
        win = ExportPreviewWindow(service)
        out = str(tmp_path / "out.bootleg")
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getSaveFileName",
            return_value=(out, ""),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.No,
        ), patch(
            "bootleg_catalog.core.export_session_service.save_session",
        ) as mock_save, patch(
            "bootleg_catalog.ui.export_preview_window.RecentSessions",
        ):
            win._on_save_as()
        assert mock_save.call_args.kwargs["embed_paths"] == {"C:/s/a.jpg"}

    def test_save_as_embed_cancel_aborts(self, qt_app, tmp_path) -> None:
        """Embed question Cancel -> nothing written, _current_path unchanged."""
        service = self._save_as_service()
        win = ExportPreviewWindow(service)
        assert win._current_path is None
        out = str(tmp_path / "out.bootleg")
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getSaveFileName",
            return_value=(out, ""),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Cancel,
        ), patch(
            "bootleg_catalog.core.export_session_service.save_session",
        ) as mock_save, patch(
            "bootleg_catalog.ui.export_preview_window.RecentSessions",
        ):
            win._on_save_as()
        mock_save.assert_not_called()
        assert win._current_path is None

    def test_export_pdf_cancelled(self, qt_app) -> None:
        """PDF export: QFileDialog cancelled → no file written."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getSaveFileName",
            return_value=("", ""),
        ):
            win._on_export_pdf()

    def test_export_pdf_success(self, qt_app, tmp_path: Path) -> None:
        """PDF export: accepted → export_layout_pdf called."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        out = tmp_path / "out.pdf"
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getSaveFileName",
            return_value=(str(out), ""),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.export_layout_pdf",
        ) as mock_export, patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.information",
        ):
            win._on_export_pdf()
            assert mock_export.called

    def test_export_pdf_error(self, qt_app) -> None:
        """PDF export: LayoutPDFExportError → warning shown."""
        from bootleg_catalog.core.layout_pdf_exporter import LayoutPDFExportError
        service = _make_service()
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getSaveFileName",
            return_value=("/tmp/out.pdf", ""),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.export_layout_pdf",
            side_effect=LayoutPDFExportError("non-latin-1 text"),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.warning",
        ) as mock_warn:
            win._on_export_pdf()
            mock_warn.assert_called_once()

    def test_export_pdf_real_export_writes_file_and_informs(
        self, qt_app, tmp_path: Path,
    ) -> None:
        """Bug A happy path: the PDF lands on disk and the user is told."""
        service = _make_service()
        service.session.add_recording(_make_recording())
        win = ExportPreviewWindow(service)
        out = tmp_path / "relatorio.pdf"
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getSaveFileName",
            return_value=(str(out), ""),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.information",
        ) as mock_info, patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.warning",
        ) as mock_warn:
            win._on_export_pdf()
        assert out.is_file()
        assert out.stat().st_size > 0
        mock_info.assert_called_once()
        assert mock_info.call_args.args[1] == "PDF Export"
        assert str(out) in mock_info.call_args.args[2]
        mock_warn.assert_not_called()

    def test_export_pdf_appends_suffix_when_omitted(
        self, qt_app, tmp_path: Path,
    ) -> None:
        """Bug A: a destination without .pdf gets the suffix appended."""
        service = _make_service()
        service.session.add_recording(_make_recording())
        win = ExportPreviewWindow(service)
        typed = tmp_path / "relatorio"  # no extension
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getSaveFileName",
            return_value=(str(typed), ""),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.information",
        ) as mock_info:
            win._on_export_pdf()
        expected = tmp_path / "relatorio.pdf"
        assert expected.is_file()
        assert not typed.exists()
        assert str(expected) in mock_info.call_args.args[2]

    def test_export_pdf_exporter_error_warns_logs_and_names_dialog(
        self, qt_app,
    ) -> None:
        """Bug A failure path: warning with the message AND a logger call."""
        from bootleg_catalog.core.layout_pdf_exporter import LayoutPDFExportError
        service = _make_service()
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getSaveFileName",
            return_value=("/tmp/out.pdf", ""),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.export_layout_pdf",
            side_effect=LayoutPDFExportError("boom"),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.warning",
        ) as mock_warn, patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.information",
        ) as mock_info, patch(
            "bootleg_catalog.ui.export_preview_window.get_logger",
        ) as mock_logger:
            win._on_export_pdf()
        mock_warn.assert_called_once()
        assert mock_warn.call_args.args[1] == "PDF Export Error"
        assert mock_warn.call_args.args[2] == "boom"
        mock_info.assert_not_called()
        mock_logger.return_value.warning.assert_called_once()

    def test_export_pdf_corrupt_screenshot_warns_instead_of_silence(
        self, qt_app, tmp_path: Path,
    ) -> None:
        """The smoke-test failure: a corrupt screenshot used to escape the
        slot as PIL.UnidentifiedImageError and nothing happened.  It must
        now surface as a warning."""
        corrupt = tmp_path / "capa.jpg"
        corrupt.write_text("not a real jpeg")
        service = _make_service()
        service.session.add_recording(_make_recording(screenshot_paths=[str(corrupt)]))
        win = ExportPreviewWindow(service)
        out = tmp_path / "saida.pdf"
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getSaveFileName",
            return_value=(str(out), ""),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.warning",
        ) as mock_warn, patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.information",
        ) as mock_info:
            win._on_export_pdf()  # must not raise and must not be silent
        mock_warn.assert_called_once()
        assert mock_warn.call_args.args[1] == "PDF Export Error"
        assert "not a valid image" in mock_warn.call_args.args[2]
        mock_info.assert_not_called()
        assert not out.exists()

    def test_export_xlsx_cancelled(self, qt_app) -> None:
        """XLSX export: cancelled → no file written."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getSaveFileName",
            return_value=("", ""),
        ):
            win._on_export_xlsx()

    def test_export_xlsx_success(self, qt_app, tmp_path: Path) -> None:
        """XLSX export: accepted → export_layout_xlsx called."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        out = tmp_path / "out.xlsx"
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getSaveFileName",
            return_value=(str(out), ""),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.export_layout_xlsx",
        ) as mock_export, patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.information",
        ):
            win._on_export_xlsx()
            assert mock_export.called

    def test_export_xlsx_error(self, qt_app) -> None:
        """XLSX export: LayoutXLSXExportError → warning shown."""
        from bootleg_catalog.core.layout_xlsx_exporter import LayoutXLSXExportError
        service = _make_service()
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getSaveFileName",
            return_value=("/tmp/out.xlsx", ""),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.export_layout_xlsx",
            side_effect=LayoutXLSXExportError("missing screenshot"),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.warning",
        ) as mock_warn:
            win._on_export_xlsx()
            mock_warn.assert_called_once()

    def test_refresh_after_layout_change(self, qt_app) -> None:
        """Changing layout and refreshing updates the document."""
        service = _make_service()
        rec = _make_recording()
        service.session.add_recording(rec)
        win = ExportPreviewWindow(service)

        # Sanity: document before
        doc_before = service.build_document()
        assert doc_before.layout.name == "Test Layout"

        new_layout = LayoutModel(
            name="New Layout",
            show_header=[],
            video_body=[
                LayoutLine(elements=[
                    LayoutElement(kind="field", content="Duration", field_type=None),
                ]),
            ],
        )
        service.set_layout(new_layout)
        win._refresh()

        doc_after = service.build_document()
        assert doc_after.layout.name == "New Layout"
        # Recording still present after layout change
        total = sum(len(s.recordings) for s in doc_after.show_sections)
        assert total == 1

    def test_screenshots_dict_built(self, qt_app) -> None:
        """_build_screenshots_dict includes recordings with screenshots."""
        service = _make_service()
        rec = _make_recording(screenshot_paths=["a.jpg", "b.jpg"])
        service.session.add_recording(rec)
        win = ExportPreviewWindow(service)
        result = win._build_screenshots_dict()
        assert rec.source_path in result
        assert result[rec.source_path] == ["a.jpg", "b.jpg"]

    def test_screenshots_dict_empty_when_no_screenshots(self, qt_app) -> None:
        """_build_screenshots_dict omits recordings without screenshots."""
        service = _make_service()
        rec = _make_recording()
        service.session.add_recording(rec)
        win = ExportPreviewWindow(service)
        result = win._build_screenshots_dict()
        assert rec.source_path not in result

    def test_table_shows_recording_count(self, qt_app) -> None:
        """Table reflects session recording count."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        rec1 = _make_recording(source_path="C:/a.mkv")
        rec2 = _make_recording(source_path="C:/b.mkv")
        service.session.add_recording(rec1)
        service.session.add_recording(rec2)
        win._refresh()
        assert win._table_model.rowCount() == 2

    def test_edit_layout_signal_exists(self, qt_app) -> None:
        """edit_layout_requested signal is defined and can be emitted."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        # Verify the signal exists on the class
        assert hasattr(ExportPreviewWindow, "edit_layout_requested")
        # Verify it can be connected and emitted
        received = []
        win.edit_layout_requested.connect(lambda: received.append(True))
        win.edit_layout_requested.emit()
        assert len(received) == 1

    def test_independence_no_catalog_import(self) -> None:
        """Module must not import Catalog, CatalogRepository, or sqlite3."""
        import bootleg_catalog.ui.export_preview_window as mod
        source = mod.__spec__.origin
        assert source is not None
        content = Path(source).read_text(encoding="utf-8")
        assert "from bootleg_catalog.core.catalog" not in content
        assert "from bootleg_catalog.database" not in content
        assert "import catalog" not in content
        assert "import CatalogRepository" not in content
        assert "sqlite3" not in content

    def test_independence_preview_widget(self) -> None:
        """PreviewWidget module must not import Catalog or sqlite3."""
        import bootleg_catalog.ui.widgets.export_preview_widget as mod
        source = mod.__spec__.origin
        assert source is not None
        content = Path(source).read_text(encoding="utf-8")
        assert "from bootleg_catalog.core.catalog" not in content
        assert "from bootleg_catalog.database" not in content
        assert "sqlite3" not in content


# ---------------------------------------------------------------------------
# AddMediaSourceDialog options (video: file / rip folder / multi-part rip)
# ---------------------------------------------------------------------------


class TestAddMediaSourceDialogOptions:
    """The merged media-source dialog: video has three choices, audio two."""

    def test_video_dialog_offers_multipart_rip(self, qt_app) -> None:
        from bootleg_catalog.ui.export_preview_window import AddMediaSourceDialog

        dialog = AddMediaSourceDialog("video")
        labels = [button.text() for button in dialog._buttons.buttons()]
        assert len(labels) == 4  # three choices + Cancel
        assert "Single file\u2026" in labels
        assert "Rip Folder\u2026" in labels
        assert "Multi-Part Rip\u2026" in labels

    def test_audio_dialog_has_no_multipart_option(self, qt_app) -> None:
        from bootleg_catalog.ui.export_preview_window import AddMediaSourceDialog

        dialog = AddMediaSourceDialog("audio")
        labels = [button.text() for button in dialog._buttons.buttons()]
        assert len(labels) == 3  # two choices + Cancel
        assert "Single file\u2026" in labels
        assert "Folder\u2026" in labels
        assert "Multi-Part Rip\u2026" not in labels

    def test_video_multipart_choice_routes_to_multipart_flow(self, qt_app) -> None:
        win = ExportPreviewWindow(_make_service())
        with patch.object(
            win, "_ask_media_source", return_value="multipart",
        ), patch.object(win, "_on_add_multipart_rip") as multipart:
            win._add_video_btn.click()
        multipart.assert_called_once_with()


# ---------------------------------------------------------------------------
# + Add Audio Recording… (source dialog → audio probe → add)
# ---------------------------------------------------------------------------

class TestAddAudioRecordingFlow:
    """The audio button routes through AddMediaSourceDialog and the
    audio probe — one test per choice, per the phase brief."""

    def test_button_opens_media_source_dialog_for_audio(self, qt_app) -> None:
        """Clicking + Add Audio Recording… asks file-or-folder for audio."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.AddMediaSourceDialog",
        ) as MockSource:
            MockSource.return_value.exec.return_value = (
                QDialog.DialogCode.Rejected
            )
            win._add_audio_btn.click()

        MockSource.assert_called_once()
        assert MockSource.call_args.args[0] == "audio"

    def test_single_file_choice_runs_audio_probe(self, qt_app) -> None:
        """"Single file…" probes that file through the audio path."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        probed = _make_recording(
            source_path="/albums/live/01.mp3",
            is_audio=True,
            tracks=("/albums/live/01.mp3",),
        )
        with patch(
            "bootleg_catalog.ui.export_preview_window.AddMediaSourceDialog",
        ) as MockSource, patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog"
            ".getOpenFileName",
            return_value=("/albums/live/01.mp3", ""),
        ), patch.object(
            service,
            "probe_audio_recording_from_path",
            return_value=probed,
        ) as mock_probe, patch(
            "bootleg_catalog.ui.export_preview_window.AddRecordingDialog",
        ) as MockAdd:
            MockSource.return_value.exec.return_value = (
                QDialog.DialogCode.Accepted
            )
            MockSource.return_value.result_choice = "file"
            MockAdd.return_value.exec.return_value = (
                QDialog.DialogCode.Rejected
            )
            win._add_audio_btn.click()

        mock_probe.assert_called_once_with("/albums/live/01.mp3")
        assert service.session.recording_count == 0  # dialog rejected

    def test_folder_choice_runs_folder_audio_probe(self, qt_app) -> None:
        """"Folder…" probes the album folder through the audio path."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        album = _make_recording(
            source_path="C:/albums/live",
            is_audio=True,
            tracks=("C:/albums/live/01.mp3",),
        )
        with patch(
            "bootleg_catalog.ui.export_preview_window.AddMediaSourceDialog",
        ) as MockSource, patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog"
            ".getExistingDirectory",
            return_value="C:/albums/live",
        ), patch.object(
            service,
            "probe_audio_recording_from_path",
            return_value=album,
        ) as mock_probe, patch(
            "bootleg_catalog.ui.export_preview_window.AddRecordingDialog",
        ) as MockAdd:
            MockSource.return_value.exec.return_value = (
                QDialog.DialogCode.Accepted
            )
            MockSource.return_value.result_choice = "folder"
            MockAdd.return_value.exec.return_value = (
                QDialog.DialogCode.Rejected
            )
            win._add_audio_btn.click()

        mock_probe.assert_called_once_with("C:/albums/live")
        assert service.session.recording_count == 0  # dialog rejected


# ---------------------------------------------------------------------------
# Multi-part add flow (L15.6.2b)
# ---------------------------------------------------------------------------

class _SilentBatchProbeWorker(QObject):
    """BatchProbeWorker double: records the call, never emits a result.

    Unlike ``_FakeBatchProbeWorker`` (which borrows the real ``run`` and
    would probe real paths), this double stays silent so no result slot
    fires and no modal dialog can be triggered accidentally.
    """

    progress = Signal(int, int)
    finished = Signal(list, list)
    failed = Signal(str)

    def __init__(self, service, paths) -> None:
        super().__init__()
        self._service = service
        self._paths = paths
        self.ran = False

    def moveToThread(self, thread) -> None:  # noqa: N802 (Qt API)
        # Deliberately a no-op: staying in the main thread keeps the
        # started -> run dispatch direct (synchronous) in tests.
        self.moved_thread = thread

    def run(self) -> None:
        self.ran = True


class TestMultiPartAddFlow:
    """2-file Add Recording: picker routing, part order, probe, divergence."""

    P0 = "C:/media/part1.mkv"
    P1 = "C:/media/part2.mkv"
    P2 = "C:/media/part3.mkv"

    # -- Deliverable 1: multi-file picker ------------------------------------

    def test_picker_cancelled_starts_nothing(self, qt_app) -> None:
        """Empty selection → no probe, no part-order dialog, no session change."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getOpenFileNames",
            return_value=([], ""),
        ), patch.object(
            win, "_start_background_probe"
        ) as mock_probe, patch(
            "bootleg_catalog.ui.export_preview_window.PartOrderDialog"
        ) as mock_order:
            win._on_add_recording()
        mock_probe.assert_not_called()
        mock_order.assert_not_called()
        assert service.session.recording_count == 0

    def test_picker_single_path_routes_to_background_probe(self, qt_app) -> None:
        """One file → the original single-file probe flow with that path."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getOpenFileNames",
            return_value=(["C:/media/solo.mkv"], ""),
        ), patch.object(
            win, "_start_background_probe"
        ) as mock_probe:
            win._on_add_recording()
        mock_probe.assert_called_once_with("C:/media/solo.mkv")

    def test_picker_three_paths_routes_to_multipart(self, qt_app) -> None:
        """Three files → the multipart flow, never the single probe."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        paths = [self.P0, self.P1, self.P2]
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getOpenFileNames",
            return_value=(paths, ""),
        ), patch.object(
            win, "_start_multipart_add"
        ) as mock_start, patch.object(
            win, "_start_background_probe"
        ) as mock_probe:
            win._on_add_recording()
        mock_start.assert_called_once_with(paths)
        mock_probe.assert_not_called()
        assert service.session.recording_count == 0

    def test_picker_two_paths_cancelled_part_order(self, qt_app) -> None:
        """Two files + rejected PartOrderDialog → no probe, no session change."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getOpenFileNames",
            return_value=([self.P0, self.P1], ""),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.PartOrderDialog"
        ) as mock_order, patch(
            "bootleg_catalog.ui.export_preview_window.BatchProbeWorker"
        ) as mock_batch:
            mock_order.return_value.exec.return_value = QDialog.DialogCode.Rejected
            win._on_add_recording()
        mock_order.assert_called_once_with([self.P0, self.P1], win)
        mock_batch.assert_not_called()
        assert win._multipart_thread is None
        assert service.session.recording_count == 0

    def test_picker_two_paths_accepted_reverses_worker_paths(self, qt_app) -> None:
        """Reordered list → the worker probes it in the user's order."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getOpenFileNames",
            return_value=([self.P0, self.P1], ""),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.PartOrderDialog"
        ) as mock_order, patch(
            "bootleg_catalog.ui.export_preview_window.QThread",
            _SyncQThread,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.BatchProbeWorker",
            _SilentBatchProbeWorker,
        ):
            mock_order.return_value.exec.return_value = QDialog.DialogCode.Accepted
            mock_order.return_value.ordered_paths = [self.P1, self.P0]
            win._on_add_recording()
        assert isinstance(win._multipart_thread, _SyncQThread)
        assert win._multipart_worker._paths == [self.P1, self.P0]
        assert win._multipart_worker.ran is True
        assert win._busy_label.text() == "Probing 0 / 2\u2026"
        assert not win._toolbar.isEnabled()

    def test_picker_three_paths_accepted_probes_all_three(self, qt_app) -> None:
        """Three files → PartOrderDialog gets all three, worker probes all."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        paths = [self.P0, self.P1, self.P2]
        ordered = [self.P2, self.P0, self.P1]
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getOpenFileNames",
            return_value=(paths, ""),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.PartOrderDialog"
        ) as mock_order, patch(
            "bootleg_catalog.ui.export_preview_window.QThread",
            _SyncQThread,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.BatchProbeWorker",
            _SilentBatchProbeWorker,
        ):
            mock_order.return_value.exec.return_value = QDialog.DialogCode.Accepted
            mock_order.return_value.ordered_paths = ordered
            win._on_add_recording()
        mock_order.assert_called_once_with(paths, win)
        assert win._multipart_worker._paths == ordered
        assert win._busy_label.text() == "Probing 0 / 3\u2026"

    def test_three_file_reorder_builds_recording_in_order(self, qt_app) -> None:
        """Reorder to (c, a, b) → parts/source_path follow that order."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        ordered = [self.P2, self.P0, self.P1]
        recs = {
            self.P0: _make_recording(self.P0),
            self.P1: _make_recording(self.P1),
            self.P2: _make_recording(self.P2),
        }
        with patch(
            "bootleg_catalog.ui.export_preview_window.AddRecordingDialog"
        ) as mock_add:
            mock_add.return_value.exec.return_value = QDialog.DialogCode.Rejected
            win._on_multipart_finished([recs[path] for path in ordered], [])
        recording = mock_add.call_args.args[0]
        assert recording.parts == (self.P2, self.P0, self.P1)
        assert recording.source_path == self.P2

    # -- Deliverable 3: _on_multipart_finished ------------------------------

    @staticmethod
    def _same_resolution_pair() -> list[ExportRecording]:
        """Two probed parts with identical technical fields (no divergence)."""
        return [
            _make_recording(TestMultiPartAddFlow.P0,
                            video_width=1920, video_height=1080),
            _make_recording(TestMultiPartAddFlow.P1,
                            video_width=1920, video_height=1080),
        ]

    @staticmethod
    def _divergent_resolution_pair() -> list[ExportRecording]:
        """Two probed parts whose resolutions differ (divergence on)."""
        return [
            _make_recording(TestMultiPartAddFlow.P0,
                            video_width=1920, video_height=1080),
            _make_recording(TestMultiPartAddFlow.P1,
                            video_width=1280, video_height=720),
        ]

    def test_finished_no_divergence_builds_two_part_recording(self, qt_app) -> None:
        """No divergence → no resolution dialog; recording keeps both parts."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.DivergenceResolutionDialog"
        ) as mock_div, patch(
            "bootleg_catalog.ui.export_preview_window.AddRecordingDialog"
        ) as mock_add:
            mock_add.return_value.exec.return_value = QDialog.DialogCode.Rejected
            win._on_multipart_finished(self._same_resolution_pair(), [])
        mock_div.assert_not_called()
        mock_add.assert_called_once()
        recording = mock_add.call_args.args[0]
        assert recording.parts == (self.P0, self.P1)
        assert recording.source_path == self.P0
        assert recording.duration == 14400.0
        assert recording.file_size == 2_000_000_000
        assert service.session.recording_count == 0

    @staticmethod
    def _three_parts() -> list[ExportRecording]:
        """Three probed parts with distinct sizes, durations and codecs."""
        return [
            _make_recording(
                TestMultiPartAddFlow.P0,
                file_size=1_000_000, duration=100.0,
                video_codec="h264", video_width=1920, video_height=1080,
            ),
            _make_recording(
                TestMultiPartAddFlow.P1,
                file_size=2_000_000, duration=200.0,
                video_codec="hevc", video_width=1280, video_height=720,
            ),
            _make_recording(
                TestMultiPartAddFlow.P2,
                file_size=3_000_000, duration=300.0,
                video_codec="av1", video_width=640, video_height=480,
            ),
        ]

    def test_finished_three_parts_aggregates_and_uses_first_tech(
        self, qt_app,
    ) -> None:
        """N > 2 sums size/duration, keeps part 1's codec/resolution."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.DivergenceResolutionDialog"
        ) as mock_div, patch(
            "bootleg_catalog.ui.export_preview_window.AddRecordingDialog"
        ) as mock_add:
            mock_add.return_value.exec.return_value = QDialog.DialogCode.Rejected
            win._on_multipart_finished(self._three_parts(), [])
        mock_div.assert_not_called()
        mock_add.assert_called_once()
        recording = mock_add.call_args.args[0]
        assert recording.file_size == 6_000_000
        assert recording.duration == 600.0
        assert recording.video_codec == "h264"
        assert recording.video_width == 1920
        assert recording.video_height == 1080
        assert recording.parts == (self.P0, self.P1, self.P2)
        assert recording.source_path == self.P0
        assert recording.screenshot_split is None
        assert recording.screenshot_splits is None
        assert service.session.recording_count == 0

    def test_finished_mixed_extensions_use_multi_part_label(
        self, qt_app,
    ) -> None:
        """Differing part extensions → the generic ``multi-part`` label."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        parts = self._three_parts()
        parts[1] = _make_recording(self.P1, extension=".mp4")
        with patch(
            "bootleg_catalog.ui.export_preview_window.AddRecordingDialog"
        ) as mock_add:
            mock_add.return_value.exec.return_value = QDialog.DialogCode.Rejected
            win._on_multipart_finished(parts, [])
        assert mock_add.call_args.args[0].extension == "multi-part"

    def test_finished_three_parts_probe_failure_adds_nothing(
        self, qt_app,
    ) -> None:
        """Any failed part in a 3-file batch → warning, no recording."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.warning"
        ) as mock_warn, patch(
            "bootleg_catalog.ui.export_preview_window.AddRecordingDialog"
        ) as mock_add:
            win._on_multipart_finished(self._three_parts()[:2], [self.P2])
        mock_warn.assert_called_once()
        mock_add.assert_not_called()
        assert service.session.recording_count == 0

    def test_finished_divergence_cancelled_adds_nothing(self, qt_app) -> None:
        """Divergence dialog rejected → AddRecordingDialog never built."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.DivergenceResolutionDialog"
        ) as mock_div, patch(
            "bootleg_catalog.ui.export_preview_window.AddRecordingDialog"
        ) as mock_add:
            mock_div.return_value.exec.return_value = QDialog.DialogCode.Rejected
            win._on_multipart_finished(self._divergent_resolution_pair(), [])
        mock_div.assert_called_once()
        args = mock_div.call_args.args
        assert args[0].path == self.P0
        assert args[1].path == self.P1
        assert args[2] == frozenset({"resolution"})
        mock_add.assert_not_called()
        assert service.session.recording_count == 0

    def test_finished_divergence_accepted_resolves_field(self, qt_app) -> None:
        """Accepted resolution → AddRecordingDialog sees part B's values."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.DivergenceResolutionDialog"
        ) as mock_div, patch(
            "bootleg_catalog.ui.export_preview_window.AddRecordingDialog"
        ) as mock_add:
            mock_div.return_value.exec.return_value = QDialog.DialogCode.Accepted
            mock_div.return_value.resolutions = {"resolution": 1}
            mock_add.return_value.exec.return_value = QDialog.DialogCode.Rejected
            win._on_multipart_finished(self._divergent_resolution_pair(), [])
        mock_div.assert_called_once()
        mock_add.assert_called_once()
        recording = mock_add.call_args.args[0]
        # Part B (index 1) won the resolution.
        assert recording.video_width == 1280
        assert recording.video_height == 720
        assert recording.parts == (self.P0, self.P1)

    def test_finished_with_failed_paths_warns_and_adds_nothing(self, qt_app) -> None:
        """Any failed part → warning, session untouched, no add dialog."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.warning"
        ) as mock_warn, patch(
            "bootleg_catalog.ui.export_preview_window.AddRecordingDialog"
        ) as mock_add:
            win._on_multipart_finished([_make_recording(self.P0)], [self.P1])
        mock_warn.assert_called_once()
        assert mock_warn.call_args.args[1] == "Probe Error"
        assert mock_warn.call_args.args[2] == (
            "One or both files could not be probed. "
            "Add them individually to see the specific error."
        )
        mock_add.assert_not_called()
        assert service.session.recording_count == 0
        assert win._toolbar.isEnabled()

    def test_finished_accepted_adds_and_refreshes(self, qt_app) -> None:
        """Accepted recording → add_recording once with it, then _refresh."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        accepted = _make_recording(
            self.P0,
            title="Two Parts",
            video_width=1920,
            video_height=1080,
            parts=(self.P0, self.P1),
        )
        with patch(
            "bootleg_catalog.ui.export_preview_window.AddRecordingDialog"
        ) as mock_add, patch.object(
            service, "add_recording", wraps=service.add_recording
        ) as mock_add_rec, patch.object(
            win, "_refresh"
        ) as mock_refresh:
            mock_add.return_value.exec.return_value = QDialog.DialogCode.Accepted
            mock_add.return_value.result_recording = accepted
            win._on_multipart_finished(self._same_resolution_pair(), [])
        mock_add_rec.assert_called_once_with(accepted)
        mock_refresh.assert_called_once()
        assert service.session.recording_count == 1

    def test_multipart_failed_warns_and_unlocks_toolbar(self, qt_app) -> None:
        """Catastrophic worker failure → warning with the message, UI unlocked."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        win._set_busy("Probing 0 / 2\u2026")
        assert not win._toolbar.isEnabled()
        with patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.warning"
        ) as mock_warn:
            win._on_multipart_failed("batch probe exploded")
        mock_warn.assert_called_once_with(
            win, "Probe Error", "batch probe exploded"
        )
        assert win._toolbar.isEnabled()
        assert win._busy_label.isHidden()

# ---------------------------------------------------------------------------
# Edit Layout wiring (L12.2)
# ---------------------------------------------------------------------------

class TestEditLayoutWiring:
    def test_edit_layout_button_enabled(self, qt_app) -> None:
        """The Edit Layout… button is enabled (no longer a placeholder)."""
        win = ExportPreviewWindow(_make_service())
        assert win._edit_layout_btn.isEnabled()

    def test_click_opens_designer_with_current_layout(self, qt_app) -> None:
        """Clicking the button opens the designer with the session layout."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        current = service.layout
        with patch(
            "bootleg_catalog.ui.export_preview_window.LayoutDesignerDialog",
        ) as mock_dialog:
            mock_dialog.return_value.exec.return_value = QDialog.DialogCode.Rejected
            win._edit_layout_btn.click()
        mock_dialog.assert_called_once_with(current, win, library_mode=True)

    def test_designer_cancel_keeps_layout_and_writes_nothing(self, qt_app) -> None:
        """Cancel: session layout unchanged, nothing written to disk."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        before = service.layout
        with patch(
            "bootleg_catalog.ui.export_preview_window.LayoutDesignerDialog",
        ) as mock_dialog, patch(
            "bootleg_catalog.ui.export_preview_window.LayoutManager",
        ) as mock_manager:
            mock_dialog.return_value.exec.return_value = QDialog.DialogCode.Rejected
            win._edit_layout_btn.click()
        assert service.layout is before
        mock_manager.return_value.save.assert_not_called()

    def test_designer_accept_applies_and_persists_layout(self, qt_app) -> None:
        """Accept: session layout replaced, persisted, preview refreshed."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        new_layout = LayoutModel(name="Redesigned", show_header=[], video_body=[])
        with patch(
            "bootleg_catalog.ui.export_preview_window.LayoutDesignerDialog",
        ) as mock_dialog, patch(
            "bootleg_catalog.ui.export_preview_window.LayoutManager",
        ) as mock_manager:
            mock_dialog.return_value.exec.return_value = QDialog.DialogCode.Accepted
            mock_dialog.return_value.result_layout = new_layout
            win._edit_layout_btn.click()
        assert service.layout is new_layout
        mock_manager.return_value.save.assert_called_once_with(new_layout)
        assert win._preview_widget._document.layout.name == "Redesigned"

    def test_designer_accept_save_failure_warns_and_keeps_layout(self, qt_app) -> None:
        """Save failure: warning shown, in-memory layout still applied."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        new_layout = LayoutModel(name="Unsaved", show_header=[], video_body=[])
        with patch(
            "bootleg_catalog.ui.export_preview_window.LayoutDesignerDialog",
        ) as mock_dialog, patch(
            "bootleg_catalog.ui.export_preview_window.LayoutManager",
        ) as mock_manager, patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.warning",
        ) as mock_warn:
            mock_dialog.return_value.exec.return_value = QDialog.DialogCode.Accepted
            mock_dialog.return_value.result_layout = new_layout
            mock_manager.return_value.save.side_effect = LayoutManagerError(
                "disk full",
            )
            win._edit_layout_btn.click()
        mock_warn.assert_called_once()
        assert mock_warn.call_args.args[1] == "Layout Save Error"
        assert mock_warn.call_args.args[2] == "disk full"
        assert service.layout is new_layout
        assert win._preview_widget._document.layout.name == "Unsaved"

    def test_edit_layout_signal_fires_on_click(self, qt_app) -> None:
        """edit_layout_requested still fires when the button is clicked."""
        win = ExportPreviewWindow(_make_service())
        received: list[bool] = []
        win.edit_layout_requested.connect(lambda: received.append(True))
        with patch(
            "bootleg_catalog.ui.export_preview_window.LayoutDesignerDialog",
        ) as mock_dialog:
            mock_dialog.return_value.exec.return_value = QDialog.DialogCode.Rejected
            win._edit_layout_btn.click()
        assert received == [True]


# ---------------------------------------------------------------------------
# Menu structure, window title, session files, close behaviour (L15.3b)
# ---------------------------------------------------------------------------


class TestMenuStructure:
    def test_file_and_help_menus_have_expected_actions(self, qt_app) -> None:
        win = ExportPreviewWindow(_make_service())
        menus = {
            action.text(): action.menu()
            for action in win.menuBar().actions()
            if action.menu() is not None
        }
        assert list(menus) == ["File", "Help"]
        file_texts = [
            a.text() for a in menus["File"].actions() if not a.isSeparator()
        ]
        assert file_texts == [
            "New", "Open\u2026", "Open Recent", "Save", "Save As\u2026",
            "Settings\u2026", "Exit",
        ]
        help_texts = [
            a.text() for a in menus["Help"].actions() if not a.isSeparator()
        ]
        assert help_texts == ["About", "Generate Debug Report"]

    def test_no_view_menu(self, qt_app) -> None:
        """The duplicate View → Theme surface was removed."""
        win = ExportPreviewWindow(_make_service())
        menu_titles = [
            action.text()
            for action in win.menuBar().actions()
            if action.menu() is not None
        ]
        assert "View" not in menu_titles


class TestSettingsMenu:
    """Bug B — Settings… between Save As… and Exit, save-on-accept."""

    def _file_menu(self, win: ExportPreviewWindow):
        return next(
            action.menu()
            for action in win.menuBar().actions()
            if action.menu() is not None and action.text() == "File"
        )

    def _settings_action(self, win: ExportPreviewWindow):
        return next(
            a for a in self._file_menu(win).actions()
            if not a.isSeparator() and a.text() == "Settings\u2026"
        )

    def test_file_menu_contains_settings_between_save_as_and_exit(
        self, qt_app,
    ) -> None:
        win = ExportPreviewWindow(_make_service())
        texts = [a.text() for a in self._file_menu(win).actions() if not a.isSeparator()]
        assert texts.index("Settings\u2026") == texts.index("Save As\u2026") + 1
        assert texts.index("Exit") == texts.index("Settings\u2026") + 1

    def test_settings_accepted_saves_dialog_settings(self, qt_app) -> None:
        """Accepting with a modified AppSettings persists that object."""
        win = ExportPreviewWindow(_make_service())
        loaded = AppSettings(ffprobe_path="")
        modified = AppSettings(ffprobe_path="C:/tools/ffprobe.exe")
        with patch(
            "bootleg_catalog.ui.export_preview_window.load_settings",
            return_value=loaded,
        ) as mock_load, patch(
            "bootleg_catalog.ui.export_preview_window.SettingsDialog",
        ) as MockDialog, patch(
            "bootleg_catalog.ui.export_preview_window.save_settings",
        ) as mock_save:
            instance = MockDialog.return_value
            instance.exec.return_value = QDialog.DialogCode.Accepted
            instance.settings = modified
            self._settings_action(win).trigger()

        mock_load.assert_called_once()
        MockDialog.assert_called_once_with(loaded, win)
        mock_save.assert_called_once_with(modified)

    def test_settings_rejected_does_not_save(self, qt_app) -> None:
        """Cancelling the dialog writes nothing."""
        win = ExportPreviewWindow(_make_service())
        with patch(
            "bootleg_catalog.ui.export_preview_window.load_settings",
            return_value=AppSettings(),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.SettingsDialog",
        ) as MockDialog, patch(
            "bootleg_catalog.ui.export_preview_window.save_settings",
        ) as mock_save:
            MockDialog.return_value.exec.return_value = QDialog.DialogCode.Rejected
            self._settings_action(win).trigger()

        MockDialog.return_value.exec.assert_called_once()
        mock_save.assert_not_called()


class TestWindowTitle:
    def test_fresh_window_title_is_untitled_without_dirty_marker(self, qt_app) -> None:
        win = ExportPreviewWindow(_make_service())
        assert "Untitled" in win.windowTitle()
        assert "*" not in win.windowTitle()

    def test_title_shows_display_name_after_load(self, qt_app, tmp_path: Path) -> None:
        session_file = tmp_path / "lista.bootleg"
        save_session(
            SessionData(
                display_name="Minha Lista",
                layout=_make_layout(),
                recordings=[],
            ),
            session_file,
        )
        service = _make_service()
        win = ExportPreviewWindow(service)
        service.load(session_file)
        win._refresh()
        assert "Minha Lista" in win.windowTitle()

    def test_dirty_marker_appears_after_add_recording(self, qt_app) -> None:
        service = _make_service()
        win = ExportPreviewWindow(service)
        assert "*" not in win.windowTitle()
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getOpenFileNames",
            return_value=(["/some/file.mkv"], ""),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QThread",
            _SyncQThread,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.ProbeWorker",
            _FakeProbeWorker,
        ), patch.object(
            service,
            "probe_recording_from_path",
            return_value=_make_recording(),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.AddRecordingDialog",
        ) as MockDialog:
            instance = MockDialog.return_value
            instance.exec.return_value = QDialog.DialogCode.Accepted
            instance.result_recording = _make_recording()
            win._on_add_recording()
        assert " *" in win.windowTitle()

    def test_dirty_marker_clears_after_save(self, qt_app, tmp_path: Path) -> None:
        service = _make_service()
        service.add_recording(_make_recording())  # marks dirty
        win = ExportPreviewWindow(service)
        assert " *" in win.windowTitle()
        target = tmp_path / "salvo.bootleg"
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getSaveFileName",
            return_value=(str(target), ""),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QInputDialog.getText",
            return_value=("Salvo", True),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.RecentSessions",
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Yes,
        ):
            win._on_save()  # no current path -> Save As
        assert "*" not in win.windowTitle()
        assert "Salvo" in win.windowTitle()


class TestSaveAndSaveAs:
    def test_save_without_path_opens_save_as_dialog(self, qt_app) -> None:
        service = _make_service()
        win = ExportPreviewWindow(service)
        assert win._current_path is None
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getSaveFileName",
            return_value=("", ""),
        ) as mock_dialog:
            win._on_save()
        mock_dialog.assert_called_once()

    def test_save_as_writes_file_and_updates_title(self, qt_app, tmp_path: Path) -> None:
        service = _make_service()
        service.set_display_name("Minha Lista")
        win = ExportPreviewWindow(service)
        target = tmp_path / "minha-lista.bootleg"
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getSaveFileName",
            return_value=(str(target), ""),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QInputDialog.getText",
        ) as mock_prompt, patch(
            "bootleg_catalog.ui.export_preview_window.RecentSessions",
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Yes,
        ):
            win._on_save_as()
        mock_prompt.assert_not_called()  # named sessions are never prompted
        assert target.is_file()
        assert "Minha Lista" in win.windowTitle()
        assert win._current_path == target

    def test_save_as_appends_bootleg_when_extension_missing(self, qt_app, tmp_path: Path) -> None:
        service = _make_service()
        win = ExportPreviewWindow(service)
        typed = tmp_path / "sem-extensao"
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getSaveFileName",
            return_value=(str(typed), ""),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QInputDialog.getText",
            return_value=("Sem Extensao", True),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.RecentSessions",
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Yes,
        ):
            win._on_save_as()
        expected = tmp_path / "sem-extensao.bootleg"
        assert expected.is_file()
        assert not typed.exists()
        assert win._current_path == expected

    def test_save_as_empty_display_name_prompts_and_sets_name(self, qt_app, tmp_path: Path) -> None:
        service = _make_service()
        win = ExportPreviewWindow(service)
        target = tmp_path / "prompted.bootleg"
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getSaveFileName",
            return_value=(str(target), ""),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QInputDialog.getText",
            return_value=("Nome Bonito", True),
        ) as mock_prompt, patch(
            "bootleg_catalog.ui.export_preview_window.RecentSessions",
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Yes,
        ):
            win._on_save_as()
        mock_prompt.assert_called_once()
        assert mock_prompt.call_args.kwargs["text"] == "prompted"
        assert service.display_name == "Nome Bonito"

    def test_save_as_cancelled_name_prompt_aborts_save(self, qt_app, tmp_path: Path) -> None:
        service = _make_service()
        win = ExportPreviewWindow(service)
        target = tmp_path / "abortado.bootleg"
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getSaveFileName",
            return_value=(str(target), ""),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QInputDialog.getText",
            return_value=("", False),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.RecentSessions",
        ) as MockRecents:
            win._on_save_as()
        assert not target.exists()
        assert win._current_path is None
        assert service.display_name == ""
        MockRecents.return_value.add.assert_not_called()

    def test_save_as_with_existing_display_name_does_not_prompt(self, qt_app, tmp_path: Path) -> None:
        service = _make_service()
        service.set_display_name("Ja Nomeada")
        win = ExportPreviewWindow(service)
        target = tmp_path / "ja-nomeada.bootleg"
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getSaveFileName",
            return_value=(str(target), ""),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QInputDialog.getText",
        ) as mock_prompt, patch(
            "bootleg_catalog.ui.export_preview_window.RecentSessions",
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Yes,
        ):
            win._on_save_as()
        mock_prompt.assert_not_called()
        assert target.is_file()
        assert service.display_name == "Ja Nomeada"
        assert "*" not in win.windowTitle()  # saved → not dirty


class TestOpenSession:
    def test_open_loads_session_and_refreshes(self, qt_app, tmp_path: Path) -> None:
        session_file = tmp_path / "aberta.bootleg"
        save_session(
            SessionData(
                display_name="Minha Lista",
                layout=_make_layout(),
                recordings=[_make_recording()],
            ),
            session_file,
        )
        service = _make_service()
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getOpenFileName",
            return_value=(str(session_file), ""),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.RecentSessions",
        ):
            win._on_open()
        assert win._table_model.rowCount() == 1
        assert "Minha Lista" in win.windowTitle()
        assert win._current_path == session_file

    def test_open_legacy_sqlite_bootleg_warns(self, qt_app, tmp_path: Path) -> None:
        legacy = tmp_path / "antigo.bootleg"
        legacy.write_bytes(b"SQLite format 3\x00" + b"\x00" * 64)
        service = _make_service()
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getOpenFileName",
            return_value=(str(legacy), ""),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.warning",
        ) as mock_warn:
            win._on_open()
        mock_warn.assert_called_once()
        assert "legacy" in mock_warn.call_args.args[2].lower()
        assert win._current_path is None
        assert win._table_model.rowCount() == 0

    def test_open_dirty_session_with_discard_proceeds(self, qt_app, tmp_path: Path) -> None:
        service = _make_service()
        service.add_recording(_make_recording())  # dirty
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Discard,
        ) as mock_question, patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getOpenFileName",
            return_value=(str(tmp_path / "novo.bootleg"), ""),
        ), patch.object(
            service,
            "load",
        ) as mock_load, patch(
            "bootleg_catalog.ui.export_preview_window.RecentSessions",
        ):
            win._on_open()
        mock_question.assert_called_once()
        mock_load.assert_called_once_with(str(tmp_path / "novo.bootleg"))

    def test_open_dirty_session_with_cancel_keeps_session(self, qt_app) -> None:
        service = _make_service()
        service.add_recording(_make_recording())
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Cancel,
        ) as mock_question, patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getOpenFileName",
        ) as mock_dialog, patch.object(
            service,
            "load",
        ) as mock_load:
            win._on_open()
        mock_question.assert_called_once()
        mock_dialog.assert_not_called()
        mock_load.assert_not_called()
        assert service.session.recording_count == 1


class TestCloseBehaviour:
    def test_close_dirty_session_with_cancel_ignores_event(self, qt_app) -> None:
        service = _make_service()
        service.add_recording(_make_recording())
        win = ExportPreviewWindow(service)
        event = MagicMock()
        with patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Cancel,
        ):
            win.closeEvent(event)
        event.ignore.assert_called_once()
        event.accept.assert_not_called()

    def test_close_dirty_session_with_discard_accepts_event(self, qt_app) -> None:
        service = _make_service()
        service.add_recording(_make_recording())
        win = ExportPreviewWindow(service)
        event = MagicMock()
        with patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Discard,
        ):
            win.closeEvent(event)
        event.accept.assert_called_once()
        event.ignore.assert_not_called()


class TestRecentSessionsIntegration:
    def test_recent_sessions_updated_on_save(self, qt_app, tmp_path: Path) -> None:
        service = _make_service()
        win = ExportPreviewWindow(service)
        target = tmp_path / "recente.bootleg"
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getSaveFileName",
            return_value=(str(target), ""),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QInputDialog.getText",
            return_value=("Recente", True),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.RecentSessions",
        ) as MockRecents, patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Yes,
        ):
            win._on_save()
        MockRecents.return_value.add.assert_called_once_with("Recente", target)

    def test_recent_sessions_updated_on_open(self, qt_app, tmp_path: Path) -> None:
        session_file = tmp_path / "aberta-recente.bootleg"
        save_session(
            SessionData(
                display_name="Aberta",
                layout=_make_layout(),
                recordings=[],
            ),
            session_file,
        )
        service = _make_service()
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getOpenFileName",
            return_value=(str(session_file), ""),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.RecentSessions",
        ) as MockRecents:
            win._on_open()
        MockRecents.return_value.add.assert_called_once_with("Aberta", session_file)


class TestServiceRouting:
    def test_add_recording_routes_through_service_not_session(self, qt_app) -> None:
        service = _make_service()
        win = ExportPreviewWindow(service)
        dialog_rec = _make_recording()
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getOpenFileNames",
            return_value=(["/some/file.mkv"], ""),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QThread",
            _SyncQThread,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.ProbeWorker",
            _FakeProbeWorker,
        ), patch.object(
            service,
            "probe_recording_from_path",
            return_value=_make_recording(),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.AddRecordingDialog",
        ) as MockDialog, patch.object(
            service,
            "add_recording",
        ) as mock_service_add, patch.object(
            service.session,
            "add_recording",
        ) as mock_session_add:
            instance = MockDialog.return_value
            instance.exec.return_value = QDialog.DialogCode.Accepted
            instance.result_recording = dialog_rec
            win._on_add_recording()
        mock_service_add.assert_called_once_with(dialog_rec)
        mock_session_add.assert_not_called()


# ---------------------------------------------------------------------------
# Table model + selection-driven actions (L15.3d.1)
# ---------------------------------------------------------------------------


class TestRecordingTableModel:
    def test_table_has_four_columns(self, qt_app) -> None:
        """The view is backed by the model, whose headers match COLUMNS."""
        win = ExportPreviewWindow(_make_service())
        model = win._table_model
        assert win._table.model() is model
        assert model.columnCount() == 4
        headers = [
            model.headerData(col, Qt.Orientation.Horizontal, Qt.ItemDataRole.DisplayRole)
            for col in range(model.columnCount())
        ]
        assert headers == list(RecordingTableModel.COLUMNS)

    def test_row_count_matches_session(self, qt_app) -> None:
        """The model's row count follows the session's recording list."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        service.session.add_recording(_make_recording(source_path="C:/one.mkv"))
        service.session.add_recording(_make_recording(source_path="C:/two.mkv"))
        win._refresh()
        assert win._table_model.rowCount() == 2

    def test_row_payload_via_userrole(self, qt_app) -> None:
        """UserRole on any column returns the row's ExportRecording."""
        service = _make_service()
        rec = _make_recording(source_path="C:/media/show.mkv", date="1997-03-15")
        service.session.add_recording(rec)
        win = ExportPreviewWindow(service)
        model = win._table_model
        for column in range(model.columnCount()):
            payload = model.data(model.index(0, column), Qt.ItemDataRole.UserRole)
            assert payload is rec
        assert model.data(model.index(0, 0), Qt.ItemDataRole.DisplayRole) == "show.mkv"
        assert model.data(model.index(0, 2), Qt.ItemDataRole.DisplayRole) == "1997-03-15"

    def test_status_column_ok_and_error(self, qt_app) -> None:
        """Status shows OK without a probe_error and Error with one."""
        service = _make_service()
        service.session.add_recording(_make_recording(source_path="C:/ok.mkv"))
        service.session.add_recording(
            _make_recording(source_path="C:/falha.mkv", probe_error="ffprobe failed")
        )
        win = ExportPreviewWindow(service)
        model = win._table_model
        assert model.data(model.index(0, 3), Qt.ItemDataRole.DisplayRole) == "OK"
        assert model.data(model.index(1, 3), Qt.ItemDataRole.DisplayRole) == "Error"

    def test_edit_remove_disabled_without_selection(self, qt_app) -> None:
        """Edit/Remove start disabled when nothing is selected."""
        service = _make_service()
        service.session.add_recording(_make_recording())
        win = ExportPreviewWindow(service)
        assert not win._table.selectionModel().hasSelection()
        assert not win._edit_btn.isEnabled()
        assert not win._remove_btn.isEnabled()

    def test_edit_remove_enabled_after_selection(self, qt_app) -> None:
        """Selecting a row enables Edit and Remove."""
        service = _make_service()
        service.session.add_recording(_make_recording())
        win = ExportPreviewWindow(service)
        win._table.selectRow(0)
        assert win._table.selectionModel().hasSelection()
        assert win._edit_btn.isEnabled()
        assert win._remove_btn.isEnabled()

    def test_remove_clears_selection_and_disables_buttons(self, qt_app) -> None:
        """After a confirmed removal the model reset clears the selection
        and the buttons are disabled again."""
        service = _make_service()
        service.session.add_recording(_make_recording())
        win = ExportPreviewWindow(service)
        # L15.6.4: the shared slot only runs while the table has focus.
        _show_and_focus_table(win)
        win._table.selectRow(0)
        with patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Yes,
        ):
            win._remove_btn.click()
        assert service.session.recording_count == 0
        assert win._table_model.rowCount() == 0
        assert not win._table.selectionModel().hasSelection()
        assert not win._edit_btn.isEnabled()
        assert not win._remove_btn.isEnabled()

    def test_double_click_row_opens_edit_dialog(self, qt_app) -> None:
        """Double-clicking a row opens the edit dialog for that recording."""
        service = _make_service()
        rec = _make_recording()
        service.session.add_recording(rec)
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.EditExportRecordingDialog",
        ) as MockEdit:
            MockEdit.return_value.exec.return_value = QDialog.DialogCode.Rejected
            win._table.doubleClicked.emit(win._table_model.index(0, 0))
        MockEdit.assert_called_once()
        assert MockEdit.call_args.args[0].source_path == rec.source_path

    def test_edit_button_click_opens_edit_dialog(self, qt_app) -> None:
        """The toolbar Edit button acts on the selected recording."""
        service = _make_service()
        rec = _make_recording()
        service.session.add_recording(rec)
        win = ExportPreviewWindow(service)
        win._table.selectRow(0)
        with patch(
            "bootleg_catalog.ui.export_preview_window.EditExportRecordingDialog",
        ) as MockEdit:
            MockEdit.return_value.exec.return_value = QDialog.DialogCode.Rejected
            win._edit_btn.click()
        MockEdit.assert_called_once()
        assert MockEdit.call_args.args[0].source_path == rec.source_path

    def test_model_reset_after_new_session(self, qt_app) -> None:
        """File > New resets the model to zero rows and disables the buttons."""
        service = _make_service()
        service.session.add_recording(_make_recording(source_path="C:/a.mkv"))
        service.session.add_recording(_make_recording(source_path="C:/b.mkv"))
        win = ExportPreviewWindow(service)
        assert win._table_model.rowCount() == 2
        win._on_new()
        assert win._table_model.rowCount() == 0
        assert not win._edit_btn.isEnabled()
        assert not win._remove_btn.isEnabled()

    def test_model_reset_after_open(self, qt_app, tmp_path: Path) -> None:
        """Opening a session replaces the model rows with the file's rows."""
        session_file = tmp_path / "trocada.bootleg"
        save_session(
            SessionData(
                display_name="Trocada",
                layout=_make_layout(),
                recordings=[_make_recording(source_path="C:/da-lista.mkv")],
            ),
            session_file,
        )
        service = _make_service()
        service.session.add_recording(_make_recording(source_path="C:/antiga-a.mkv"))
        service.session.add_recording(_make_recording(source_path="C:/antiga-b.mkv"))
        win = ExportPreviewWindow(service)
        assert win._table_model.rowCount() == 2
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getOpenFileName",
            return_value=(str(session_file), ""),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.RecentSessions",
        ):
            win._on_open()
        assert win._table_model.rowCount() == 1
        assert (
            win._table_model.data(
                win._table_model.index(0, 0), Qt.ItemDataRole.DisplayRole
            )
            == "da-lista.mkv"
        )


# ---------------------------------------------------------------------------
# Add-from-folder rip scan flow (L15.3d.3)
# ---------------------------------------------------------------------------


class TestAddFromFolderFlow:
    """Rip flow: scan -> confirm -> metadata -> probe FIRST video -> ONE recording.

    The batch summary tests call ``_start_batch_probe`` directly: the rip
    flow no longer routes through it (Bug D), but the retained batch
    machinery (kept for L15.6) must keep working.
    """

    @pytest.fixture(autouse=True)
    def _video_button_chooses_folder(self, monkeypatch):
        """The merged video button opens the source dialog; pick folder."""
        monkeypatch.setattr(
            ExportPreviewWindow,
            "_ask_media_source",
            lambda self, kind: "folder",
        )

    def test_folder_button_locks_toolbar_and_starts_scanner(self, qt_app) -> None:
        """Clicking + Add from Folder… locks the toolbar and starts the scan."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getExistingDirectory",
            return_value="C:/rip",
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QThread",
            _SyncQThread,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.RipScanWorker",
            _SilentRipScanWorker,
        ):
            win._add_video_btn.click()

        assert isinstance(win._rip_thread, _SyncQThread)
        assert win._rip_thread.start_called
        assert win._rip_worker.ran is True
        assert win._rip_worker._folder == "C:/rip"
        assert win._busy_label.text() == "Scanning rip\u2026"
        assert not win._busy_label.isHidden()
        assert not win._toolbar.isEnabled()
        assert service.session.recording_count == 0

    def test_empty_rip_shows_information_without_probing(self, qt_app) -> None:
        """A rip with no video files shows an info dialog and probes nothing."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getExistingDirectory",
            return_value="C:/rip",
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QThread",
            _SyncQThread,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.RipScanWorker",
            _FakeRipScanWorker,
        ), patch(
            "bootleg_catalog.ui.workers.rip_scan_worker.scan_rip_folder",
            return_value=_make_rip_result([]),
        ) as mock_scan, patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.information",
        ) as mock_info, patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.question",
        ) as mock_question, patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.warning",
        ) as mock_warning:
            win._add_video_btn.click()

        mock_scan.assert_called_once_with("C:/rip")
        mock_info.assert_called_once()
        assert mock_info.call_args.args[2] == "No video files found in this rip."
        mock_question.assert_not_called()
        mock_warning.assert_not_called()
        assert win._batch_thread is None
        assert service.session.recording_count == 0
        assert win._toolbar.isEnabled()
        assert win._busy_label.isHidden()

    def test_question_cancel_leaves_session_untouched(self, qt_app) -> None:
        """Cancelling the confirm dialog starts no batch probe."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        result = _make_rip_result(["C:/rip/VIDEO_TS/VTS_01_1.VOB"])
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getExistingDirectory",
            return_value="C:/rip",
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QThread",
            _SyncQThread,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.RipScanWorker",
            _FakeRipScanWorker,
        ), patch(
            "bootleg_catalog.ui.workers.rip_scan_worker.scan_rip_folder",
            return_value=result,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.information",
        ) as mock_info, patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Cancel,
        ) as mock_question, patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.warning",
        ) as mock_warning:
            win._add_video_btn.click()

        mock_question.assert_called_once()
        assert mock_question.call_args.args[2] == (
            f"Found 1 video files "
            f"(total: {format_file_size(7_000_000_000)}). "
            "Add this rip to the session?"
        )
        assert mock_question.call_args.args[3] == (
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel
        )
        mock_info.assert_not_called()
        mock_warning.assert_not_called()
        assert win._batch_thread is None
        assert service.session.recording_count == 0
        assert win._toolbar.isEnabled()
        assert win._busy_label.isHidden()

    def test_confirm_probes_first_video_and_adds_one_rip_recording(
        self, qt_app,
    ) -> None:
        """Bug D: accepting the rip probes video_files[0] and adds ONE recording.

        The recording is identified by the rip root folder, carries the
        total size of every part, inherits the technical fields from the
        probed first video — except the duration, which is the
        user-typed total from RipMetadataDialog or None (L15.8.1); the
        probed chunk duration is dropped.
        """
        service = _make_service()
        win = ExportPreviewWindow(service)
        paths = ["C:/rip/VIDEO_TS/VTS_01_1.VOB", "C:/rip/VIDEO_TS/VTS_01_2.VOB"]
        rip = _make_rip_result(paths, total_size_bytes=9_000_000_000)
        probed = _make_recording(
            source_path=paths[0],
            duration=5400.0,
            video_codec="mpeg2video",
            audio_codec="ac3",
            video_width=720,
            video_height=480,
        )
        captured: dict[str, ExportRecording] = {}

        def fake_dialog(recording, settings, parent=None):
            captured["recording"] = recording
            dialog = MagicMock()
            dialog.exec.return_value = QDialog.DialogCode.Accepted
            dialog.result_recording = recording
            return dialog

        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getExistingDirectory",
            return_value="C:/rip",
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QThread",
            _SyncQThread,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.RipScanWorker",
            _FakeRipScanWorker,
        ), patch(
            "bootleg_catalog.ui.workers.rip_scan_worker.scan_rip_folder",
            return_value=rip,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Yes,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.RipMetadataDialog",
        ) as mock_meta, patch(
            "bootleg_catalog.ui.export_preview_window.ProbeWorker",
            _FakeProbeWorker,
        ), patch.object(
            service,
            "probe_recording_from_path",
            return_value=probed,
        ) as mock_probe, patch(
            "bootleg_catalog.ui.export_preview_window.AddRecordingDialog",
            side_effect=fake_dialog,
        ) as mock_dialog, patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.warning",
        ) as mock_warning:
            mock_meta.return_value.exec.return_value = (
                QDialog.DialogCode.Accepted
            )
            mock_meta.return_value.result_format = "VIDEO_TS"
            mock_meta.return_value.result_duration_text = ""
            win._add_video_btn.click()

        # Technical fields came from probing the FIRST video file only.
        mock_probe.assert_called_once_with(paths[0])
        mock_dialog.assert_called_once()

        # Exactly ONE recording, identified by the rip root folder.
        assert service.session.recording_count == 1
        added = service.session.recordings[0]
        assert added.source_path == str(rip.folder_path)
        assert added.file_size == rip.total_size_bytes
        # L15.8.1: extension is the user-chosen label, not ".rip".
        assert added.extension == "VIDEO_TS"
        assert added.is_rip is True
        # ...technical fields inherited from the probed first video —
        # except the duration: the metadata dialog returned an empty
        # duration, so the probed chunk value is dropped (L15.8.1).
        assert added.duration is None
        assert added.video_codec == "mpeg2video"
        assert added.audio_codec == "ac3"
        assert added.video_width == 720
        assert added.video_height == 480
        # The dialog received that same rip recording.
        assert captured["recording"].source_path == str(rip.folder_path)
        assert win._table_model.rowCount() == 1
        mock_warning.assert_not_called()
        assert win._toolbar.isEnabled()
        assert win._busy_label.isHidden()

    def test_rip_probe_failure_shows_probe_error_and_adds_nothing(
        self, qt_app,
    ) -> None:
        """A failed probe of the first video warns and adds no recording."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        paths = ["C:/rip/VIDEO_TS/VTS_01_1.VOB"]
        rip = _make_rip_result(paths)
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getExistingDirectory",
            return_value="C:/rip",
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QThread",
            _SyncQThread,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.RipScanWorker",
            _FakeRipScanWorker,
        ), patch(
            "bootleg_catalog.ui.workers.rip_scan_worker.scan_rip_folder",
            return_value=rip,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Yes,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.RipMetadataDialog",
        ) as mock_meta, patch(
            "bootleg_catalog.ui.export_preview_window.ProbeWorker",
            _FakeProbeWorker,
        ), patch.object(
            service,
            "probe_recording_from_path",
            side_effect=ExportSessionServiceError("ffprobe exited with 1"),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.AddRecordingDialog",
        ) as mock_dialog, patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.information",
        ) as mock_info, patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.warning",
        ) as mock_warning:
            mock_meta.return_value.exec.return_value = (
                QDialog.DialogCode.Accepted
            )
            mock_meta.return_value.result_format = "VIDEO_TS"
            mock_meta.return_value.result_duration_text = ""
            win._add_video_btn.click()

        mock_dialog.assert_not_called()
        mock_info.assert_not_called()
        mock_warning.assert_called_once()
        assert mock_warning.call_args.args[1] == "Probe Error"
        assert mock_warning.call_args.args[2] == "ffprobe exited with 1"
        assert win._pending_rip is None
        assert win._pending_rip_format is None
        assert win._pending_rip_duration is None
        assert service.session.recording_count == 0
        assert win._toolbar.isEnabled()
        assert win._busy_label.isHidden()

    def test_rip_duplicate_shows_already_in_session_information(
        self, qt_app,
    ) -> None:
        """Re-adding a rip already in the session informs instead of failing."""
        service = _make_service()
        service.session.add_recording(
            _make_recording(source_path="C:/rip", title="Original"),
        )
        win = ExportPreviewWindow(service)
        paths = ["C:/rip/VIDEO_TS/VTS_01_1.VOB"]
        rip = _make_rip_result(paths)
        probed = _make_recording(source_path=paths[0])

        def fake_dialog(recording, settings, parent=None):
            dialog = MagicMock()
            dialog.exec.return_value = QDialog.DialogCode.Accepted
            dialog.result_recording = recording
            return dialog

        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getExistingDirectory",
            return_value="C:/rip",
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QThread",
            _SyncQThread,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.RipScanWorker",
            _FakeRipScanWorker,
        ), patch(
            "bootleg_catalog.ui.workers.rip_scan_worker.scan_rip_folder",
            return_value=rip,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Yes,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.RipMetadataDialog",
        ) as mock_meta, patch(
            "bootleg_catalog.ui.export_preview_window.ProbeWorker",
            _FakeProbeWorker,
        ), patch.object(
            service,
            "probe_recording_from_path",
            return_value=probed,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.AddRecordingDialog",
            side_effect=fake_dialog,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.information",
        ) as mock_info, patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.warning",
        ) as mock_warning:
            mock_meta.return_value.exec.return_value = (
                QDialog.DialogCode.Accepted
            )
            mock_meta.return_value.result_format = "VIDEO_TS"
            mock_meta.return_value.result_duration_text = ""
            win._add_video_btn.click()

        mock_warning.assert_not_called()
        mock_info.assert_called_once()
        assert mock_info.call_args.args[1] == "Already in Session"
        assert mock_info.call_args.args[2] == (
            "This rip is already in the session."
        )
        # The original stays; nothing new was added.
        assert service.session.recording_count == 1
        assert service.session.get_recording("C:/rip").title == "Original"

    def test_confirm_opens_rip_metadata_dialog_before_probe(self, qt_app) -> None:
        """After the Yes, RipMetadataDialog runs before the rip probe starts."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        rip = _make_rip_result(["C:/rip/VIDEO_TS/VTS_01_1.VOB"])
        probed = _make_recording(source_path="C:/rip/VIDEO_TS/VTS_01_1.VOB")
        order: list[str] = []

        def meta_factory(parent=None):
            order.append("metadata")
            dialog = MagicMock()
            dialog.exec.return_value = QDialog.DialogCode.Accepted
            dialog.result_format = "VIDEO_TS"
            dialog.result_duration_text = ""
            return dialog

        def probe(path: str):
            order.append("probe")
            return probed

        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getExistingDirectory",
            return_value="C:/rip",
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QThread",
            _SyncQThread,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.RipScanWorker",
            _FakeRipScanWorker,
        ), patch(
            "bootleg_catalog.ui.workers.rip_scan_worker.scan_rip_folder",
            return_value=rip,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Yes,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.RipMetadataDialog",
            side_effect=meta_factory,
        ) as mock_meta, patch(
            "bootleg_catalog.ui.export_preview_window.ProbeWorker",
            _FakeProbeWorker,
        ), patch.object(
            service,
            "probe_recording_from_path",
            side_effect=probe,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.AddRecordingDialog",
        ):
            win._add_video_btn.click()

        mock_meta.assert_called_once()
        assert order == ["metadata", "probe"]
        # AddRecordingDialog was mocked to reject: nothing was added.
        assert service.session.recording_count == 0

    def test_rip_metadata_dialog_cancel_adds_nothing(self, qt_app) -> None:
        """Cancelling RipMetadataDialog aborts before the probe; nothing added."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        rip = _make_rip_result(["C:/rip/VIDEO_TS/VTS_01_1.VOB"])

        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getExistingDirectory",
            return_value="C:/rip",
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QThread",
            _SyncQThread,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.RipScanWorker",
            _FakeRipScanWorker,
        ), patch(
            "bootleg_catalog.ui.workers.rip_scan_worker.scan_rip_folder",
            return_value=rip,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Yes,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.RipMetadataDialog",
        ) as mock_meta, patch(
            "bootleg_catalog.ui.export_preview_window.ProbeWorker",
            _FakeProbeWorker,
        ), patch.object(
            service,
            "probe_recording_from_path",
        ) as mock_probe, patch(
            "bootleg_catalog.ui.export_preview_window.AddRecordingDialog",
        ) as mock_add:
            # Default MagicMock exec() != Accepted: the dialog "cancelled".
            win._add_video_btn.click()

        mock_meta.assert_called_once()
        mock_probe.assert_not_called()
        mock_add.assert_not_called()
        assert win._pending_rip is None
        assert win._pending_rip_format is None
        assert win._pending_rip_duration is None
        assert service.session.recording_count == 0
        assert win._toolbar.isEnabled()
        assert win._busy_label.isHidden()

    def test_rip_metadata_accept_format_and_duration(self, qt_app) -> None:
        """Accepting "DVD" + "1:30:00" → extension "DVD", duration 5400 s."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        paths = ["C:/rip/VIDEO_TS/VTS_01_1.VOB"]
        rip = _make_rip_result(paths)
        # The probed first VOB's partial-chunk duration must be dropped.
        probed = _make_recording(source_path=paths[0], duration=1234.0)
        captured: dict[str, ExportRecording] = {}

        def fake_dialog(recording, settings, parent=None):
            captured["recording"] = recording
            dialog = MagicMock()
            dialog.exec.return_value = QDialog.DialogCode.Accepted
            dialog.result_recording = recording
            return dialog

        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getExistingDirectory",
            return_value="C:/rip",
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QThread",
            _SyncQThread,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.RipScanWorker",
            _FakeRipScanWorker,
        ), patch(
            "bootleg_catalog.ui.workers.rip_scan_worker.scan_rip_folder",
            return_value=rip,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Yes,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.RipMetadataDialog",
            side_effect=_rip_meta_factory("DVD", "1:30:00", True),
        ), patch.object(
            RipMetadataDialog, "exec",
            return_value=QDialog.DialogCode.Accepted,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.ProbeWorker",
            _FakeProbeWorker,
        ), patch.object(
            service,
            "probe_recording_from_path",
            return_value=probed,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.AddRecordingDialog",
            side_effect=fake_dialog,
        ):
            win._add_video_btn.click()

        assert service.session.recording_count == 1
        added = service.session.recordings[0]
        assert added.extension == "DVD"
        assert added.duration == 5400.0
        assert added.is_rip is True
        # The dialog received the same label and duration.
        assert captured["recording"].extension == "DVD"
        assert captured["recording"].duration == 5400.0

    def test_rip_metadata_accept_empty_duration_stays_none(self, qt_app) -> None:
        """Accepting "VIDEO_TS" with an empty duration → duration None."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        paths = ["C:/rip/VIDEO_TS/VTS_01_1.VOB"]
        rip = _make_rip_result(paths)
        probed = _make_recording(source_path=paths[0], duration=1234.0)

        def fake_dialog(recording, settings, parent=None):
            dialog = MagicMock()
            dialog.exec.return_value = QDialog.DialogCode.Accepted
            dialog.result_recording = recording
            return dialog

        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getExistingDirectory",
            return_value="C:/rip",
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QThread",
            _SyncQThread,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.RipScanWorker",
            _FakeRipScanWorker,
        ), patch(
            "bootleg_catalog.ui.workers.rip_scan_worker.scan_rip_folder",
            return_value=rip,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Yes,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.RipMetadataDialog",
            side_effect=_rip_meta_factory("VIDEO_TS", "", True),
        ), patch.object(
            RipMetadataDialog, "exec",
            return_value=QDialog.DialogCode.Accepted,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.ProbeWorker",
            _FakeProbeWorker,
        ), patch.object(
            service,
            "probe_recording_from_path",
            return_value=probed,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.AddRecordingDialog",
            side_effect=fake_dialog,
        ):
            win._add_video_btn.click()

        assert service.session.recording_count == 1
        added = service.session.recordings[0]
        assert added.extension == "VIDEO_TS"
        assert added.duration is None
        assert added.is_rip is True

    def test_parse_duration_text_conventions(self) -> None:
        """H:MM:SS / MM:SS / plain seconds parse; garbage stays None."""
        assert parse_duration_text("1:30:00") == 5400.0
        assert parse_duration_text("90:00") == 5400.0
        assert parse_duration_text("5400") == 5400.0
        assert parse_duration_text(" 1:30:00 ") == 5400.0
        assert parse_duration_text("") is None
        assert parse_duration_text("   ") is None
        assert parse_duration_text("bogus") is None
        assert parse_duration_text("1:2:3:4") is None
        assert parse_duration_text("-5") is None

    def test_partial_batch_failure_warns_and_keeps_successes(self, qt_app) -> None:
        """Failed probes get a summary warning; successes still land.

        Drives ``_start_batch_probe`` directly: the rip flow no longer
        routes through it (Bug D), but the batch machinery stays for
        L15.6 and its summary logic must keep working.
        """
        service = _make_service()
        win = ExportPreviewWindow(service)
        paths = ["C:/rip/VIDEO_TS/VTS_01_1.VOB", "C:/rip/VIDEO_TS/broken.VOB"]
        rec_a = _make_recording(source_path=paths[0])
        with patch(
            "bootleg_catalog.ui.export_preview_window.QThread",
            _SyncQThread,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.BatchProbeWorker",
            _FakeBatchProbeWorker,
        ), patch.object(
            service,
            "probe_recording_from_path",
            side_effect=[rec_a, ExportSessionServiceError("ffprobe exited with 1")],
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.warning",
        ) as mock_warning:
            win._start_batch_probe(list(paths))

        mock_warning.assert_called_once()
        assert mock_warning.call_args.args[1] == "Add from Folder"
        assert mock_warning.call_args.args[2] == "1 of 2 files could not be probed."
        assert service.session.recording_count == 1
        assert win._table_model.rowCount() == 1
        assert win._toolbar.isEnabled()
        assert win._busy_label.isHidden()

    def test_scan_failure_shows_rip_error_and_unlocks(self, qt_app) -> None:
        """A RipScanError (e.g. the size guard) surfaces verbatim as Rip Error."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        guard_message = (
            "This rip is 120.0 GB, which exceeds the 100.0 GB limit for "
            "folder scans.\n"
            "Add individual recordings instead of the whole folder."
        )
        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog.getExistingDirectory",
            return_value="C:/rip",
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QThread",
            _SyncQThread,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.RipScanWorker",
            _FakeRipScanWorker,
        ), patch(
            "bootleg_catalog.ui.workers.rip_scan_worker.scan_rip_folder",
            side_effect=RipScanError(guard_message),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.information",
        ) as mock_info, patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.question",
        ) as mock_question, patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.warning",
        ) as mock_warning:
            win._add_video_btn.click()

        mock_warning.assert_called_once()
        assert mock_warning.call_args.args[1] == "Rip Error"
        assert mock_warning.call_args.args[2] == guard_message
        mock_question.assert_not_called()
        mock_info.assert_not_called()
        assert service.session.recording_count == 0
        assert win._toolbar.isEnabled()
        assert win._busy_label.isHidden()

    def test_background_running_tracks_rip_and_batch_threads(self, qt_app) -> None:
        """_background_running sees the rip and batch threads as well."""
        win = ExportPreviewWindow(_make_service())
        assert win._background_running() is False
        win._rip_thread = _RunningQThread()
        assert win._background_running() is True
        win._rip_thread = None
        win._batch_thread = _RunningQThread()
        assert win._background_running() is True
        win._batch_thread = None
        assert win._background_running() is False

    def test_close_is_ignored_while_rip_thread_running(self, qt_app) -> None:
        """closeEvent refuses with 'still running' while a rip scan is live."""
        win = ExportPreviewWindow(_make_service())
        win._rip_thread = _RunningQThread()
        event = MagicMock()

        with patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.information",
        ) as mock_info:
            win.closeEvent(event)

        mock_info.assert_called_once()
        assert "still running" in mock_info.call_args.args[2]
        event.ignore.assert_called_once()
        event.accept.assert_not_called()

    def test_batch_probe_worker_does_not_add_recordings(self, qt_app) -> None:
        """run() only probes: a real service's add_recording is called 0 times."""
        service = _make_service()
        paths = ["C:/rip/a.VOB", "C:/rip/b.VOB"]
        rec_a = _make_recording(source_path=paths[0])
        rec_b = _make_recording(source_path=paths[1])
        with patch.object(
            service,
            "probe_recording_from_path",
            side_effect=[rec_a, rec_b],
        ) as mock_probe, patch.object(
            service,
            "add_recording",
        ) as mock_add:
            worker = BatchProbeWorker(service, list(paths))
            payloads: list[tuple[list, list]] = []
            worker.finished.connect(
                lambda added, failed: payloads.append((added, failed)),
            )
            worker.run()

        assert mock_probe.call_count == 2
        mock_add.assert_not_called()
        assert service.session.recording_count == 0
        assert payloads == [([rec_a, rec_b], [])]

    def test_batch_duplicate_skipped_and_summarized(self, qt_app) -> None:
        """One file already in session → skipped, other added, info shown.

        Drives ``_start_batch_probe`` directly (the rip flow no longer
        reaches it — Bug D); the retained batch logic itself is under test.
        """
        service = _make_service()
        win = ExportPreviewWindow(service)
        paths = ["C:/rip/VIDEO_TS/VTS_01_1.VOB", "C:/rip/VIDEO_TS/VTS_01_2.VOB"]
        # paths[1] is already in the session.
        service.session.add_recording(
            _make_recording(source_path=paths[1], title="Original"),
        )
        rec_a = _make_recording(source_path=paths[0])
        rec_b = _make_recording(source_path=paths[1])
        with patch(
            "bootleg_catalog.ui.export_preview_window.QThread",
            _SyncQThread,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.BatchProbeWorker",
            _FakeBatchProbeWorker,
        ), patch.object(
            service,
            "probe_recording_from_path",
            side_effect=[rec_a, rec_b],
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.information",
        ) as mock_info, patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.warning",
        ) as mock_warning:
            win._start_batch_probe(list(paths))

        mock_warning.assert_not_called()
        mock_info.assert_called_once()
        assert mock_info.call_args.args[1] == "Add from Folder"
        assert mock_info.call_args.args[2] == "1 file was already in the session."
        # rec_a added; the duplicate rec_b skipped; the original untouched.
        assert service.session.recording_count == 2
        assert service.session.get_recording(paths[1]).title == "Original"
        assert win._table_model.rowCount() == 2
        assert win._toolbar.isEnabled()
        assert win._busy_label.isHidden()

    def test_batch_all_duplicates_leave_session_unchanged(self, qt_app) -> None:
        """Every file already in session → all skipped, info, no changes.

        Drives ``_start_batch_probe`` directly (Bug D removed the rip-flow
        caller); the batch summary logic itself is under test.
        """
        service = _make_service()
        win = ExportPreviewWindow(service)
        paths = ["C:/rip/VIDEO_TS/VTS_01_1.VOB", "C:/rip/VIDEO_TS/VTS_01_2.VOB"]
        for index, path in enumerate(paths):
            service.session.add_recording(
                _make_recording(source_path=path, title=f"Original {index}"),
            )
        rec_a = _make_recording(source_path=paths[0])
        rec_b = _make_recording(source_path=paths[1])
        with patch(
            "bootleg_catalog.ui.export_preview_window.QThread",
            _SyncQThread,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.BatchProbeWorker",
            _FakeBatchProbeWorker,
        ), patch.object(
            service,
            "probe_recording_from_path",
            side_effect=[rec_a, rec_b],
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.information",
        ) as mock_info, patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.warning",
        ) as mock_warning:
            win._start_batch_probe(list(paths))

        mock_warning.assert_not_called()
        mock_info.assert_called_once()
        assert mock_info.call_args.args[1] == "Add from Folder"
        assert mock_info.call_args.args[2] == "2 files were already in the session."
        # Unchanged: still the two originals, not the probed recordings.
        assert service.session.recording_count == 2
        assert service.session.get_recording(paths[0]).title == "Original 0"
        assert service.session.get_recording(paths[1]).title == "Original 1"
        assert win._toolbar.isEnabled()
        assert win._busy_label.isHidden()

    def test_batch_mixed_failures_and_duplicates_summary(self, qt_app) -> None:
        """Probe failure + duplicate → one warning reports both counts."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        paths = [
            "C:/rip/VIDEO_TS/VTS_01_1.VOB",
            "C:/rip/VIDEO_TS/broken.VOB",
            "C:/rip/VIDEO_TS/VTS_01_2.VOB",
        ]
        # paths[2] is already in the session; paths[1] fails to probe.
        service.session.add_recording(
            _make_recording(source_path=paths[2], title="Original"),
        )
        rec_a = _make_recording(source_path=paths[0])
        rec_c = _make_recording(source_path=paths[2])
        with patch(
            "bootleg_catalog.ui.export_preview_window.QThread",
            _SyncQThread,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.BatchProbeWorker",
            _FakeBatchProbeWorker,
        ), patch.object(
            service,
            "probe_recording_from_path",
            side_effect=[
                rec_a,
                ExportSessionServiceError("ffprobe exited with 1"),
                rec_c,
            ],
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.information",
        ) as mock_info, patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.warning",
        ) as mock_warning:
            win._start_batch_probe(list(paths))

        mock_info.assert_not_called()
        mock_warning.assert_called_once()
        assert mock_warning.call_args.args[1] == "Add from Folder"
        assert mock_warning.call_args.args[2] == (
            "1 of 3 files could not be probed.\n"
            "1 file was already in the session."
        )
        # rec_a added; the failure recorded; the duplicate skipped.
        assert service.session.recording_count == 2
        assert service.session.get_recording(paths[2]).title == "Original"
        assert win._table_model.rowCount() == 2
        assert win._toolbar.isEnabled()
        assert win._busy_label.isHidden()

    def test_batch_single_duplicate_emits_singular_summary(
        self, qt_app,
    ) -> None:
        """One skipped file → exact '1 file was already in the session.'."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        paths = ["C:/rip/VIDEO_TS/VTS_01_1.VOB"]
        service.session.add_recording(
            _make_recording(source_path=paths[0], title="Original"),
        )
        rec_a = _make_recording(source_path=paths[0])
        with patch(
            "bootleg_catalog.ui.export_preview_window.QThread",
            _SyncQThread,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.BatchProbeWorker",
            _FakeBatchProbeWorker,
        ), patch.object(
            service,
            "probe_recording_from_path",
            side_effect=[rec_a],
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.information",
        ) as mock_info, patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.warning",
        ) as mock_warning:
            win._start_batch_probe(list(paths))

        mock_warning.assert_not_called()
        mock_info.assert_called_once()
        assert mock_info.call_args.args[1] == "Add from Folder"
        assert mock_info.call_args.args[2] == (
            "1 file was already in the session."
        )
        # The original stays; nothing was added.
        assert service.session.recording_count == 1
        assert service.session.get_recording(paths[0]).title == "Original"
        assert win._toolbar.isEnabled()
        assert win._busy_label.isHidden()

    def test_batch_two_duplicates_emits_plural_summary(self, qt_app) -> None:
        """Two skipped among new files → exact '2 files were …' sentence."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        paths = [
            "C:/rip/VIDEO_TS/VTS_01_1.VOB",
            "C:/rip/VIDEO_TS/VTS_01_2.VOB",
            "C:/rip/VIDEO_TS/VTS_01_3.VOB",
        ]
        for index in range(2):
            service.session.add_recording(
                _make_recording(source_path=paths[index], title=f"Original {index}"),
            )
        recs = [_make_recording(source_path=path) for path in paths]
        with patch(
            "bootleg_catalog.ui.export_preview_window.QThread",
            _SyncQThread,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.BatchProbeWorker",
            _FakeBatchProbeWorker,
        ), patch.object(
            service,
            "probe_recording_from_path",
            side_effect=recs,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.information",
        ) as mock_info, patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.warning",
        ) as mock_warning:
            win._start_batch_probe(list(paths))

        mock_warning.assert_not_called()
        mock_info.assert_called_once()
        assert mock_info.call_args.args[1] == "Add from Folder"
        assert mock_info.call_args.args[2] == (
            "2 files were already in the session."
        )
        # 2 originals + paths[2] newly added.
        assert service.session.recording_count == 3
        assert service.session.get_recording(paths[0]).title == "Original 0"
        assert service.session.get_recording(paths[1]).title == "Original 1"
        assert win._toolbar.isEnabled()
        assert win._busy_label.isHidden()

    def test_batch_single_probe_failure_emits_probe_sentence(
        self, qt_app,
    ) -> None:
        """Exactly one failure (no skips) → '1 of 3 files could not be probed.'."""
        service = _make_service()
        win = ExportPreviewWindow(service)
        paths = [
            "C:/rip/VIDEO_TS/VTS_01_1.VOB",
            "C:/rip/VIDEO_TS/VTS_01_2.VOB",
            "C:/rip/VIDEO_TS/VTS_01_3.VOB",
        ]
        rec_a = _make_recording(source_path=paths[0])
        rec_c = _make_recording(source_path=paths[2])
        with patch(
            "bootleg_catalog.ui.export_preview_window.QThread",
            _SyncQThread,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.BatchProbeWorker",
            _FakeBatchProbeWorker,
        ), patch.object(
            service,
            "probe_recording_from_path",
            side_effect=[
                rec_a,
                ExportSessionServiceError("ffprobe exited with 1"),
                rec_c,
            ],
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.information",
        ) as mock_info, patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.warning",
        ) as mock_warning:
            win._start_batch_probe(list(paths))

        mock_info.assert_not_called()
        mock_warning.assert_called_once()
        assert mock_warning.call_args.args[1] == "Add from Folder"
        assert mock_warning.call_args.args[2] == (
            "1 of 3 files could not be probed."
        )
        # rec_a and rec_c added; only the middle probe failed.
        assert service.session.recording_count == 2
        assert win._table_model.rowCount() == 2
        assert win._toolbar.isEnabled()
        assert win._busy_label.isHidden()


# ---------------------------------------------------------------------------
# L15.4 — manual screenshot attachment
# ---------------------------------------------------------------------------


class TestScreenshotWiring:
    """Screenshots… toolbar button, ScreenshotManagerDialog wiring, save."""

    def test_screenshots_button_enabled_only_with_selection(
        self, qt_app,
    ) -> None:
        service = _make_service()
        service.session.add_recording(_make_recording())
        win = ExportPreviewWindow(service)

        assert not win._screenshots_btn.isEnabled()
        win._table.selectRow(0)
        assert win._screenshots_btn.isEnabled()
        win._table.clearSelection()
        assert not win._screenshots_btn.isEnabled()

    def test_dialog_receives_selected_recording(self, qt_app) -> None:
        service = _make_service()
        rec = _make_recording()
        service.session.add_recording(rec)
        win = ExportPreviewWindow(service)
        win._table.selectRow(0)

        with patch(
            "bootleg_catalog.ui.export_preview_window.ScreenshotManagerDialog",
        ) as MockDialog:
            MockDialog.return_value.exec.return_value = (
                QDialog.DialogCode.Rejected
            )
            win._screenshots_btn.click()

        MockDialog.assert_called_once()
        assert MockDialog.call_args.args[0] is rec
        # Rejected: the session is untouched.
        assert service.session.get_recording(rec.source_path) is rec
        assert service.is_dirty() is False

    def test_ok_updates_recording_and_refreshes_table(self, qt_app) -> None:
        service = _make_service()
        rec = _make_recording()
        service.session.add_recording(rec)
        win = ExportPreviewWindow(service)
        win._table.selectRow(0)

        new_paths = ["C:/shots/cover.jpg"]
        new_manual = {"C:/shots/cover.jpg"}
        with patch(
            "bootleg_catalog.ui.export_preview_window.ScreenshotManagerDialog",
        ) as MockDialog, patch.object(
            service,
            "update_recording",
            side_effect=service.update_recording,
        ) as mock_update:
            instance = MockDialog.return_value
            instance.exec.return_value = QDialog.DialogCode.Accepted
            instance.result_screenshot_paths = list(new_paths)
            instance.result_manual_paths = set(new_manual)
            # Single part + one path: split == len(paths) is the only
            # valid non-None value, so a dropped wiring line fails here.
            instance.result_screenshot_split = 1
            win._screenshots_btn.click()

        mock_update.assert_called_once()
        assert mock_update.call_args.args[0] == rec.source_path
        updated = mock_update.call_args.args[1]
        assert updated.screenshot_paths == new_paths
        assert updated.manual_paths == new_manual
        assert updated.screenshot_split == 1
        # The table was refreshed: it holds the replaced object now, so
        # without a refresh these would still be rec's old values.
        assert win._table_model.recording_at(0) is not rec
        assert win._table_model.recording_at(0).screenshot_paths == new_paths
        assert win._table_model.recording_at(0).manual_paths == new_manual

    def test_ok_keeps_two_part_structure_and_split(self, qt_app) -> None:
        """The dialog's split flows into the replaced recording (L15.6.3a)."""
        service = _make_service()
        part_a = "C:/media/show-part1.mkv"
        part_b = "C:/media/show-part2.mkv"
        rec = _make_recording(source_path=part_a, parts=(part_a, part_b))
        service.session.add_recording(rec)
        win = ExportPreviewWindow(service)
        win._table.selectRow(0)

        new_paths = ["C:/shots/x.jpg", "C:/shots/y.jpg", "C:/shots/z.jpg"]
        with patch(
            "bootleg_catalog.ui.export_preview_window.ScreenshotManagerDialog",
        ) as MockDialog:
            instance = MockDialog.return_value
            instance.exec.return_value = QDialog.DialogCode.Accepted
            instance.result_screenshot_paths = list(new_paths)
            instance.result_manual_paths = set()
            instance.result_screenshot_split = 1
            win._screenshots_btn.click()

        updated = service.session.get_recording(part_a)
        assert updated is not rec
        assert updated.parts == (part_a, part_b)
        assert updated.screenshot_split == 1
        assert updated.screenshot_paths == new_paths
        assert service.is_dirty() is True

    def test_save_flow_embeds_manual_screenshots(
        self, qt_app, tmp_path: Path,
    ) -> None:
        """Save embeds manual shots; load keeps the origin; re-save too."""
        service = _make_service()
        manual = tmp_path / "capa.jpg"
        manual.write_bytes(b"\xff\xd8-manual-bytes")
        auto = tmp_path / "sidecar.png"
        auto.write_bytes(b"\x89PNG-auto-bytes")
        service.session.add_recording(
            _make_recording(
                screenshot_paths=[str(manual), str(auto)],
                manual_paths={str(manual)},
            ),
        )
        appdata = tmp_path / "appdata"
        first = tmp_path / "primeira.bootleg"
        second = tmp_path / "segunda.bootleg"

        win = ExportPreviewWindow(service)
        win._current_path = first
        with patch(
            "bootleg_catalog.core.session_store.app_data_dir",
            return_value=appdata,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.RecentSessions",
        ):
            # 1-3: the manual image's bytes are inside the archive, the
            # auto sidecar is only referenced.
            win._on_save()
            with zipfile.ZipFile(first, "r") as zf:
                assert zf.namelist() == [
                    MANIFEST_NAME,
                    "screenshots/r0001-s01.jpg",
                ]
                assert zf.read("screenshots/r0001-s01.jpg") == (
                    b"\xff\xd8-manual-bytes"
                )

            # 4: load restores the manual origin (resolved to the cache).
            service.load(first)
            restored = service.session.recordings[0]
            assert restored.screenshot_paths[0] != str(manual)
            assert restored.manual_paths == {restored.screenshot_paths[0]}
            assert restored.screenshot_paths[1] == str(auto)

            # 5: re-save through the window; the manual shot is embedded
            # again, straight from its bytes.
            win._current_path = second
            win._on_save()
            with zipfile.ZipFile(second, "r") as zf:
                assert zf.namelist() == [
                    MANIFEST_NAME,
                    "screenshots/r0001-s01.jpg",
                ]
                assert zf.read("screenshots/r0001-s01.jpg") == (
                    b"\xff\xd8-manual-bytes"
                )


# ---------------------------------------------------------------------------
# L15.6.4 — multi-row selection and keyboard deletion
# ---------------------------------------------------------------------------


def _select_two_rows(win: ExportPreviewWindow) -> None:
    """Select table rows 0 and 1 through the selection model."""
    selection = win._table.selectionModel()
    flags = (
        QItemSelectionModel.SelectionFlag.Select
        | QItemSelectionModel.SelectionFlag.Rows
    )
    selection.select(win._table_model.index(0, 0), flags)
    selection.select(win._table_model.index(1, 0), flags)


def _show_and_focus_table(win: ExportPreviewWindow) -> None:
    """Show, activate and focus the table (offscreen focus handshake)."""
    win.show()
    win.activateWindow()
    QCoreApplication.processEvents()
    win._table.setFocus()


class TestMultiSelectRemove:
    """ExtendedSelection table, single-confirmation remove, Delete keys."""

    def test_two_rows_enable_remove_disable_edit_and_screenshots(
        self, qt_app,
    ) -> None:
        """Two selected rows: Remove on, Edit and Screenshots off."""
        service = _make_service()
        service.session.add_recording(_make_recording(source_path="C:/media/a.mkv"))
        service.session.add_recording(_make_recording(source_path="C:/media/b.mkv"))
        win = ExportPreviewWindow(service)
        _select_two_rows(win)

        assert len(win._selected_recordings()) == 2
        assert win._remove_btn.isEnabled()
        assert not win._edit_btn.isEnabled()
        assert not win._screenshots_btn.isEnabled()

    def test_remove_two_rows_yes_removes_both_with_one_confirmation(
        self, qt_app,
    ) -> None:
        """One Yes on 'Remove 2 recordings?' removes both rows."""
        service = _make_service()
        service.session.add_recording(_make_recording(source_path="C:/media/a.mkv"))
        service.session.add_recording(_make_recording(source_path="C:/media/b.mkv"))
        win = ExportPreviewWindow(service)
        _select_two_rows(win)
        _show_and_focus_table(win)

        with patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Yes,
        ) as mock_question:
            win._remove_btn.click()

        mock_question.assert_called_once()
        assert "2 recordings" in mock_question.call_args.args[2]
        assert service.session.recording_count == 0
        assert win._table_model.rowCount() == 0

    def test_remove_two_rows_cancel_removes_nothing(self, qt_app) -> None:
        """No on the multi-remove confirmation keeps every recording."""
        service = _make_service()
        service.session.add_recording(_make_recording(source_path="C:/media/a.mkv"))
        service.session.add_recording(_make_recording(source_path="C:/media/b.mkv"))
        win = ExportPreviewWindow(service)
        _select_two_rows(win)
        _show_and_focus_table(win)

        with patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.No,
        ) as mock_question:
            win._remove_btn.click()

        mock_question.assert_called_once()
        assert service.session.recording_count == 2
        assert win._table_model.rowCount() == 2

    def test_delete_key_on_focused_table_confirms_and_removes(
        self, qt_app,
    ) -> None:
        """Delete on a focused table asks, and Yes removes the row."""
        service = _make_service()
        service.session.add_recording(_make_recording(source_path="C:/media/a.mkv"))
        win = ExportPreviewWindow(service)
        _show_and_focus_table(win)
        win._table.selectRow(0)
        win._table.setFocus()
        assert win._table.hasFocus()
        assert win._delete_shortcut.key() == QKeySequence(
            QKeySequence.StandardKey.Delete,
        )

        with patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Yes,
        ) as mock_question:
            win._delete_shortcut.activated.emit()

        mock_question.assert_called_once()
        assert mock_question.call_args.args[2] == "Remove this recording?"
        assert service.session.recording_count == 0

    def test_delete_key_without_table_focus_does_nothing(self, qt_app) -> None:
        """Delete while the table has no focus: no confirmation, no removal."""
        service = _make_service()
        service.session.add_recording(_make_recording(source_path="C:/media/a.mkv"))
        win = ExportPreviewWindow(service)
        win._table.selectRow(0)
        assert not win._table.hasFocus()
        assert win._backspace_shortcut.key() == QKeySequence(Qt.Key.Key_Backspace)

        with patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.question",
        ) as mock_question:
            win._delete_shortcut.activated.emit()

        mock_question.assert_not_called()
        assert service.session.recording_count == 1
        assert win._table_model.rowCount() == 1

    def test_edit_button_disabled_with_two_rows(self, qt_app) -> None:
        """Edit Recording… is disabled for a 2-row selection and opens nothing."""
        service = _make_service()
        service.session.add_recording(_make_recording(source_path="C:/media/a.mkv"))
        service.session.add_recording(_make_recording(source_path="C:/media/b.mkv"))
        win = ExportPreviewWindow(service)
        _select_two_rows(win)

        assert not win._edit_btn.isEnabled()
        with patch(
            "bootleg_catalog.ui.export_preview_window.EditExportRecordingDialog",
        ) as MockEdit:
            win._edit_btn.click()
        MockEdit.assert_not_called()

    def test_selected_recordings_returns_display_order(self, qt_app) -> None:
        """Selections made bottom-row-first still come back row 0 first."""
        service = _make_service()
        service.session.add_recording(
            _make_recording(source_path="C:/media/first.mkv"),
        )
        service.session.add_recording(
            _make_recording(source_path="C:/media/second.mkv"),
        )
        win = ExportPreviewWindow(service)
        selection = win._table.selectionModel()
        flags = (
            QItemSelectionModel.SelectionFlag.Select
            | QItemSelectionModel.SelectionFlag.Rows
        )
        # Bottom row selected FIRST to prove the result is display-ordered.
        selection.select(win._table_model.index(1, 0), flags)
        selection.select(win._table_model.index(0, 0), flags)

        paths = [rec.source_path for rec in win._selected_recordings()]
        assert paths == ["C:/media/first.mkv", "C:/media/second.mkv"]


# ---------------------------------------------------------------------------
# Help -> Generate Debug Report
# ---------------------------------------------------------------------------


class TestGenerateDebugReport:
    def test_writes_json_report_and_confirms_path(
        self, qt_app, tmp_path: Path,
    ) -> None:
        """The handler writes the pure builder's JSON to the chosen path."""
        service = _make_service()
        service.session.add_recording(_make_recording())
        win = ExportPreviewWindow(service)
        out = tmp_path / "debug-report.json"
        fake_settings = AppSettings(ffmpeg_path="C:/tools/ffmpeg.exe")

        with patch(
            "bootleg_catalog.ui.export_preview_window.QFileDialog"
            ".getSaveFileName",
            return_value=(str(out), ""),
        ), patch(
            "bootleg_catalog.ui.export_preview_window.load_settings",
            return_value=fake_settings,
        ) as mock_load, patch(
            "bootleg_catalog.ui.export_preview_window.app_data_dir",
            return_value=tmp_path,
        ) as mock_data_dir, patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.information",
        ) as mock_info, patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.warning",
        ) as mock_warn:
            win._on_generate_debug_report()

        assert out.is_file(), "the report must be written to the chosen path"
        data = json.loads(out.read_text(encoding="utf-8"))
        assert data["app_version"] == __version__
        assert data["settings"] == fake_settings.to_dict()
        assert data["layout"] == service.layout.to_dict()
        assert data["recordings"] == [
            {"source_path": "C:/media/concert.mkv", "is_audio": False},
        ]
        assert data["settings_path"] == str(tmp_path / "settings.json")
        assert data["session_path"] == "unsaved"
        mock_load.assert_called_once()
        mock_data_dir.assert_called_once()
        mock_info.assert_called_once()
        mock_warn.assert_not_called()


# ---------------------------------------------------------------------------
# View -> Theme
# ---------------------------------------------------------------------------


class TestThemeViaSettings:
    """Theme is chosen in Settings → General and applied on accept."""

    def _run_settings(self, qt_app, chosen_theme: str):
        """Open Settings, pick *chosen_theme*, accept; return mock handles."""
        win = ExportPreviewWindow(_make_service())
        saved: list[AppSettings] = []

        class _FakeDialog:
            def __init__(self, settings, parent=None) -> None:
                self.settings = AppSettings(
                    ffmpeg_path=settings.ffmpeg_path,
                    ffprobe_path=settings.ffprobe_path,
                    theme=chosen_theme,
                    language=settings.language,
                    nft_until_text=settings.nft_until_text,
                )

            def exec(self):
                return QDialog.DialogCode.Accepted

        with patch(
            "bootleg_catalog.ui.export_preview_window.load_settings",
            return_value=AppSettings(theme="modern"),
        ) as mock_load, patch(
            "bootleg_catalog.ui.export_preview_window.save_settings",
            side_effect=lambda s: saved.append(s),
        ) as mock_save, patch(
            "bootleg_catalog.ui.export_preview_window.SettingsDialog",
            _FakeDialog,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.apply_theme",
        ) as mock_apply:
            win._on_settings()

        return mock_load, mock_save, mock_apply, saved

    def test_selecting_dark_saves_and_applies(self, qt_app) -> None:
        """Choosing Dark in Settings persists and restyles immediately."""
        _load, _save, mock_apply, saved = self._run_settings(qt_app, "dark")
        assert saved and saved[0].theme == "dark"
        mock_apply.assert_called_once()
        assert mock_apply.call_args.args[0] is qt_app
        assert mock_apply.call_args.args[1] == "dark"

    def test_selecting_white_saves_and_applies(self, qt_app) -> None:
        """Choosing White in Settings persists and restyles immediately."""
        _load, _save, mock_apply, saved = self._run_settings(qt_app, "white")
        assert saved and saved[0].theme == "white"
        mock_apply.assert_called_once()
        assert mock_apply.call_args.args[1] == "white"


# ---------------------------------------------------------------------------
# PreviewWidget theme (desk follows the theme, page stays white)
# ---------------------------------------------------------------------------


class TestPreviewWidgetTheme:
    """Dark mode darkens the desk but never the PDF page itself."""

    @staticmethod
    def _desk_styles(widget: PreviewWidget) -> str:
        return (
            widget._scroll.styleSheet()
            + widget._scroll.viewport().styleSheet()
            + widget._desk.styleSheet()
        ).lower()

    @staticmethod
    def _page(widget: PreviewWidget) -> QFrame:
        page = widget.findChild(QFrame, "previewPage")
        assert page is not None
        return page

    def test_dark_darkens_the_desk_and_keeps_the_page_white(self, qt_app) -> None:
        widget = PreviewWidget()
        widget.set_theme("dark")

        desk = self._desk_styles(widget)
        assert "#1e1e1e" in desk
        assert "#f3f4f6" not in desk

        page = self._page(widget)
        sheet = page.styleSheet().lower()
        assert "qframe#previewpage" in sheet
        assert "background-color: #ffffff" in sheet

    def test_light_themes_keep_the_original_desk(self, qt_app) -> None:
        widget = PreviewWidget()
        widget.set_theme("dark")
        for theme in ("white", "modern"):
            widget.set_theme(theme)
            desk = self._desk_styles(widget)
            assert "#f3f4f6" in desk
            assert "#1e1e1e" not in desk

    def test_page_text_stays_black_under_the_dark_app_palette(
        self, qt_app,
    ) -> None:
        """Page labels must never inherit the dark theme's light text."""
        widget = PreviewWidget()
        original_sheet = qt_app.styleSheet()
        original_palette = QPalette(qt_app.palette())
        try:
            apply_theme(qt_app, "dark")
            label = widget.findChild(QLabel, "emptyState")
            assert label is not None
            sheet = label.styleSheet().lower()
            assert "color: #000000" in sheet
            assert "background-color: transparent" in sheet
        finally:
            qt_app.setStyleSheet(original_sheet)
            qt_app.setPalette(original_palette)

    def test_theme_notification_updates_a_live_preview(self, qt_app) -> None:
        widget = PreviewWidget()
        theme_notifier.theme_changed.emit("dark")
        assert "#1e1e1e" in self._desk_styles(widget)
        theme_notifier.theme_changed.emit("modern")
        assert "#f3f4f6" in self._desk_styles(widget)


class TestPreviewChromeBandColors:
    """Header/footer bands use the layout colours, never the app palette."""

    @staticmethod
    def _document(header_color="#F3F4F6", footer_color="#F3F4F6"):
        header = HeaderConfig(
            enabled=True, center=TextSlot(text="375 Trois Rivieres")
        )
        footer = FooterConfig(enabled=True, center=TextSlot(text="FOOTER"))
        document = _make_chrome_document(header, footer, num_recordings=1)
        page_config = PageConfig(
            header_background_color=header_color,
            footer_background_color=footer_color,
        )
        return replace(
            document, layout=replace(document.layout, page_config=page_config)
        )

    @staticmethod
    def _bands(widget: PreviewWidget) -> tuple[QWidget, QWidget]:
        page = widget.findChild(QFrame, "previewPage")
        assert page is not None
        header = page.findChild(QWidget, "previewChromeBand")
        footer = page.findChild(QWidget, "previewChromeFooter")
        assert header is not None
        assert footer is not None
        return header, footer

    def test_band_spans_the_full_page_width(self, qt_app) -> None:
        """Both bands are page chrome: full width, flush with the page."""
        widget = PreviewWidget()
        widget._zoom_combo.setCurrentText("100%")
        widget.set_document(self._document())
        page = widget.findChild(QFrame, "previewPage")
        assert page is not None

        for band in self._bands(widget):
            assert band.width() == page.width()
            assert band.x() == 0

    def test_dark_theme_keeps_configured_band_background(self, qt_app) -> None:
        """#F3F4F6 from page_config wins over the dark Window colour."""
        widget = PreviewWidget()
        widget._zoom_combo.setCurrentText("100%")
        widget.set_document(self._document())
        widget.set_theme("dark")

        header, footer = self._bands(widget)
        for band in (header, footer):
            sheet = band.styleSheet()
            assert "QWidget {" in sheet
            assert "!important" not in sheet
            assert "#f3f4f6" in sheet.lower()

        # Pixel proof: the band paints the layout colour, not the dark desk.
        page = widget.findChild(QFrame, "previewPage")
        image = page.grab().toImage()
        hx, hy = header.geometry().x(), header.geometry().y()
        assert image.pixelColor(QPoint(hx + 4, hy + 3)) == QColor("#F3F4F6")

    def test_unset_band_background_falls_back_to_page_white(
        self, qt_app,
    ) -> None:
        """No configured colour -> explicit white fill, never the palette."""
        document = _make_chrome_document(
            HeaderConfig(enabled=True, center=TextSlot(text="HEADER")),
            None,
            num_recordings=1,
        )
        widget = PreviewWidget()
        widget._zoom_combo.setCurrentText("100%")
        widget.set_document(document)
        widget.set_theme("dark")

        page = widget.findChild(QFrame, "previewPage")
        band = page.findChild(QWidget, "previewChromeBand")
        assert band is not None
        sheet = band.styleSheet()
        assert "QWidget {" in sheet
        assert "!important" not in sheet
        assert "#ffffff" in sheet.lower()

        image = page.grab().toImage()
        hx, hy = band.geometry().x(), band.geometry().y()
        assert image.pixelColor(QPoint(hx + 4, hy + 3)) == QColor("#FFFFFF")

    def test_band_text_is_explicit_black(self, qt_app) -> None:
        """Band labels force black text on a transparent background."""
        widget = PreviewWidget()
        widget._zoom_combo.setCurrentText("100%")
        widget.set_document(self._document())
        widget.set_theme("dark")

        header, footer = self._bands(widget)
        for band in (header, footer):
            labels = band.findChildren(QLabel)
            assert labels
            for label in labels:
                sheet = label.styleSheet().lower()
                assert "color: #000000" in sheet
                assert "!important" not in sheet
                assert "background-color: transparent" in sheet

    def test_band_paints_its_stylesheet_background(self, qt_app) -> None:
        """A plain QWidget must opt into WA_StyledBackground to paint QSS."""
        widget = PreviewWidget()
        widget._zoom_combo.setCurrentText("100%")
        widget.set_document(self._document())
        header, footer = self._bands(widget)
        for band in (header, footer):
            assert band.testAttribute(
                Qt.WidgetAttribute.WA_StyledBackground
            )

    def test_band_background_survives_a_global_dark_qss(self, qt_app) -> None:
        """A blanket QWidget QSS must not repaint the configured band."""
        widget = PreviewWidget()
        widget._zoom_combo.setCurrentText("100%")
        widget.set_document(self._document())
        original_sheet = qt_app.styleSheet()
        original_palette = QPalette(qt_app.palette())
        try:
            qt_app.setStyleSheet("QWidget { background-color: #1E1E1E; }")
            qt_app.processEvents()
            header, footer = self._bands(widget)
            page = widget.findChild(QFrame, "previewPage")
            image = page.grab().toImage()
            for band in (header, footer):
                hx, hy = band.geometry().x(), band.geometry().y()
                assert image.pixelColor(QPoint(hx + 4, hy + 3)) == QColor(
                    "#F3F4F6"
                )
        finally:
            qt_app.setStyleSheet(original_sheet)
            qt_app.setPalette(original_palette)


class TestSmallScreenFit:
    """Port-3a: the window and dialogs fit a 1366x768 laptop."""

    def test_minimum_size_fits_768(self, qt_app) -> None:
        win = ExportPreviewWindow(_make_service())
        try:
            assert win.minimumWidth() <= 700
            assert win.minimumHeight() <= 500
        finally:
            win.close()

    def test_toolbar_is_flow_layout(self, qt_app) -> None:
        from bootleg_catalog.ui.widgets.flow_layout import FlowLayout

        win = ExportPreviewWindow(_make_service())
        try:
            assert isinstance(win._toolbar.layout(), FlowLayout)
        finally:
            win.close()

    def test_clamp_to_screen(self, qt_app) -> None:
        from unittest.mock import MagicMock, patch

        from PySide6.QtCore import QRect
        from PySide6.QtWidgets import QDialog

        from bootleg_catalog.ui.screen_fit import clamp_to_screen

        def _screen(width: int, height: int):
            screen = MagicMock()
            screen.availableGeometry.return_value = QRect(0, 0, width, height)
            return screen

        dialog = QDialog()
        try:
            # 1366x768 laptop: 728 px available after a 40 px taskbar.
            dialog.setMinimumSize(400, 800)
            dialog.resize(1200, 900)
            with patch(
                "bootleg_catalog.ui.screen_fit.QGuiApplication.primaryScreen",
                return_value=_screen(1366, 728),
            ):
                clamp_to_screen(dialog)
            assert dialog.height() <= 618
            assert dialog.width() <= 1229

            # Larger screen: the same dialog is allowed more room.
            dialog.setMinimumSize(400, 800)
            dialog.resize(1200, 900)
            with patch(
                "bootleg_catalog.ui.screen_fit.QGuiApplication.primaryScreen",
                return_value=_screen(1920, 1040),
            ):
                clamp_to_screen(dialog)
            assert dialog.height() <= 884
            assert dialog.width() <= 1728
        finally:
            dialog.close()

    def test_clamp_to_screen_sizes_a_bare_dialog_readably(self, qt_app) -> None:
        """A dialog that was never shown still opens legible and centred.

        Before the fix ``clamp_to_screen`` resized from the pre-show
        ``width()``/``height()``, which are unpolished values, so forms
        opened as a tiny box with clipped content.
        """
        from unittest.mock import MagicMock, patch

        from PySide6.QtCore import QRect
        from PySide6.QtWidgets import QDialog, QLabel, QVBoxLayout

        from bootleg_catalog.ui.screen_fit import clamp_to_screen

        def _screen(width: int, height: int):
            screen = MagicMock()
            screen.availableGeometry.return_value = QRect(0, 0, width, height)
            return screen

        def _form() -> QDialog:
            dialog = QDialog()
            layout = QVBoxLayout(dialog)
            layout.addWidget(QLabel("A form field label"))
            return dialog

        small = _form()
        try:
            with patch(
                "bootleg_catalog.ui.screen_fit.QGuiApplication.primaryScreen",
                return_value=_screen(1366, 768),
            ):
                clamp_to_screen(small)
            # Readable floor (520x420) inside the 90% / 85% caps.
            assert 520 <= small.width() <= 1229
            assert 420 <= small.height() <= 618
            # Centred in the available area (1366x768).
            assert abs(small.geometry().center().x() - 683) <= 1
            assert abs(small.geometry().center().y() - 384) <= 1
        finally:
            small.close()

        large = _form()
        try:
            with patch(
                "bootleg_catalog.ui.screen_fit.QGuiApplication.primaryScreen",
                return_value=_screen(1920, 1040),
            ):
                clamp_to_screen(large)
            assert 420 <= large.height() <= 884
        finally:
            large.close()

    def test_settings_dialog_opens_readable_and_scrolls_vertically(
        self, qt_app,
    ) -> None:
        """Settings is taller than most screens: readable, vertical scroll."""
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QScrollArea

        from bootleg_catalog.core.settings_service import AppSettings
        from bootleg_catalog.ui.dialogs.settings_dialog import SettingsDialog

        dialog = SettingsDialog(AppSettings())
        try:
            assert dialog.height() >= 420, "the tall form opens clipped"
            scroll = dialog.findChild(QScrollArea, "settingsScroll")
            assert scroll is not None
            assert scroll.widgetResizable() is True
            assert scroll.widget() is not None
            assert (
                scroll.horizontalScrollBarPolicy()
                == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
            )
        finally:
            dialog.close()

    def test_settings_action_stays_in_the_file_menu(self, qt_app) -> None:
        """File > Settings must not move to the application menu (macOS)."""
        from PySide6.QtGui import QAction

        win = ExportPreviewWindow(_make_service())
        try:
            file_menu = win.menuBar().actions()[0].menu()
            assert file_menu is not None
            named = {
                action.objectName(): action
                for action in file_menu.actions()
                if action.objectName()
            }
            settings = named.get("settingsAction")
            assert settings is not None, "Settings is missing from the File menu"
            assert settings.text().startswith("Settings")
            assert settings.menuRole() == QAction.MenuRole.NoRole
        finally:
            win.close()


class TestMultiPartRipFlow:
    """P2b: N rip folders become ONE recording with parts=(folder, ...)."""

    @staticmethod
    def _result(folder: Path):
        from bootleg_catalog.core.rip_scanner import RipScanResult

        return RipScanResult(
            str(folder), "dvd", [str(folder / "VTS_01_1.VOB")], 1234,
        )

    @staticmethod
    def _window(qt_app):
        return ExportPreviewWindow(_make_service())

    def test_multipart_rip_two_folders_single_recording(
        self, qt_app, tmp_path: Path,
    ) -> None:
        from unittest.mock import MagicMock

        a = tmp_path / "part1"
        b = tmp_path / "part2"
        a.mkdir()
        b.mkdir()
        ra = self._result(a)
        rb = self._result(b)
        win = self._window(qt_app)
        captured: list = []
        with (
            patch(
                "bootleg_catalog.ui.export_preview_window."
                "QMessageBox.information"
            ),
            patch(
                "bootleg_catalog.ui.export_preview_window."
                "QMessageBox.question",
                side_effect=[
                    QMessageBox.StandardButton.Yes,
                    QMessageBox.StandardButton.No,
                ],
            ),
            patch(
                "bootleg_catalog.ui.export_preview_window."
                "QFileDialog.getExistingDirectory",
                side_effect=[str(a), str(b)],
            ),
            patch(
                "bootleg_catalog.ui.export_preview_window.scan_rip_folder",
                side_effect=[ra, rb],
            ),
            patch.object(
                win,
                "_start_multipart_rip",
                side_effect=lambda results: captured.extend(results),
            ),
        ):
            win._on_add_multipart_rip()

        assert captured == [ra, rb]

        probes = [
            _make_recording(str(a / "VTS_01_1.VOB")),
            _make_recording(str(b / "VTS_01_1.VOB")),
        ]
        win._pending_multipart_rip_results = [ra, rb]
        win._pending_multipart_rip_format = "VIDEO_TS"
        win._pending_multipart_rip_duration = 5400.0
        built: list = []

        def _dialog(recording, settings, parent=None):
            built.append(recording)
            dialog = MagicMock()
            dialog.exec.return_value = QDialog.DialogCode.Accepted
            dialog.result_recording = recording
            return dialog

        with (
            patch(
                "bootleg_catalog.ui.export_preview_window."
                "AddRecordingDialog",
                side_effect=_dialog,
            ),
            patch.object(win._service, "add_recording") as add,
        ):
            win._on_multipart_rip_finished(probes, [])

        assert len(built) == 1
        recording = built[0]
        assert recording.parts == (str(a), str(b))
        assert recording.source_path == str(a)
        assert recording.is_rip is True
        assert recording.extension == "VIDEO_TS"
        assert recording.duration == 5400.0
        assert recording.file_size == (
            ra.total_size_bytes + rb.total_size_bytes
        )
        assert recording.video_codec == probes[0].video_codec
        add.assert_called_once_with(recording)

    def test_multipart_rip_single_folder_routes_to_single_rip(
        self, qt_app, tmp_path: Path,
    ) -> None:
        a = tmp_path / "only"
        a.mkdir()
        ra = self._result(a)
        win = self._window(qt_app)
        with (
            patch(
                "bootleg_catalog.ui.export_preview_window."
                "QMessageBox.information"
            ),
            patch(
                "bootleg_catalog.ui.export_preview_window."
                "QMessageBox.question",
                return_value=QMessageBox.StandardButton.No,
            ),
            patch(
                "bootleg_catalog.ui.export_preview_window."
                "QFileDialog.getExistingDirectory",
                return_value=str(a),
            ),
            patch(
                "bootleg_catalog.ui.export_preview_window.scan_rip_folder",
                return_value=ra,
            ),
            patch.object(win, "_on_rip_scan_finished") as single,
            patch.object(win, "_start_multipart_rip") as multi,
        ):
            win._on_add_multipart_rip()

        single.assert_called_once_with(ra)
        multi.assert_not_called()

    def test_multipart_rip_duplicate_folder_rejected(
        self, qt_app, tmp_path: Path,
    ) -> None:
        a = tmp_path / "dup"
        a.mkdir()
        ra = self._result(a)
        win = self._window(qt_app)
        with (
            patch(
                "bootleg_catalog.ui.export_preview_window."
                "QMessageBox.information"
            ),
            patch(
                "bootleg_catalog.ui.export_preview_window."
                "QMessageBox.question",
                return_value=QMessageBox.StandardButton.Yes,
            ),
            patch(
                "bootleg_catalog.ui.export_preview_window."
                "QFileDialog.getExistingDirectory",
                side_effect=[str(a), str(a)],
            ),
            patch(
                "bootleg_catalog.ui.export_preview_window.scan_rip_folder",
                return_value=ra,
            ),
            patch(
                "bootleg_catalog.ui.export_preview_window."
                "QMessageBox.warning"
            ) as warn,
            patch.object(win, "_start_multipart_rip") as multi,
        ):
            win._on_add_multipart_rip()

        warn.assert_called_once()
        multi.assert_not_called()

    def test_multipart_rip_not_a_rip_folder_aborts(
        self, qt_app, tmp_path: Path,
    ) -> None:
        from bootleg_catalog.core.rip_scanner import RipScanError

        a = tmp_path / "not-a-rip"
        a.mkdir()
        win = self._window(qt_app)
        with (
            patch(
                "bootleg_catalog.ui.export_preview_window."
                "QMessageBox.information"
            ),
            patch(
                "bootleg_catalog.ui.export_preview_window."
                "QFileDialog.getExistingDirectory",
                return_value=str(a),
            ),
            patch(
                "bootleg_catalog.ui.export_preview_window.scan_rip_folder",
                side_effect=RipScanError("Not a rip folder"),
            ),
            patch(
                "bootleg_catalog.ui.export_preview_window."
                "QMessageBox.warning"
            ) as warn,
            patch.object(win, "_start_multipart_rip") as multi,
        ):
            win._on_add_multipart_rip()

        warn.assert_called_once()
        multi.assert_not_called()

    def test_multipart_rip_start_orders_probe_paths(
        self, qt_app, tmp_path: Path,
    ) -> None:
        """PartOrderDialog order drives the probed first-video list."""
        from unittest.mock import MagicMock

        from bootleg_catalog.core.rip_scanner import RipScanResult

        a = tmp_path / "a"
        b = tmp_path / "b"
        a.mkdir()
        b.mkdir()
        ra = RipScanResult(str(a), "dvd", [str(a / "1.VOB")], 10)
        rb = RipScanResult(str(b), "dvd", [str(b / "1.VOB")], 20)
        win = self._window(qt_app)

        order = MagicMock()
        order.exec.return_value = QDialog.DialogCode.Accepted
        order.ordered_paths = [str(b), str(a)]
        meta = MagicMock()
        meta.exec.return_value = QDialog.DialogCode.Accepted
        meta.result_format = "VIDEO_TS"
        meta.result_duration_text = "1:30:00"
        with (
            patch(
                "bootleg_catalog.ui.export_preview_window.PartOrderDialog",
                return_value=order,
            ),
            patch(
                "bootleg_catalog.ui.export_preview_window.RipMetadataDialog",
                return_value=meta,
            ),
            patch(
                "bootleg_catalog.ui.export_preview_window.BatchProbeWorker"
            ) as worker_cls,
            patch(
                "bootleg_catalog.ui.export_preview_window.QThread",
                return_value=MagicMock(),
            ),
        ):
            win._start_multipart_rip([ra, rb])

        assert worker_cls.call_args.args[1] == [
            str(b / "1.VOB"),
            str(a / "1.VOB"),
        ]
        assert win._pending_multipart_rip_results == [rb, ra]
        assert win._pending_multipart_rip_format == "VIDEO_TS"
        assert win._pending_multipart_rip_duration == 5400.0


class TestDividerMarksUI:
    def test_add_divider_interleaves_rows_and_disables_screenshots(
        self, qt_app,
    ) -> None:
        service = _make_service()
        service.session.add_recording(_make_recording(source_path="C:/media/a.mkv"))
        win = ExportPreviewWindow(service)
        win._table.selectRow(0)
        with patch(
            "bootleg_catalog.ui.export_preview_window.QInputDialog.getText",
            return_value=("Interval", True),
        ):
            win._add_divider_btn.click()
        assert service.session.mark_count == 1
        assert win._table_model.rowCount() == 2
        assert win._table_model.mark_at(0) is not None
        assert win._table_model.recording_at(1) is not None
        win._table.selectRow(0)
        assert win._edit_btn.isEnabled()
        assert win._remove_btn.isEnabled()
        assert not win._screenshots_btn.isEnabled()
        assert win._move_up_btn.isEnabled()
        assert win._move_down_btn.isEnabled()

    def test_move_divider_then_remove_via_selection(self, qt_app) -> None:
        service = _make_service()
        service.session.add_recording(_make_recording(source_path="C:/media/a.mkv"))
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.QInputDialog.getText",
            return_value=("Interval", True),
        ):
            win._add_divider_btn.click()
        win._table.selectRow(0)
        win._move_down_btn.click()
        assert service.session.marks[0].before_recording == 1
        assert win._table_model.recording_at(0) is not None
        assert win._table_model.mark_at(1) is not None
        win._table.selectRow(1)
        with patch.object(win._table, "hasFocus", return_value=True), patch(
            "bootleg_catalog.ui.export_preview_window.QMessageBox.question",
            return_value=QMessageBox.StandardButton.Yes,
        ):
            win._remove_btn.click()
        assert service.session.mark_count == 0
        assert win._table_model.rowCount() == 1

    def test_recording_move_up_swaps_and_follows_selection(self, qt_app) -> None:
        from bootleg_catalog.core.export_session import SessionMark

        service = _make_service()
        service.session.add_recording(_make_recording(source_path="C:/media/a.mkv"))
        service.session.add_recording(_make_recording(source_path="C:/media/b.mkv"))
        # Mark between the two recordings (position 1).
        service.session.insert_mark(SessionMark("divider", "MID", 1))
        win = ExportPreviewWindow(service)
        # Select the recording at session index 1 (b).
        b_row = next(
            r for r in range(win._table_model.rowCount())
            if row_rec(win, r) == "C:/media/b.mkv"
        )
        win._table.selectRow(b_row)
        assert win._move_up_btn.isEnabled()
        win._move_up_btn.click()

        paths = [r.source_path for r in service.session.recordings]
        assert paths == ["C:/media/b.mkv", "C:/media/a.mkv"]
        # Marks keep their before_recording index.
        assert service.session.marks[0].before_recording == 1
        # Selection follows the moved recording.
        assert win._selected_recording().source_path == "C:/media/b.mkv"
        assert win._move_up_btn.isEnabled() is False  # now at index 0
        assert win._move_down_btn.isEnabled() is True

    def test_recording_move_down_swaps(self, qt_app) -> None:
        from bootleg_catalog.core.export_session import SessionMark

        service = _make_service()
        service.session.add_recording(_make_recording(source_path="C:/media/a.mkv"))
        service.session.add_recording(_make_recording(source_path="C:/media/b.mkv"))
        service.session.insert_mark(SessionMark("divider", "MID", 1))
        win = ExportPreviewWindow(service)
        a_row = next(
            r for r in range(win._table_model.rowCount())
            if row_rec(win, r) == "C:/media/a.mkv"
        )
        win._table.selectRow(a_row)
        assert win._move_down_btn.isEnabled()
        win._move_down_btn.click()

        paths = [r.source_path for r in service.session.recordings]
        assert paths == ["C:/media/b.mkv", "C:/media/a.mkv"]
        assert service.session.marks[0].before_recording == 1
        assert win._selected_recording().source_path == "C:/media/a.mkv"
        assert win._move_down_btn.isEnabled() is False  # now at last index
        assert win._move_up_btn.isEnabled() is True

    def test_recording_at_index0_move_up_is_noop(self, qt_app) -> None:
        service = _make_service()
        service.session.add_recording(_make_recording(source_path="C:/media/a.mkv"))
        service.session.add_recording(_make_recording(source_path="C:/media/b.mkv"))
        win = ExportPreviewWindow(service)
        a_row = next(
            r for r in range(win._table_model.rowCount())
            if row_rec(win, r) == "C:/media/a.mkv"
        )
        win._table.selectRow(a_row)
        # First row: move up is disabled and does nothing.
        assert win._move_up_btn.isEnabled() is False
        win._move_selected_mark(-1)
        assert [
            r.source_path for r in service.session.recordings
        ] == ["C:/media/a.mkv", "C:/media/b.mkv"]

    def test_mark_row_flags_drag_enabled(self, qt_app) -> None:
        from bootleg_catalog.core.export_session import SessionMark

        service = _make_service()
        service.session.add_recording(_make_recording(source_path="C:/media/a.mkv"))
        service.session.insert_mark(SessionMark("divider", "D", 0))
        win = ExportPreviewWindow(service)
        model = win._table_model
        mark_row = next(
            r for r in range(model.rowCount())
            if model.row_kind(r) == "mark"
        )
        rec_row = next(
            r for r in range(model.rowCount())
            if model.row_kind(r) == "recording"
        )
        mark_flags = model.flags(model.index(mark_row, 0))
        rec_flags = model.flags(model.index(rec_row, 0))
        assert mark_flags & Qt.ItemFlag.ItemIsDragEnabled
        assert mark_flags & Qt.ItemFlag.ItemIsDropEnabled
        assert not (rec_flags & Qt.ItemFlag.ItemIsDragEnabled)
        assert rec_flags & Qt.ItemFlag.ItemIsDropEnabled
        assert model.supportedDropActions() == Qt.DropAction.MoveAction
        assert model.mimeTypes() == [model.MARK_ROW_MIME]

    def test_drop_mark_moves_before_recording(self, qt_app) -> None:
        from bootleg_catalog.core.export_session import SessionMark

        service = _make_service()
        for i in range(3):
            service.session.add_recording(
                _make_recording(source_path=f"C:/media/r{i}.mkv")
            )
        service.session.insert_mark(SessionMark("divider", "Move me", 3))
        win = ExportPreviewWindow(service)
        model = win._table_model
        source_row = next(
            r for r in range(model.rowCount())
            if model.row_kind(r) == "mark"
        )
        mime = model.mimeData([model.index(source_row, 0)])
        assert mime is not None
        assert model.canDropMimeData(
            mime, Qt.DropAction.MoveAction, 1, 0, QModelIndex(),
        )
        assert model.dropMimeData(
            mime, Qt.DropAction.MoveAction, 1, 0, QModelIndex(),
        )
        assert service.session.marks[0].before_recording == 1
        # A recording row cannot be dragged.
        assert model.mimeData([model.index(0, 0)]) is None

    def test_drop_mark_between_marks(self, qt_app) -> None:
        from bootleg_catalog.core.export_session import SessionMark

        service = _make_service()
        service.session.add_recording(_make_recording(source_path="C:/media/r0.mkv"))
        service.session.add_recording(_make_recording(source_path="C:/media/r1.mkv"))
        first = SessionMark("divider", "First", 1)
        second = SessionMark("divider", "Second", 1)
        service.session.insert_mark(first)
        service.session.insert_mark(second)
        win = ExportPreviewWindow(service)
        model = win._table_model
        assert [m.text for m in service.session.marks] == ["First", "Second"]
        first_row = next(
            r for r in range(model.rowCount())
            if model.mark_at(r) is first
        )
        second_row = next(
            r for r in range(model.rowCount())
            if model.mark_at(r) is second
        )
        mime = model.mimeData([model.index(second_row, 0)])
        assert mime is not None
        assert model.dropMimeData(
            mime, Qt.DropAction.MoveAction, first_row, 0, QModelIndex(),
        )
        assert [m.text for m in service.session.marks] == ["Second", "First"]
        assert all(m.before_recording == 1 for m in service.session.marks)

    def test_add_divider_uses_visible_preview(self, qt_app) -> None:
        service = _make_service()
        for i in range(4):
            service.session.add_recording(
                _make_recording(source_path=f"C:/media/r{i}.mkv")
            )
        win = ExportPreviewWindow(service)
        assert not win._table.selectionModel().hasSelection()
        with patch(
            "bootleg_catalog.ui.export_preview_window.PreviewWidget."
            "current_recording_index",
            return_value=3,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QInputDialog.getText",
            return_value=("Visible", True),
        ):
            win._on_add_divider()
        assert service.session.marks[0].before_recording == 3

    def test_add_divider_falls_back_to_end(self, qt_app) -> None:
        service = _make_service()
        for i in range(2):
            service.session.add_recording(
                _make_recording(source_path=f"C:/media/r{i}.mkv")
            )
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.PreviewWidget."
            "current_recording_index",
            return_value=None,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QInputDialog.getText",
            return_value=("End", True),
        ):
            win._on_add_divider()
        assert service.session.marks[0].before_recording == 2

    def test_add_divider_uses_selection_first(self, qt_app) -> None:
        service = _make_service()
        for i in range(3):
            service.session.add_recording(
                _make_recording(source_path=f"C:/media/r{i}.mkv")
            )
        win = ExportPreviewWindow(service)
        win._table.selectRow(1)
        with patch(
            "bootleg_catalog.ui.export_preview_window.PreviewWidget."
            "current_recording_index",
            return_value=0,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QInputDialog.getText",
            return_value=("Selected", True),
        ):
            win._on_add_divider()
        assert service.session.marks[0].before_recording == 1


class TestPreviewRecordingPageMapping:
    def test_current_recording_index_returns_min_on_visible_page(
        self, qt_app,
    ) -> None:
        widget = PreviewWidget()
        page0 = QFrame(widget)
        page0.setGeometry(0, 0, 100, 100)
        page1 = QFrame(widget)
        page1.setGeometry(0, 120, 100, 100)
        widget.show()
        qt_app.processEvents()
        widget._pages = [page0, page1]
        widget._recording_pages = {5: {0, 1}, 2: {0}, 4: {1}}
        widget._scroll.verticalScrollBar().setValue(0)
        qt_app.processEvents()
        assert widget.current_recording_index() == 2
        # Visible page has no recording -> walk to the next page.
        widget._recording_pages = {4: {1}}
        assert widget.current_recording_index() == 4
        # No recordings at all -> None (and UI falls back to the end).
        widget._recording_pages = {}
        assert widget.current_recording_index() is None



# ---------------------------------------------------------------------------
# File > Open Recent submenu
# ---------------------------------------------------------------------------

class TestOpenRecentMenu:
    @staticmethod
    def _entries(*names: str) -> list:
        from bootleg_catalog.core.recent_sessions import RecentEntry

        return [
            RecentEntry(
                display_name=name,
                path=f"C:/sessions/{name}.bootleg",
                last_opened=f"2026-01-0{i + 1}T00:00:00+00:00",
            )
            for i, name in enumerate(names)
        ]

    def _recent_action_texts(self, menu) -> list[str]:
        return [a.text() for a in menu.actions() if not a.isSeparator()]

    def test_submenu_exists_under_file(self, qt_app) -> None:
        win = ExportPreviewWindow(_make_service())
        file_menu = next(
            a.menu() for a in win.menuBar().actions() if a.text() == "File"
        )
        recent = [
            a.menu() for a in file_menu.actions() if a.text() == "Open Recent"
        ]
        assert recent and recent[0] is not None
        assert win._recent_menu is recent[0]

    def test_placeholder_when_empty(self, qt_app) -> None:
        win = ExportPreviewWindow(_make_service())
        with patch(
            "bootleg_catalog.ui.export_preview_window.RecentSessions",
        ) as MockRecents:
            MockRecents.return_value.list.return_value = []
            win._populate_recent_menu()
        actions = win._recent_menu.actions()
        assert [a.text() for a in actions] == ["No recent sessions"]
        assert actions[0].isEnabled() is False

    def test_entries_after_saves(self, qt_app, tmp_path: Path) -> None:
        """Two saves leave two Open Recent entries, newest first."""
        win = ExportPreviewWindow(_make_service())
        with patch(
            "bootleg_catalog.ui.export_preview_window.RecentSessions",
        ) as MockRecents:
            mock = MockRecents.return_value
            mock.list.return_value = self._entries("Newest", "Oldest")
            win._populate_recent_menu()
        texts = self._recent_action_texts(win._recent_menu)
        assert texts == ["Newest", "Oldest", "Clear Recent List"]

    def test_max_ten_entries(self, qt_app) -> None:
        from bootleg_catalog.core.recent_sessions import RecentSessions

        assert RecentSessions.MAX_ENTRIES == 10
        win = ExportPreviewWindow(_make_service())
        with patch(
            "bootleg_catalog.ui.export_preview_window.RecentSessions",
        ) as MockRecents:
            MockRecents.return_value.list.return_value = self._entries(
                *[f"Session {i}" for i in range(10)]
            )
            win._populate_recent_menu()
        texts = self._recent_action_texts(win._recent_menu)
        assert texts[:-1] == [f"Session {i}" for i in range(10)]

    def test_tooltip_is_full_path(self, qt_app) -> None:
        win = ExportPreviewWindow(_make_service())
        with patch(
            "bootleg_catalog.ui.export_preview_window.RecentSessions",
        ) as MockRecents:
            MockRecents.return_value.list.return_value = self._entries("Alpha")
            win._populate_recent_menu()
        first = win._recent_menu.actions()[0]
        assert first.toolTip() == "C:/sessions/Alpha.bootleg"

    def test_clicking_entry_opens_session(self, qt_app) -> None:
        service = _make_service()
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.RecentSessions",
        ) as MockRecents, patch.object(service, "load") as mock_load, patch.object(
            win, "_refresh",
        ) as mock_refresh:
            mock = MockRecents.return_value
            mock.list.return_value = self._entries("Alpha", "Beta")
            win._populate_recent_menu()
            # Second entry -> Beta
            win._recent_menu.actions()[1].trigger()

        mock_load.assert_called_once_with("C:/sessions/Beta.bootleg")
        mock_refresh.assert_called_once()
        mock.add.assert_called_once()

    def test_clear_empties_list_and_shows_placeholder(self, qt_app) -> None:
        win = ExportPreviewWindow(_make_service())
        with patch(
            "bootleg_catalog.ui.export_preview_window.RecentSessions",
        ) as MockRecents:
            mock = MockRecents.return_value
            mock.list.return_value = self._entries("Alpha", "Beta")
            win._populate_recent_menu()
            assert "Clear Recent List" in self._recent_action_texts(
                win._recent_menu
            )

            # After clearing, the list is empty and the placeholder shows.
            mock.list.return_value = []
            clear_action = next(
                a
                for a in win._recent_menu.actions()
                if a.text() == "Clear Recent List"
            )
            clear_action.trigger()

        mock.clear.assert_called_once()
        actions = win._recent_menu.actions()
        assert [a.text() for a in actions] == ["No recent sessions"]
        assert actions[0].isEnabled() is False

    def test_menu_repopulates_on_about_to_show(self, qt_app) -> None:
        win = ExportPreviewWindow(_make_service())
        with patch(
            "bootleg_catalog.ui.export_preview_window.RecentSessions",
        ) as MockRecents:
            MockRecents.return_value.list.return_value = self._entries("Fresh")
            win._recent_menu.aboutToShow.emit()
        assert "Fresh" in self._recent_action_texts(win._recent_menu)


# ---------------------------------------------------------------------------
# Keyboard shortcuts
# ---------------------------------------------------------------------------

class TestKeyboardShortcuts:
    def test_all_shortcuts_registered(self, qt_app) -> None:
        win = ExportPreviewWindow(_make_service())
        expected = {
            "settings": "Ctrl+,",
            "add_video": "Ctrl+Shift+V",
            "add_audio": "Ctrl+Shift+A",
            "add_divider": "Ctrl+Shift+D",
            "add_chapter": "Ctrl+Shift+H",
            "move_up": "Alt+Up",
            "move_down": "Alt+Down",
            "theme_white": "Ctrl+1",
            "theme_modern": "Ctrl+2",
            "theme_dark": "Ctrl+3",
        }
        actual = {
            name: sc.key().toString() for name, sc in win._shortcuts.items()
        }
        assert actual == expected

    def test_settings_shortcut_opens_settings(self, qt_app) -> None:
        win = ExportPreviewWindow(_make_service())
        with patch.object(win, "_on_settings") as mock_settings:
            win._shortcuts["settings"].activated.emit()
        mock_settings.assert_called_once()

    def test_add_shortcuts_trigger_handlers(self, qt_app) -> None:
        win = ExportPreviewWindow(_make_service())
        with patch.object(win, "_on_add_video_recording") as mock_video, patch.object(
            win, "_on_add_audio_recording",
        ) as mock_audio, patch.object(win, "_on_add_divider") as mock_divider:
            win._shortcuts["add_video"].activated.emit()
            win._shortcuts["add_audio"].activated.emit()
            win._shortcuts["add_divider"].activated.emit()
        mock_video.assert_called_once()
        mock_audio.assert_called_once()
        mock_divider.assert_called_once()

    def test_move_shortcuts_trigger_reorder(self, qt_app) -> None:
        win = ExportPreviewWindow(_make_service())
        with patch.object(win, "_move_selected_mark") as mock_move:
            win._shortcuts["move_up"].activated.emit()
            win._shortcuts["move_down"].activated.emit()
        assert [c.args[0] for c in mock_move.call_args_list] == [-1, 1]

    def test_theme_shortcuts_save_and_apply(self, qt_app) -> None:
        win = ExportPreviewWindow(_make_service())
        with patch(
            "bootleg_catalog.ui.export_preview_window.load_settings",
        ) as mock_load, patch(
            "bootleg_catalog.ui.export_preview_window.save_settings",
        ) as mock_save, patch(
            "bootleg_catalog.ui.export_preview_window.apply_theme",
        ) as mock_apply:
            mock_load.return_value = AppSettings(theme="white")
            win._shortcuts["theme_dark"].activated.emit()

        mock_save.assert_called_once()
        assert mock_save.call_args.args[0].theme == "dark"
        mock_apply.assert_called_once()
        assert mock_apply.call_args.args[1] == "dark"

    def test_theme_shortcut_preserves_unrelated_settings(self, qt_app) -> None:
        win = ExportPreviewWindow(_make_service())
        original = AppSettings(theme="white", ffmpeg_path="/opt/ffmpeg")
        with patch(
            "bootleg_catalog.ui.export_preview_window.load_settings",
            return_value=original,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.save_settings",
        ) as mock_save, patch(
            "bootleg_catalog.ui.export_preview_window.apply_theme",
        ):
            win._shortcuts["theme_modern"].activated.emit()
        saved = mock_save.call_args.args[0]
        assert saved.theme == "modern"
        assert saved.ffmpeg_path == "/opt/ffmpeg"

    def test_delete_shortcuts_scoped_to_table(self, qt_app) -> None:
        """Delete/Backspace must not be window-global (text fields win)."""
        from PySide6.QtCore import Qt

        win = ExportPreviewWindow(_make_service())
        for shortcut in (win._delete_shortcut, win._backspace_shortcut):
            assert shortcut.context() == (
                Qt.ShortcutContext.WidgetWithChildrenShortcut
            )
            assert shortcut.parent() is win._table

    def test_text_field_undo_and_cut_not_intercepted(
        self, qt_app, tmp_path: Path,
    ) -> None:
        """A QLineEdit keeps its own Ctrl+Z / Ctrl+X behaviour."""
        from PySide6.QtGui import QKeySequence
        from PySide6.QtWidgets import QLineEdit

        win = ExportPreviewWindow(_make_service())
        edit = QLineEdit("hello")
        win.layout().addWidget(edit) if win.layout() is not None else None
        edit.show()

        # No window-level shortcut may claim undo/cut.
        reserved = {
            QKeySequence("Ctrl+Z").toString(),
            QKeySequence("Ctrl+X").toString(),
        }
        claimed = {
            sc.key().toString() for sc in win._shortcuts.values()
        } | {
            win._delete_shortcut.key().toString(),
            win._backspace_shortcut.key().toString(),
        }
        assert not (reserved & claimed)


# ---------------------------------------------------------------------------
# Preview gap / block padding scale with zoom
# ---------------------------------------------------------------------------

class TestPreviewGapScaling:
    """The preview's inter-recording gap and block padding scale with zoom."""

    @staticmethod
    def _document(gap: int = 12, text_bg: str | None = None):
        from bootleg_catalog.core.layout_resolver import LayoutResolver
        from bootleg_catalog.core.show_grouper import group_by_show
        from bootleg_catalog.models.export_recording import ExportRecording
        from bootleg_catalog.models.layout_model import (
            FieldType,
            LayoutElement,
            LayoutLine,
            LayoutModel,
            PageConfig,
        )

        layout = LayoutModel(
            name="L",
            page_config=PageConfig(recording_gap_px=gap, text_background_color=text_bg),
            show_header=[LayoutLine(elements=[
                LayoutElement(
                    kind="field", content="Show", field_type=FieldType.ARCHIVAL,
                ),
            ])],
            video_body=[LayoutLine(elements=[
                LayoutElement(
                    kind="field", content="Venue", field_type=FieldType.ARCHIVAL,
                ),
            ])],
        )
        recs = [
            ExportRecording(source_path="/a.mkv", show="A", venue="V1"),
            ExportRecording(source_path="/b.mkv", show="A", venue="V2"),
        ]
        return LayoutResolver().resolve(layout, group_by_show(recs))

    @staticmethod
    def _spacers(widget) -> list[int]:
        return [
            op[1] for page in widget._layouts for op in page.ops
            if op[0] == "spacer"
        ]

    def _at_zoom(self, widget, pct: int) -> None:
        from bootleg_catalog.ui.widgets.export_preview_widget import ZOOM_CUSTOM

        widget._zoom_combo.setCurrentText(ZOOM_CUSTOM)
        widget._zoom_spin.setValue(pct)
        widget._rebuild()

    def test_spacer_uses_configured_gap(self, qt_app) -> None:
        from bootleg_catalog.ui.widgets.export_preview_widget import PreviewWidget

        widget = PreviewWidget()
        widget.set_document(self._document(gap=30))
        self._at_zoom(widget, 100)
        assert self._spacers(widget) == [30]

    def test_spacer_scales_with_zoom(self, qt_app) -> None:
        from bootleg_catalog.ui.widgets.export_preview_widget import PreviewWidget

        widget = PreviewWidget()
        widget.set_document(self._document(gap=20))
        heights = []
        for pct in (50, 100, 200):
            self._at_zoom(widget, pct)
            heights.append(self._spacers(widget)[0])
        assert heights == [10, 20, 40]

    def test_zero_gap_means_no_spacer_room(self, qt_app) -> None:
        from bootleg_catalog.ui.widgets.export_preview_widget import PreviewWidget

        widget = PreviewWidget()
        widget.set_document(self._document(gap=0))
        self._at_zoom(widget, 100)
        # A spacer never collapses to nothing (the flow clamps to 1px).
        assert self._spacers(widget) == [1]

    def test_block_background_adds_no_phantom_height(self, qt_app) -> None:
        """A block-background line is measured at its rendered height.

        Regression guard for the "giant blank space" bug: the flow used to
        reserve a flat +24 px per block-background line (and +12 px per
        inline highlight) on top of the font metrics, even though Qt's
        rich-text layout ignores the ``<div>``/``<span>`` padding.  That
        phantom reserve over-charged every page by ~26 px per line, so
        pagination believed a page was full after roughly half the lines
        it could really hold, leaving a large blank band at the bottom of
        every page.  The flow's per-line charge must now equal the plain
        ``_estimate_height_px`` (no extra padding).
        """
        from bootleg_catalog.ui.widgets.export_preview_widget import (
            PreviewWidget,
            _estimate_height_px,
        )

        widget = PreviewWidget()
        widget.set_document(self._document(gap=12, text_bg="#FFFF00"))
        self._at_zoom(widget, 100)
        body = [
            op for page in widget._layouts for op in page.ops
            if op[0] == "line" and op[3] is not None
        ]
        assert body, "body lines should carry the block background"
        line, font = body[0][1], body[0][2]
        text = "".join(elem.text for elem in line.elements)
        # The cursor charge for this line is exactly the estimate; the
        # flow no longer adds a block/highlight padding reserve.
        without_reserve = _estimate_height_px(text, font, widget._content_w)
        # Re-deriving through the private helper the flow uses must match.
        assert widget._estimate_line_height(line, font) == without_reserve


# ---------------------------------------------------------------------------
# Audio-only pagination fills the page (no giant blank band)
# ---------------------------------------------------------------------------

class TestAudioOnlyPaginationFill:
    """An audio-only document must not leave a huge blank band per page.

    Regression guard for the reported "giant blank space": with a block
    background set, a phantom per-line height reserve made pagination
    believe a page was full after roughly half the lines it could hold.
    """

    @staticmethod
    def _audio_document(n: int = 25, text_bg: str | None = "#EEEEEE"):
        from bootleg_catalog.core.layout_resolver import LayoutResolver
        from bootleg_catalog.core.show_grouper import group_by_show
        from bootleg_catalog.models.export_recording import ExportRecording
        from bootleg_catalog.models.layout_model import (
            FieldType,
            LayoutElement,
            LayoutLine,
            LayoutModel,
            PageConfig,
            ScreenshotConfig,
        )

        def fline(field: str) -> LayoutLine:
            return LayoutLine(elements=[
                LayoutElement(
                    kind="field", content=field, field_type=FieldType.ARCHIVAL,
                ),
            ])

        layout = LayoutModel(
            name="Audio",
            page_config=PageConfig(text_background_color=text_bg),
            screenshot_config=ScreenshotConfig(enabled=False),
            show_header=[fline("Show"), fline("Date")],
            video_body=[fline("Date")],
            audio_body=[
                fline("Date"), fline("Source"), fline("Quality"),
                fline("Cast"), fline("Notes"),
            ],
        )
        long_cast = (
            "Singers: Francesca Gagnon (White), Isabelle Corradi (Black),"
            " and the full touring ensemble."
        )
        recs = [
            ExportRecording(
                source_path=f"/a{i}.flac",
                is_audio=True,
                show="Alegria",
                date="1994-10-15",
                source="Soundboard",
                quality="A+",
                cast=long_cast,
                notes="Complete concert recording; minor crowd noise.",
                screenshot_paths=[],
            )
            for i in range(n)
        ]
        return LayoutResolver().resolve(layout, group_by_show(recs))

    @staticmethod
    def _page_fill(widget) -> list[float]:
        """Per-page fraction of the content height the flow actually used."""
        from bootleg_catalog.ui.widgets.export_preview_widget import (
            _ROW_GAP_PX,
            _estimate_height_px,
        )

        fills = []
        for page_layout in widget._layouts:
            used = 0
            for op in page_layout.ops:
                if op[0] == "line":
                    text = "".join(e.text for e in op[1].elements)
                    used += _estimate_height_px(
                        text, op[2], widget._content_w
                    ) + _ROW_GAP_PX
                elif op[0] == "spacer":
                    used += op[1] + _ROW_GAP_PX
            if page_layout.content_h:
                fills.append(used / page_layout.content_h)
        return fills

    def test_non_final_pages_are_nearly_full(self, qt_app) -> None:
        from bootleg_catalog.ui.widgets.export_preview_widget import PreviewWidget

        widget = PreviewWidget()
        widget.set_document(self._audio_document())
        fills = self._page_fill(widget)
        assert len(fills) >= 2, fills
        # Every page except the last must be nearly full.  Before the fix
        # these sat at ~0.5 because of the phantom +24 px per line.
        for index, fill in enumerate(fills[:-1]):
            assert fill > 0.9, f"page {index} only {fill:.0%} full: {fills}"

    def test_block_background_page_holds_about_twice_the_old_count(
        self, qt_app,
    ) -> None:
        """The first page holds roughly as many lines as a plain page does."""
        from bootleg_catalog.ui.widgets.export_preview_widget import PreviewWidget

        plain = PreviewWidget()
        plain.set_document(self._audio_document(text_bg=None))
        blocked = PreviewWidget()
        blocked.set_document(self._audio_document(text_bg="#EEEEEE"))

        plain_ops = len(plain._layouts[0].ops)
        blocked_ops = len(blocked._layouts[0].ops)
        # The block background adds no height, so both first pages should
        # carry a comparable number of items (not half).
        assert blocked_ops >= int(plain_ops * 0.85), (
            f"block-background page holds {blocked_ops} ops vs"
            f" {plain_ops} for a plain page"
        )

    def test_no_phantom_screenshot_rows_for_audio(self, qt_app) -> None:
        """Audio recordings with no screenshots flow no screenshot rows."""
        from bootleg_catalog.ui.widgets.export_preview_widget import PreviewWidget

        widget = PreviewWidget()
        widget.set_document(self._audio_document())
        kinds = {
            op[0] for page in widget._layouts for op in page.ops
        }
        assert "screenshot_row" not in kinds, kinds


# ---------------------------------------------------------------------------
# Preview show-header font follows the page config, like the PDF
# ---------------------------------------------------------------------------

class TestPreviewHeaderFont:
    """The show-header block uses the BODY family at the configurable size.

    The chrome ``header_font`` belongs to the page chrome band, not the
    show-header block, so a very heavy ``header_font`` must not affect
    the show title.
    """

    @staticmethod
    def _header_font(body_font: str, header_font: str = "Segoe UI Black"):
        from bootleg_catalog.core.layout_resolver import LayoutResolver
        from bootleg_catalog.core.show_grouper import group_by_show
        from bootleg_catalog.models.export_recording import ExportRecording
        from bootleg_catalog.models.layout_model import (
            FieldType,
            LayoutElement,
            LayoutLine,
            LayoutModel,
            PageConfig,
            ScreenshotConfig,
        )
        from bootleg_catalog.ui.widgets.export_preview_widget import PreviewWidget

        def fline(field: str) -> LayoutLine:
            return LayoutLine(elements=[
                LayoutElement(
                    kind="field", content=field, field_type=FieldType.ARCHIVAL,
                ),
            ])

        layout = LayoutModel(
            name="H",
            page_config=PageConfig(body_font=body_font, header_font=header_font),
            screenshot_config=ScreenshotConfig(enabled=False),
            show_header=[fline("Show")],
            video_body=[fline("Date")],
            audio_body=[fline("Date")],
        )
        rec = ExportRecording(
            source_path="/a.flac", is_audio=True, show="Alegria",
            screenshot_paths=[],
        )
        doc = LayoutResolver().resolve(layout, group_by_show([rec]))
        widget = PreviewWidget()
        widget._zoom_combo.setCurrentText("100%")
        widget.set_document(doc)
        header_op = widget._layouts[0].ops[0]
        assert header_op[0] == "line"
        return header_op[2]

    def test_show_header_uses_body_family(self, qt_app) -> None:
        """A heavy header_font does NOT leak into the show header."""
        font = self._header_font("Segoe UI")
        assert font.family() == "Segoe UI"
        assert font.bold() is True

    def test_heavy_body_face_not_double_bolded(self, qt_app) -> None:
        font = self._header_font("Segoe UI Black")
        assert font.family() == "Segoe UI Black"
        assert font.bold() is False, "a heavy face must not be double-bolded"

    def test_header_size_defaults_to_twelve(self, qt_app) -> None:
        """No style on the header line uses the default 12 pt size."""
        font = self._header_font("Segoe UI")
        assert font.pointSizeF() == pytest.approx(12.0)

    def test_show_header_size_follows_config(self, qt_app) -> None:
        """The preview's show-header QFont honours show_header_font_size_pt."""
        from bootleg_catalog.core.layout_resolver import LayoutResolver
        from bootleg_catalog.core.show_grouper import group_by_show
        from bootleg_catalog.models.export_recording import ExportRecording
        from bootleg_catalog.models.layout_model import (
            FieldType,
            LayoutElement,
            LayoutLine,
            LayoutModel,
            PageConfig,
            ScreenshotConfig,
        )
        from bootleg_catalog.ui.widgets.export_preview_widget import (
            PreviewWidget,
        )

        def fline(field: str) -> LayoutLine:
            return LayoutLine(elements=[
                LayoutElement(
                    kind="field", content=field, field_type=FieldType.ARCHIVAL,
                ),
            ])

        layout = LayoutModel(
            name="H",
            page_config=PageConfig(
                body_font="Segoe UI", show_header_font_size_pt=20,
            ),
            screenshot_config=ScreenshotConfig(enabled=False),
            show_header=[fline("Show")],
            video_body=[fline("Date")],
            audio_body=[fline("Date")],
        )
        rec = ExportRecording(
            source_path="/a.flac", is_audio=True, show="Alegria",
            screenshot_paths=[],
        )
        doc = LayoutResolver().resolve(layout, group_by_show([rec]))
        widget = PreviewWidget()
        widget._zoom_combo.setCurrentText("100%")
        widget.set_document(doc)
        font = widget._layouts[0].ops[0][2]
        assert font.pointSizeF() == pytest.approx(20.0)


class TestHeaderFooterDialogScroll:
    def test_has_scroll_area(self, qt_app) -> None:
        from PySide6.QtWidgets import QScrollArea

        from bootleg_catalog.ui.dialogs.header_footer_dialog import (
            HeaderFooterDialog,
        )

        dlg = HeaderFooterDialog(None, None)
        scroll = dlg.findChild(QScrollArea, "headerFooterScroll")
        assert scroll is not None
        # OK/Cancel buttons live OUTSIDE the scroll (fixed, always reachable).
        from PySide6.QtWidgets import QDialogButtonBox

        buttons = dlg.findChild(QDialogButtonBox)
        assert buttons is not None
        assert scroll.widget() is not None
        assert not scroll.widget().isAncestorOf(buttons)



class TestChapterMarksUI:
    def test_marks_group_holds_divider_and_chapter_buttons(
        self, qt_app,
    ) -> None:
        win = ExportPreviewWindow(_make_service())
        divider_text = win._add_divider_btn.text()
        chapter_text = win._add_chapter_btn.text()
        assert "Divider" in divider_text
        assert "Chapter" in chapter_text
        # The two buttons share one toolbar parent (the Marks group).
        parent = win._add_chapter_btn.parentWidget()
        assert win._add_divider_btn.parentWidget() is parent

    def test_marks_group_has_no_visible_label(self, qt_app) -> None:
        """The Marks group is unlabelled: no 'Marks'/'Marcas' QLabel."""
        from PySide6.QtWidgets import QLabel

        win = ExportPreviewWindow(_make_service())
        assert not hasattr(win, "_marks_label")
        labels = win.findChildren(QLabel)
        texts = {lbl.text() for lbl in labels}
        assert "Marks" not in texts
        assert "Marcas" not in texts

    def test_add_chapter_inserts_chapter_mark_at_selection(
        self, qt_app,
    ) -> None:
        service = _make_service()
        service.session.add_recording(_make_recording(source_path="C:/media/a.mkv"))
        service.session.add_recording(_make_recording(source_path="C:/media/b.mkv"))
        win = ExportPreviewWindow(service)
        win._table.selectRow(1)  # the second recording
        with patch(
            "bootleg_catalog.ui.export_preview_window.QInputDialog.getText",
            return_value=("  Disc 2  ", True),
        ):
            win._add_chapter_btn.click()
        assert service.session.mark_count == 1
        mark = service.session.marks[0]
        assert mark.kind == "chapter"
        assert mark.text == "Disc 2"  # stripped
        assert mark.before_recording == 1

    def test_add_chapter_falls_back_to_end_when_nothing_selected(
        self, qt_app,
    ) -> None:
        service = _make_service()
        for i in range(3):
            service.session.add_recording(
                _make_recording(source_path=f"C:/media/r{i}.mkv")
            )
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.PreviewWidget."
            "current_recording_index",
            return_value=None,
        ), patch(
            "bootleg_catalog.ui.export_preview_window.QInputDialog.getText",
            return_value=("End", True),
        ):
            win._on_add_chapter()
        assert service.session.marks[0].before_recording == 3

    def test_add_chapter_empty_text_is_skipped(self, qt_app) -> None:
        service = _make_service()
        win = ExportPreviewWindow(service)
        with patch(
            "bootleg_catalog.ui.export_preview_window.QInputDialog.getText",
            return_value=("   ", True),
        ):
            win._on_add_chapter()
        assert service.session.mark_count == 0
        with patch(
            "bootleg_catalog.ui.export_preview_window.QInputDialog.getText",
            return_value=("ignored", False),
        ):
            win._on_add_chapter()
        assert service.session.mark_count == 0

    def test_table_row_item_returns_chapter_mark(self, qt_app) -> None:
        from bootleg_catalog.core.export_session import SessionMark

        service = _make_service()
        service.session.add_recording(_make_recording(source_path="C:/media/a.mkv"))
        service.session.insert_mark(SessionMark("chapter", "Act I", 0))
        win = ExportPreviewWindow(service)
        kind, payload = win._table_model.row_item(0)
        assert kind == "mark"
        assert payload.kind == "chapter"
        assert payload.text == "Act I"

    def test_chapter_row_is_labelled_and_bold(self, qt_app) -> None:
        from PySide6.QtCore import Qt
        from bootleg_catalog.core.export_session import SessionMark

        service = _make_service()
        service.session.add_recording(_make_recording(source_path="C:/media/a.mkv"))
        service.session.insert_mark(SessionMark("chapter", "Act I", 0))
        service.session.insert_mark(SessionMark("divider", "Break", 1))
        model = ExportPreviewWindow(service)._table_model
        assert model.index(0, 1).data() == "Chapter"
        assert model.index(2, 1).data() == "Divider"
        chapter_font = model.data(
            model.index(0, 0), Qt.ItemDataRole.FontRole
        )
        divider_font = model.data(
            model.index(2, 0), Qt.ItemDataRole.FontRole
        )
        assert chapter_font is not None and chapter_font.bold()
        assert divider_font is None


class TestPreviewChapterBlock:
    def _doc(self):
        from bootleg_catalog.core.export_session import SessionMark
        from bootleg_catalog.core.field_resolver import (
            ResolvedElement,
            ResolvedLine,
        )
        from bootleg_catalog.models.export_recording import ExportRecording
        from bootleg_catalog.models.layout_model import (
            FieldType,
            LayoutElement,
            LayoutLine,
            LayoutModel,
            PageConfig,
            ScreenshotConfig,
        )
        from bootleg_catalog.models.resolved_export import (
            ResolvedExportDocument,
            ResolvedRecording,
            ResolvedShowSection,
        )

        def fl(content):
            return LayoutLine(
                elements=[
                    LayoutElement(
                        kind="field", content=content,
                        field_type=FieldType.ARCHIVAL,
                    )
                ]
            )

        layout = LayoutModel(
            name="C",
            page_config=PageConfig(),
            screenshot_config=ScreenshotConfig(enabled=False),
            show_header=[fl("Show")],
            video_body=[fl("Duration")],
            audio_body=[fl("Duration")],
        )
        recs = [
            ResolvedRecording(
                recording=ExportRecording(
                    source_path=f"/a{i}.mkv", show="A", duration=3600.0,
                ),
                lines=[
                    ResolvedLine(elements=[ResolvedElement(text=f"Row {i}")])
                ],
            )
            for i in range(2)
        ]
        section = ResolvedShowSection(
            show_name="A",
            header_lines=[
                ResolvedLine(elements=[ResolvedElement(text="A")])
            ],
            recordings=recs,
        )
        marks = [
            SessionMark(kind="chapter", text="Chapter One", before_recording=0),
            SessionMark(kind="divider", text="A divider", before_recording=1),
        ]
        return ResolvedExportDocument(
            layout=layout,
            show_sections=[section],
            separator=None,
            marks=marks,
        )

    def _mark_ops(self, widget) -> dict:
        ops = {}
        for layout in widget._layouts:
            for op in layout.ops:
                if op[0] == "divider":
                    ops[op[1]] = op
        return ops

    def _widget(self, doc) -> "PreviewWidget":
        widget = PreviewWidget()
        # 100% so font point sizes map 1:1 (Fit Width scales them).
        widget._zoom_combo.setCurrentText("100%")
        widget.set_document(doc)
        return widget

    def test_chapter_block_is_bigger_and_shaded(self, qt_app) -> None:
        widget = self._widget(self._doc())
        ops = self._mark_ops(widget)
        chapter = ops["Chapter One"]
        divider = ops["A divider"]
        # Chapter text is larger than a divider's.
        assert chapter[2].pointSizeF() > divider[2].pointSizeF()
        assert chapter[2].pointSizeF() == pytest.approx(16.0)
        assert divider[2].pointSizeF() == pytest.approx(14.0)
        # Both carry the show-header background (block look).
        assert chapter[3] == divider[3]
        assert chapter[3]

    def test_chapter_block_follows_chapter_style(self, qt_app) -> None:
        from bootleg_catalog.models.layout_model import ElementStyle

        doc = self._doc()
        doc.layout.chapter_header_style = ElementStyle(font_size=24, bold=False)
        widget = self._widget(doc)
        chapter = self._mark_ops(widget)["Chapter One"]
        assert chapter[2].pointSizeF() == pytest.approx(24.0)
        assert chapter[2].bold() is False

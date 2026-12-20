"""Tests for the Qt-native layout PDF exporter.

The exporter renders through Qt's own PDF backend — a
``QTextDocument`` fed the full-document HTML (``build_document_html``)
printed to a ``QPdfWriter``.  Assertions therefore work at two levels:

* the PDF file — created, non-empty, ``%PDF`` header, loadable by
  ``QPdfDocument`` with the expected page count / page size; and
* the exact HTML handed to the renderer (captured call-through at the
  ``build_document_html`` hand-off) plus ``QTextDocument.toPlainText``
  of that markup — the content Qt actually prints.

Validation (latin-1, destination, screenshots) and the slot-resolution
helpers are engine-agnostic and unchanged from the fpdf2 era.
"""

from __future__ import annotations

import gc
import os
import re
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from PySide6.QtGui import QTextDocument
from PySide6.QtPdf import QPdfDocument
from PySide6.QtWidgets import QApplication

from bootleg_catalog.core.field_resolver import ResolvedElement, ResolvedLine
from bootleg_catalog.core.layout_pdf_exporter import (
    LayoutPDFExportError,
    _BODY_FONT_SIZE_PT,
    _HEADER_FONT_SIZE_PT,
    build_document_html,
    export_layout_pdf,
    resolve_logo_slot,
    resolve_text_slot,
)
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


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def qt_app():
    """A process-wide QApplication (offscreen), mirroring the preview tests."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


@pytest.fixture(autouse=True)
def _drain(qt_app):
    """Give every test a live Qt application and collect afterwards."""
    yield
    gc.collect()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_recording(
    source_path: str = "C:/media/concert.mkv",
    title: str | None = None,
    show: str | None = None,
    **overrides,
) -> ExportRecording:
    defaults = dict(
        source_path=source_path,
        title=title,
        show=show,
        extension=".mkv",
        file_size=1_000_000_000,
        duration=7200.0,
        video_codec="h264",
        audio_codec="aac",
        screenshot_paths=[],
    )
    defaults.update(overrides)
    return ExportRecording(**defaults)


def _make_layout(**overrides) -> LayoutModel:
    defaults = dict(
        name="Test Layout",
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
    defaults.update(overrides)
    return LayoutModel(**defaults)


def _make_resolved_recording(
    source_path: str = "C:/media/concert.mkv",
    lines: list[ResolvedLine] | None = None,
    **rec_overrides,
) -> ResolvedRecording:
    if lines is None:
        lines = [ResolvedLine(elements=[ResolvedElement(text="2:00:00")])]
    rec = _make_recording(source_path=source_path, **rec_overrides)
    return ResolvedRecording(recording=rec, lines=lines)


def _make_document(
    show_name: str = "Test Show",
    recordings: list[ResolvedRecording] | None = None,
    **layout_overrides,
) -> ResolvedExportDocument:
    if recordings is None:
        recordings = [_make_resolved_recording()]
    layout = _make_layout(**layout_overrides)
    section = ResolvedShowSection(
        show_name=show_name,
        header_lines=[ResolvedLine(elements=[ResolvedElement(text=show_name)])],
        recordings=recordings,
    )
    return ResolvedExportDocument(
        layout=layout,
        show_sections=[section],
        separator="\u2500",
    )


def _make_small_jpeg(path: Path) -> Path:
    """Create a minimal valid JPEG file for testing."""
    from PIL import Image
    img = Image.new("RGB", (64, 48), color=(128, 64, 32))
    img.save(path, "JPEG")
    return path


def _make_small_png(path: Path, size: tuple[int, int] = (100, 50)) -> Path:
    """Create a minimal valid PNG file for logo/screenshot tests."""
    from PIL import Image
    img = Image.new("RGB", size, color=(10, 20, 30))
    img.save(path, "PNG")
    return path


def _make_long_recording(num_lines: int, **rec_overrides) -> ResolvedRecording:
    """A recording whose body renders *num_lines* plain lines.

    Qt paginates on its own; the count only needs to be large enough
    to flow onto several pages (120 lines span multiple A4 pages).
    """
    lines = [
        ResolvedLine(elements=[ResolvedElement(text=f"Line {i:03d}")])
        for i in range(num_lines)
    ]
    return _make_resolved_recording(lines=lines, **rec_overrides)


def _make_two_section_document(
    separator: str | None,
    **layout_overrides,
) -> ResolvedExportDocument:
    """A document with two show sections.

    The separator only draws *between* sections (``section_idx > 0``),
    so a single-section document would never exercise it.
    """
    sections = [
        ResolvedShowSection(
            show_name=f"Show {i}",
            header_lines=[
                ResolvedLine(elements=[ResolvedElement(text=f"Show {i}")])
            ],
            recordings=[
                _make_resolved_recording(source_path=f"C:/media/show{i}.mkv")
            ],
        )
        for i in (1, 2)
    ]
    return ResolvedExportDocument(
        layout=_make_layout(**layout_overrides),
        show_sections=sections,
        separator=separator,
    )


def _export_capture_html(
    document: ResolvedExportDocument,
    out_path: Path,
    **kwargs,
) -> tuple[Path, str]:
    """Export, capturing the exact HTML handed to QTextDocument.

    The exporter builds its markup through the module-level
    ``build_document_html``; patching it call-through records the very
    string the Qt renderer turns into the PDF, so "the PDF contains X"
    assertions below check that string (plus the parsed document text)
    instead of guessing at PDF content-stream internals.
    """
    import bootleg_catalog.core.layout_pdf_exporter as exporter_mod

    captured: dict[str, str] = {}
    real_build = exporter_mod.build_document_html

    def spy(*args, **kw):
        html = real_build(*args, **kw)
        captured["html"] = html
        return html

    with patch.object(exporter_mod, "build_document_html", side_effect=spy):
        result = exporter_mod.export_layout_pdf(document, out_path, **kwargs)
    assert "html" in captured, "the export never built its document HTML"
    return result, captured["html"]


def _document_text(html: str) -> str:
    """The plain text Qt prints — QTextDocument's own parse of *html*.

    Non-breaking spaces (used to pin the preview's literal double
    spaces) are shown as regular spaces so assertions read like the
    source text.
    """
    doc = QTextDocument()
    doc.setHtml(html)
    return doc.toPlainText().replace("\u00a0", " ")


def _assert_pdf_created(path: Path) -> int:
    """Assert *path* is a valid, non-empty PDF; return its page count."""
    assert path.exists(), f"no PDF produced at {path}"
    raw = path.read_bytes()
    assert len(raw) > 0, "the produced PDF is empty"
    assert raw[:5] == b"%PDF-", f"not a PDF: {raw[:8]!r}"
    pdf = QPdfDocument()
    pdf.load(str(path))
    assert pdf.status() == QPdfDocument.Status.Ready, (
        f"Qt could not load the produced PDF: {pdf.errorString()!r}"
    )
    pages = pdf.pageCount()
    assert pages >= 1
    pdf.close()
    return pages


def _pdf_page_image_counts(path: Path) -> list[int]:
    """Embedded-image draw ops (``Do``) per PDF page content stream.

    Qt compresses the streams, so this walks them directly: each page
    stream opens with Qt's ``/GSa gs`` graphics-state setup (the XMP
    metadata, font and image streams never do), and each screenshot is
    drawn with an image XObject ``Do`` operator — which is what "the
    picture landed on page N" means in the produced file.  The page
    marker is deliberately not ``BT``: the offscreen test platform has
    an empty font database, so text may paint nothing at all here.
    """
    import zlib

    data = path.read_bytes()
    counts: list[int] = []
    for match in re.finditer(rb"stream\r?\n(.*?)endstream", data, re.S):
        raw = match.group(1)
        try:
            stream = zlib.decompress(raw)
        except Exception:
            stream = raw
        if b"/GSa gs" not in stream:
            continue  # metadata / font / image stream, not a page
        counts.append(stream.count(b" Do"))
    return counts


def _enclosing_style(html: str, marker: str) -> str:
    """The style attribute of the innermost element opening before *marker*."""
    idx = html.index(marker)
    start = html.rfind('style="', 0, idx)
    assert start != -1, f"no styled element contains {marker!r}"
    end = html.index('"', start + len('style="'))
    return html[start + len('style="'):end]


def _standard_text_line_height() -> int:
    """The chrome band's standard line height: body font at 10 pt."""
    from PySide6.QtGui import QFont, QFontMetrics

    from bootleg_catalog.core.layout_pdf_exporter import (
        _CHROME_STANDARD_PT,
        _load_font,
    )

    font = QFont(_load_font(PageConfig().body_font))
    font.setPointSizeF(_CHROME_STANDARD_PT)
    return QFontMetrics(font).height()


def _capture_chrome_ops(
    document: ResolvedExportDocument,
    out_path: Path,
    **kwargs,
) -> tuple[Path, str, list[dict]]:
    """Export, capturing the HTML and the chrome op plans.

    Patches ``build_document_html`` (call-through, like
    ``_export_capture_html``) and ``_chrome_ops`` (one entry per band:
    header first, then footer, with the resolved row, the geometry
    flags and the produced ops) — so chrome content, fonts, colours
    and band geometry are asserted without parsing PDF streams.
    """
    import bootleg_catalog.core.layout_pdf_exporter as exporter_mod

    captured_html: dict[str, str] = {}
    real_build = exporter_mod.build_document_html
    real_ops = exporter_mod._chrome_ops

    def build_spy(*args, **kw):
        html = real_build(*args, **kw)
        captured_html["html"] = html
        return html

    bands: list[dict] = []

    def ops_spy(row, page_config, *, at_top, family, footer=False):
        ops = real_ops(
            row, page_config, at_top=at_top, family=family, footer=footer,
        )
        bands.append({
            "row": row,
            "at_top": at_top,
            "family": family,
            "footer": footer,
            "ops": ops,
        })
        return ops

    with patch.object(
        exporter_mod, "build_document_html", side_effect=build_spy,
    ), patch.object(exporter_mod, "_chrome_ops", side_effect=ops_spy):
        result = exporter_mod.export_layout_pdf(document, out_path, **kwargs)
    assert "html" in captured_html, "the export never built its document HTML"
    return result, captured_html["html"], bands


def _pdf_page_streams(path: Path) -> list[bytes]:
    """Decompressed page content streams of *path*, in page order.

    Qt compresses the streams; each page stream opens with its
    ``/GSa gs`` graphics-state setup (the XMP metadata, font and image
    streams never do) — the same marker ``_pdf_page_image_counts``
    uses, so this works on the offscreen platform where the font
    database may be empty.
    """
    import zlib

    data = path.read_bytes()
    streams: list[bytes] = []
    for match in re.finditer(rb"stream\r?\n(.*?)endstream", data, re.S):
        raw = match.group(1)
        try:
            stream = zlib.decompress(raw)
        except Exception:
            stream = raw
        if b"/GSa gs" in stream:
            streams.append(stream)
    return streams


def _fill_rects(stream: bytes) -> list[tuple[tuple, tuple]]:
    """``(rgb, (x, y, w, h))`` for every filled rectangle in *stream*.

    Walks the stream in position order, pairing each ``scn`` fill
    colour with the next ``re`` rectangle (Qt emits the colour first,
    then ``/GSa gs``, then the rect — text runs have no ``re``).
    Coordinates are device pixels, y-down, exactly as passed to the
    painter.
    """
    events: list[tuple[int, str, tuple]] = []
    for match in re.finditer(
        rb"([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s+scn", stream,
    ):
        events.append((
            match.start(), "color",
            tuple(float(match.group(i)) for i in (1, 2, 3)),
        ))
    for match in re.finditer(
        rb"([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s+re", stream,
    ):
        events.append((
            match.start(), "rect",
            tuple(float(match.group(i)) for i in (1, 2, 3, 4)),
        ))
    events.sort(key=lambda item: item[0])
    rects: list[tuple[tuple, tuple]] = []
    color = None
    for _pos, kind, value in events:
        if kind == "color":
            color = value
        elif color is not None:
            rects.append((color, value))
    return rects


def _rgb(hex_color: str) -> tuple[float, float, float]:
    """#RRGGBB as the 0..1 triple the PDF stream stores."""
    return (
        int(hex_color[1:3], 16) / 255,
        int(hex_color[3:5], 16) / 255,
        int(hex_color[5:7], 16) / 255,
    )


def _rects_of_color(
    stream: bytes, hex_color: str, tol: float = 1e-3,
) -> list[tuple]:
    """Filled rects in *stream* painted in *hex_color* (as rects)."""
    target = _rgb(hex_color)
    return [
        rect
        for color, rect in _fill_rects(stream)
        if all(abs(a - b) <= tol for a, b in zip(color, target))
    ]


def _text_runs_of_color(stream: bytes, hex_color: str, tol: float = 1e-3) -> bool:
    """Whether *stream* sets *hex_color* as a text fill before a BT run.

    The chrome text pen colour appears as an ``scn`` immediately
    before the ``BT`` that draws it; background fills are followed by
    a ``re`` instead, so this distinguishes painted text from bands.
    """
    target = _rgb(hex_color)
    events: list[tuple[int, str, tuple]] = []
    for match in re.finditer(
        rb"([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s+scn", stream,
    ):
        events.append((
            match.start(), "color",
            tuple(float(match.group(i)) for i in (1, 2, 3)),
        ))
    for match in re.finditer(rb"\sBT\b", stream):
        events.append((match.start(), "text", ()))
    events.sort(key=lambda item: item[0])
    color = None
    for _pos, kind, value in events:
        if kind == "color":
            color = value
        elif color is not None and all(
            abs(a - b) <= tol for a, b in zip(color, target)
        ):
            return True
    return False


def _screenshot_document(
    paths: list[str],
    n: int = 2,
    **layout_overrides,
) -> ResolvedExportDocument:
    """A document whose recording body is a resolved [Screenshot:N]."""
    from bootleg_catalog.core.field_resolver import FieldResolver
    from bootleg_catalog.core.layout_text import parse_layout_lines

    body = parse_layout_lines(f"[Screenshot:{n}]")
    rec = _make_recording(screenshot_paths=list(paths))
    resolver = FieldResolver()
    resolved_lines = [resolver.resolve_line(line, rec)[0] for line in body]
    recording = ResolvedRecording(recording=rec, lines=resolved_lines)
    return _make_document(recordings=[recording], video_body=body,
                          **layout_overrides)


# Qt's offscreen platform never scans the system font directory, so its
# font database starts EMPTY and no text op is emitted at all.  Chrome
# TEXT forensics (does the painter really draw the slot?) therefore
# load one system TTF as an application font for the duration of the
# test and remove it again on teardown.
@pytest.fixture
def installed_fonts():
    """Yield the family name of a loaded Arial, restoring the database."""
    from PySide6.QtGui import QFontDatabase

    import bootleg_catalog.core.layout_pdf_exporter as exporter_mod

    exporter_mod._ensure_gui_application()
    path = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / "arial.ttf"
    font_id = QFontDatabase.addApplicationFont(str(path))
    families = QFontDatabase.applicationFontFamilies(font_id)
    try:
        yield families[0] if families else "Arial"
    finally:
        QFontDatabase.removeApplicationFont(font_id)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestLayoutPDFExport:
    def test_empty_document(self, tmp_path: Path) -> None:
        """Empty document (no sections) creates a valid PDF."""
        layout = _make_layout()
        doc = ResolvedExportDocument(
            layout=layout,
            show_sections=[],
            separator=None,
        )
        out = tmp_path / "empty.pdf"
        result = export_layout_pdf(doc, out)
        assert result == out.resolve()
        assert _assert_pdf_created(result) == 1

    def test_one_show_no_recordings(self, tmp_path: Path) -> None:
        """One show section with zero recordings still renders the header."""
        layout = _make_layout()
        section = ResolvedShowSection(
            show_name="Empty Show",
            header_lines=[ResolvedLine(elements=[ResolvedElement(text="Empty Show")])],
            recordings=[],
        )
        doc = ResolvedExportDocument(
            layout=layout,
            show_sections=[section],
            separator=None,
        )
        out = tmp_path / "empty_show.pdf"
        result, html = _export_capture_html(doc, out)

        assert _assert_pdf_created(result) == 1
        assert "Empty Show" in html

    def test_one_show_one_recording(self, tmp_path: Path) -> None:
        """One show with one recording produces a non-empty PDF."""
        doc = _make_document()
        out = tmp_path / "one_show.pdf"
        result = export_layout_pdf(doc, out)
        assert _assert_pdf_created(result) == 1

    def test_two_shows(self, tmp_path: Path) -> None:
        """Two show sections are both rendered."""
        rec1 = _make_resolved_recording(
            source_path="C:/media/show1.mkv",
            lines=[ResolvedLine(elements=[ResolvedElement(text="Show 1 recording")])],
        )
        rec2 = _make_resolved_recording(
            source_path="C:/media/show2.mkv",
            lines=[ResolvedLine(elements=[ResolvedElement(text="Show 2 recording")])],
        )
        section1 = ResolvedShowSection(
            show_name="Show 1",
            header_lines=[ResolvedLine(elements=[ResolvedElement(text="Show 1")])],
            recordings=[rec1],
        )
        section2 = ResolvedShowSection(
            show_name="Show 2",
            header_lines=[ResolvedLine(elements=[ResolvedElement(text="Show 2")])],
            recordings=[rec2],
        )
        doc = ResolvedExportDocument(
            layout=_make_layout(),
            show_sections=[section1, section2],
            separator="\u2500",
        )
        out = tmp_path / "two_shows.pdf"
        result, html = _export_capture_html(doc, out)

        assert _assert_pdf_created(result) >= 1
        text = _document_text(html)
        assert "Show 1" in text
        assert "Show 2" in text
        assert "Show 1 recording" in text
        assert "Show 2 recording" in text

    def test_two_shows_no_forced_page_break(self, tmp_path: Path) -> None:
        """Two short shows that fit one page stay on one page.

        Sections flow; only Qt's own pagination may add pages.  The
        fpdf2-era bug this replaces forced ``add_page()`` before every
        section after the first.
        """
        doc = _make_two_section_document("\u2500")
        out = tmp_path / "two_shows_one_page.pdf"
        result, _html = _export_capture_html(doc, out)

        assert _assert_pdf_created(result) == 1

    def test_recording_with_multiple_lines_and_styles(self, tmp_path: Path) -> None:
        """Multiple lines with mixed styles render and carry their spans."""
        lines = [
            ResolvedLine(elements=[
                ResolvedElement(text="Title: ", style=ElementStyle(bold=True)),
                ResolvedElement(text="My Bootleg"),
            ]),
            ResolvedLine(elements=[
                ResolvedElement(text="Duration: ", style=ElementStyle(italic=True)),
                ResolvedElement(text="2:00:00"),
            ]),
            ResolvedLine(elements=[
                ResolvedElement(
                    text="IMPORTANT",
                    style=ElementStyle(font_size=14, bold=True, color="#FF0000"),
                ),
            ]),
        ]
        rec = _make_resolved_recording(lines=lines)
        doc = _make_document(recordings=[rec])
        out = tmp_path / "styled.pdf"
        result, html = _export_capture_html(doc, out)

        assert _assert_pdf_created(result) == 1
        text = _document_text(html)
        assert "Title: My Bootleg" in text
        assert "Duration: 2:00:00" in text
        assert "<b>Title: </b>" in html
        assert "<i>Duration: </i>" in html
        assert '<span style="color:#FF0000;"><b>IMPORTANT</b></span>' in html

    def test_output_path_is_absolute(self, tmp_path: Path) -> None:
        """Returned path is always absolute."""
        doc = _make_document()
        out = tmp_path / "abs.pdf"
        result = export_layout_pdf(doc, out)
        assert result.is_absolute()

    # -- Screenshots --

    def test_no_screenshots_when_none_passed(self, tmp_path: Path) -> None:
        """screenshot_paths_by_recording=None → no screenshots rendered."""
        doc = _make_document()
        out = tmp_path / "no_screenshots.pdf"
        result, html = _export_capture_html(doc, out)

        assert _assert_pdf_created(result) == 1
        assert "<img" not in html

    def test_one_screenshot(self, tmp_path: Path) -> None:
        """One screenshot renders as one embedded image."""
        img = _make_small_jpeg(tmp_path / "shot.jpg")
        doc = _screenshot_document([str(img)], n=1)
        screenshots = {"C:/media/concert.mkv": [str(img)]}
        out = tmp_path / "one_shot.pdf"
        result, html = _export_capture_html(
            doc, out, screenshot_paths_by_recording=screenshots,
        )

        assert _assert_pdf_created(result) == 1
        assert html.count("<img") == 1

    def test_three_screenshots_grid(self, tmp_path: Path) -> None:
        """[Screenshot:3] with 3 files renders 3 images."""
        paths = [_make_small_png(tmp_path / f"shot{i}.png") for i in range(3)]
        doc = _screenshot_document([str(p) for p in paths], n=3)
        out = tmp_path / "three_shots.pdf"
        result, html = _export_capture_html(doc, out)

        assert _assert_pdf_created(result) == 1
        assert html.count("<img") == 3

    def test_screenshot_missing_raises(self, tmp_path: Path) -> None:
        """A missing screenshot file raises LayoutPDFExportError."""
        doc = _make_document()
        screenshots = {"C:/media/concert.mkv": [str(tmp_path / "nope.jpg")]}
        out = tmp_path / "missing.pdf"
        with pytest.raises(LayoutPDFExportError, match="not found"):
            export_layout_pdf(doc, out, screenshot_paths_by_recording=screenshots)
        assert not out.exists()

    def test_corrupt_screenshot_raises_layout_pdf_error(
        self, tmp_path: Path,
    ) -> None:
        """An unreadable image raises LayoutPDFExportError, not a PIL error."""
        corrupt = tmp_path / "corrupt.jpg"
        corrupt.write_bytes(b"not an image at all")
        rec = _make_resolved_recording(source_path="C:/media/concert.mkv")
        doc = _make_document(recordings=[rec])
        screenshots = {"C:/media/concert.mkv": [str(corrupt)]}
        out = tmp_path / "corrupt.pdf"
        with pytest.raises(LayoutPDFExportError, match="not a valid image"):
            export_layout_pdf(doc, out, screenshot_paths_by_recording=screenshots)
        assert not out.exists()

    def test_source_screenshots_not_modified(self, tmp_path: Path) -> None:
        """The source screenshot files are byte-identical after export."""
        img = _make_small_png(tmp_path / "shot.png")
        before = img.read_bytes()
        rec = _make_resolved_recording(
            source_path="C:/media/concert.mkv",
            screenshot_paths=[str(img)],
        )
        from bootleg_catalog.core.field_resolver import FieldResolver
        from bootleg_catalog.core.layout_text import parse_layout_lines

        body = parse_layout_lines("[Screenshot:1]")
        resolver = FieldResolver()
        resolved = [resolver.resolve_line(line, rec.recording)[0] for line in body]
        recording = ResolvedRecording(recording=rec.recording, lines=resolved)
        doc = _make_document(recordings=[recording], video_body=body)
        out = tmp_path / "src_untouched.pdf"
        export_layout_pdf(
            doc, out,
            screenshot_paths_by_recording={"C:/media/concert.mkv": [str(img)]},
        )
        assert img.read_bytes() == before

    # -- Destination already exists --

    def test_output_already_exists_raises(self, tmp_path: Path) -> None:
        """Output path already exists → LayoutPDFExportError, no overwrite."""
        out = tmp_path / "existing.pdf"
        out.write_bytes(b"original")
        doc = _make_document()
        with pytest.raises(LayoutPDFExportError, match="already exists"):
            export_layout_pdf(doc, out)
        assert out.read_bytes() == b"original"

    # -- Write failure cleanup --

    def test_write_failure_cleans_temp(self, tmp_path: Path) -> None:
        """If the Qt writer explodes, the temp file is cleaned up."""
        doc = _make_document()
        out = tmp_path / "fail.pdf"
        with patch("PySide6.QtGui.QPdfWriter", side_effect=RuntimeError("write failed")):
            with pytest.raises(LayoutPDFExportError, match="Failed to generate"):
                export_layout_pdf(doc, out)
        assert not out.exists()
        # No stray temp PDFs left next to the destination either.
        assert list(tmp_path.glob("*.pdf")) == []

    # -- Independence checks --

    def test_uses_qt_pdf_writer_api(self) -> None:
        """The module drives Qt's PDF writer (the fpdf2 engine is gone).

        Reverses the old ``test_no_pyside6_import``: the spec replaced
        fpdf2 with ``QPdfWriter``/``QTextDocument`` imported from
        ``PySide6.QtGui``, so those names must be present and fpdf
        must not.
        """
        import bootleg_catalog.core.layout_pdf_exporter as mod
        source = mod.__spec__.origin
        assert source is not None
        content = Path(source).read_text(encoding="utf-8")
        assert "from PySide6.QtGui import" in content
        for name in ("QPdfWriter", "QTextDocument", "QPageSize", "QPageLayout"):
            assert name in content, f"{name} must be imported from PySide6.QtGui"
        assert "from fpdf" not in content
        assert "import fpdf" not in content

    def test_no_sqlite_import(self) -> None:
        """Module must not import sqlite3."""
        import bootleg_catalog.core.layout_pdf_exporter as mod
        source = mod.__spec__.origin
        assert source is not None
        content = Path(source).read_text(encoding="utf-8")
        assert "sqlite3" not in content

    def test_no_catalog_import(self) -> None:
        """Module must not import Catalog or CatalogRepository."""
        import bootleg_catalog.core.layout_pdf_exporter as mod
        source = mod.__spec__.origin
        assert source is not None
        content = Path(source).read_text(encoding="utf-8")
        assert "from bootleg_catalog.core.catalog" not in content
        assert "from bootleg_catalog.database" not in content
        assert "import catalog" not in content
        assert "import CatalogRepository" not in content

    # -- Non-latin-1 text validation --

    def test_non_latin1_text_raises(self, tmp_path: Path) -> None:
        """ResolvedElement text with non-latin-1 chars raises error."""
        lines = [ResolvedLine(elements=[ResolvedElement(text="\u6771\u4eac 1997")])]
        rec = _make_resolved_recording(lines=lines)
        doc = _make_document(recordings=[rec])
        out = tmp_path / "unicode.pdf"
        with pytest.raises(LayoutPDFExportError, match="non-latin-1"):
            export_layout_pdf(doc, out)
        assert not out.exists()

    def test_latin1_compatible_text_succeeds(self, tmp_path: Path) -> None:
        """Latin-1 compatible text (e.g. München, Zürich) exports fine."""
        lines = [
            ResolvedLine(elements=[ResolvedElement(text="M\u00fcnchen")]),
            ResolvedLine(elements=[ResolvedElement(text="Z\u00fcrich")]),
        ]
        rec = _make_resolved_recording(lines=lines)
        doc = _make_document(recordings=[rec])
        out = tmp_path / "latin1.pdf"
        result, html = _export_capture_html(doc, out)

        assert _assert_pdf_created(result) == 1
        text = _document_text(html)
        assert "M\u00fcnchen" in text
        assert "Z\u00fcrich" in text

    def test_separator_non_latin1_still_succeeds(self, tmp_path: Path) -> None:
        """Separator outside latin-1 is fine, export succeeds."""
        doc = _make_document()
        # Default separator is \u2500 (─), which is non-latin-1.
        # Separators are handled separately from body text.
        out = tmp_path / "sep.pdf"
        result = export_layout_pdf(doc, out)
        assert result.exists()

    def test_error_message_contains_sample(self, tmp_path: Path) -> None:
        """Error message includes at least one offending text sample."""
        lines = [ResolvedLine(elements=[ResolvedElement(text="\u6771\u4eac \u30c8\u30ad\u30aa")])]
        rec = _make_resolved_recording(lines=lines)
        doc = _make_document(recordings=[rec])
        out = tmp_path / "sample.pdf"
        with pytest.raises(LayoutPDFExportError) as exc_info:
            export_layout_pdf(doc, out)
        msg = str(exc_info.value)
        assert "\u6771\u4eac" in msg  # Contains the offending text

    def test_non_latin1_in_header_raises(self, tmp_path: Path) -> None:
        """Non-latin-1 in show header also triggers validation."""
        section = ResolvedShowSection(
            show_name="\u6771\u4eac",
            header_lines=[ResolvedLine(elements=[ResolvedElement(text="\u6771\u4eac")])],
            recordings=[_make_resolved_recording()],
        )
        doc = ResolvedExportDocument(
            layout=_make_layout(),
            show_sections=[section],
            separator=None,
        )
        out = tmp_path / "header.pdf"
        with pytest.raises(LayoutPDFExportError, match="non-latin-1"):
            export_layout_pdf(doc, out)
        assert not out.exists()

    def test_encoding_validated_before_screenshots(self, tmp_path: Path) -> None:
        """Encoding error takes priority over missing screenshot error."""
        lines = [ResolvedLine(elements=[ResolvedElement(text="\u6771\u4eac")])]
        rec = _make_resolved_recording(lines=lines)
        doc = _make_document(recordings=[rec])
        screenshots = {"C:/media/concert.mkv": ["/nonexistent/shot.jpg"]}
        out = tmp_path / "priority.pdf"
        # Encoding error should be raised, not screenshot error
        with pytest.raises(LayoutPDFExportError, match="non-latin-1"):
            export_layout_pdf(doc, out, screenshot_paths_by_recording=screenshots)

    # -- Canonical content check --

    def test_pdf_contains_expected_text(self, tmp_path: Path) -> None:
        """The produced PDF contains the document's text (the core check).

        The chain: the exporter hands ``build_document_html`` output to
        ``QTextDocument.setHtml``; that parsed document is exactly what
        gets printed to the ``QPdfWriter``; the file lands on disk as a
        valid, non-empty, single-page PDF.
        """
        rec = _make_resolved_recording(
            lines=[ResolvedLine(elements=[ResolvedElement(text="EXPECTEDBODY")])],
        )
        section = ResolvedShowSection(
            show_name="EXPECTEDTITLE",
            header_lines=[
                ResolvedLine(elements=[ResolvedElement(text="EXPECTEDTITLE")])
            ],
            recordings=[rec],
        )
        doc = ResolvedExportDocument(
            layout=_make_layout(),
            show_sections=[section],
            separator=None,
        )
        out = tmp_path / "expected_text.pdf"

        result, html = _export_capture_html(doc, out)

        assert _assert_pdf_created(result) == 1
        # The exact markup fed to the renderer carries the text...
        assert "EXPECTEDTITLE" in html
        assert "EXPECTEDBODY" in html
        # ...and Qt's own parse of that markup — the content printed to
        # the PDF — contains it too.
        text = _document_text(html)
        assert "EXPECTEDTITLE" in text
        assert "EXPECTEDBODY" in text


# ---------------------------------------------------------------------------
# Page geometry (L15.7c)
# ---------------------------------------------------------------------------

class TestPDFPageGeometry:
    def test_letter_landscape_page_size(self, tmp_path: Path) -> None:
        """Letter landscape exports a landscape Letter page (L15.7c).

        The writer is handed width/height already swapped for
        landscape by the model; the produced file's page size and
        MediaBox must both read landscape Letter (279x216 mm =
        792x612 pt).
        """
        doc = _make_document(
            page_config=PageConfig(page_size="Letter", orientation="landscape"),
        )
        out = tmp_path / "letter_landscape.pdf"
        result = export_layout_pdf(doc, out)

        assert result.exists()
        pdf = QPdfDocument()
        pdf.load(str(result))
        assert pdf.status() == QPdfDocument.Status.Ready
        size = pdf.pagePointSize(0)
        pdf.close()
        assert size.width() == pytest.approx(792.0, abs=1.0)
        assert size.height() == pytest.approx(612.0, abs=1.0)
        assert size.width() > size.height()  # landscape

        # The file's MediaBox agrees: landscape Letter in points.
        media_box = re.search(
            rb"/MediaBox\s*\[\s*0\s+0\s+([\d.]+)\s+([\d.]+)\s*\]",
            result.read_bytes(),
        )
        assert media_box is not None, "the PDF must declare a MediaBox"
        assert float(media_box.group(1)) == pytest.approx(792.0, abs=1.0)
        assert float(media_box.group(2)) == pytest.approx(612.0, abs=1.0)

    def test_a4_default_page_size(self, tmp_path: Path) -> None:
        """The default A4 layout exports an A4 portrait page."""
        doc = _make_document()
        out = tmp_path / "a4.pdf"
        result = export_layout_pdf(doc, out)

        pdf = QPdfDocument()
        pdf.load(str(result))
        assert pdf.status() == QPdfDocument.Status.Ready
        size = pdf.pagePointSize(0)
        pdf.close()
        assert size.width() == pytest.approx(595.0, abs=1.0)
        assert size.height() == pytest.approx(842.0, abs=1.0)
        assert size.height() > size.width()  # portrait


# ---------------------------------------------------------------------------
# Text column width (setTextWidth)
# ---------------------------------------------------------------------------

class TestTextWidth:
    """The text column is pinned in Python — Qt ignores CSS width.

    ``export_layout_pdf`` calls ``QTextDocument.setTextWidth`` with the
    usable pixel width (page width minus left/right margins, converted at
    96 DPI).  Without it the document's ideal width runs to thousands of
    pixels and text overflows the right page margin.
    """

    @staticmethod
    def _expected_px(page_config) -> int:
        mt, mr, mb, ml = page_config.effective_margins_mm()
        return int((page_config.width_mm - ml - mr) * 96 / 25.4)

    def test_set_text_width_called_with_usable_pixels(
        self, tmp_path: Path,
    ) -> None:
        """setTextWidth() is called with (width - left - right) in px."""
        from bootleg_catalog.core.layout_pdf_exporter import usable_width_px

        doc = _make_document()
        out = tmp_path / "textwidth.pdf"
        expected = self._expected_px(doc.layout.page_config)
        assert expected == usable_width_px(doc.layout.page_config)

        orig = QTextDocument.setTextWidth
        recorded: list[float] = []

        def _spy(self, w):
            recorded.append(w)
            return orig(self, w)

        with patch.object(QTextDocument, "setTextWidth", _spy):
            export_layout_pdf(doc, out)

        assert recorded, "setTextWidth must be called"
        assert recorded[0] == expected

    def test_set_text_width_matches_helper_for_letter(self) -> None:
        """The value matches the helper for a Letter/margin layout too."""
        from bootleg_catalog.core.layout_pdf_exporter import usable_width_px

        page = PageConfig(page_size="Letter", margin_mm=12.7)
        expected = self._expected_px(page)
        assert expected == usable_width_px(page)
        # Letter 215.9 - 12.7*2 = 190.5 mm -> 190.5 * 96 / 25.4 = 720
        assert expected == 720

    def test_a4_default_usable_width_is_680(self) -> None:
        """A4 with 15 mm margins -> a 680 px text column."""
        from bootleg_catalog.core.layout_pdf_exporter import usable_width_px

        assert usable_width_px(PageConfig()) == 680

    def test_a4_default_usable_height_is_1009(self) -> None:
        """A4 with 15 mm margins -> a 1009 px page box height.

        The height pairs with the width as the document's pagination
        box (``QTextDocument.setPageSize``): a finite box is what keeps
        ``print()`` on its paginated path instead of Qt's 2 cm-margin
        fallback, and it defines the page boundaries the avoid-break
        measurement works against.
        """
        from bootleg_catalog.core.layout_pdf_exporter import usable_height_px

        page = PageConfig()
        mt, _mr, mb, _ml = page.effective_margins_mm()
        expected = int((page.height_mm - mt - mb) * 96 / 25.4)
        assert usable_height_px(page) == expected
        # A4 297 mm - 15 mm top - 15 mm bottom = 267 mm -> 1009 px.
        assert usable_height_px(PageConfig()) == 1009


# ---------------------------------------------------------------------------
# Show header rendering
# ---------------------------------------------------------------------------

class TestShowHeaderRendering:
    def test_show_header_text_reaches_pdf(self, tmp_path: Path) -> None:
        """The section's resolved header_lines text is rendered (L15.8.2).

        The user reported unresolved markers/empties in the header of
        old exports; this pins that every resolved header and body
        string reaches the markup handed to the Qt renderer.
        """
        rec = _make_resolved_recording(
            lines=[ResolvedLine(elements=[ResolvedElement(text="BODYMARKER8")])],
        )
        section = ResolvedShowSection(
            show_name="SHOWMARKER7",
            header_lines=[
                ResolvedLine(elements=[ResolvedElement(text="SHOWMARKER7")]),
                ResolvedLine(elements=[ResolvedElement(text="HDR2010")]),
            ],
            recordings=[rec],
        )
        doc = ResolvedExportDocument(
            layout=_make_layout(),
            show_sections=[section],
            separator="\u2500",
        )
        out = tmp_path / "show_header.pdf"

        result, html = _export_capture_html(doc, out)

        assert _assert_pdf_created(result) == 1
        text = _document_text(html)
        assert "SHOWMARKER7" in text
        assert "HDR2010" in text
        assert "BODYMARKER8" in text

    def test_plain_show_header_forced_bold_at_default_size(
        self, tmp_path: Path,
    ) -> None:
        """The Show Header renders bold at the default size, no style.

        The preview builds header fonts at ``show_header_font_size_pt``
        (default 12) and forces bold on the last header line (the section
        title); the export must match — a plain ``[Show]`` title reaches
        the page bold at that size whatever element styles it carries.
        """
        section = ResolvedShowSection(
            show_name="Plain Header",
            header_lines=[ResolvedLine(elements=[
                ResolvedElement(text="HDRPLAIN"),
            ])],
            recordings=[_make_resolved_recording()],
        )
        doc = ResolvedExportDocument(
            layout=_make_layout(),
            show_sections=[section],
            separator=None,
        )
        out_path = tmp_path / "header_plain_bold.pdf"

        _result, html = _export_capture_html(doc, out_path)

        style = _enclosing_style(html, "HDRPLAIN")
        assert "font-weight:bold;" in style
        assert "font-size:12pt;" in style
        assert "color:#000000;" in style

    def test_header_last_line_bold_only(self, tmp_path: Path) -> None:
        """Only the LAST header line is bold (preview parity).

        The preview bolds ``line_idx == last`` and leaves earlier
        header lines at regular weight; the export mirrors that.
        """
        section = ResolvedShowSection(
            show_name="Two Lines",
            header_lines=[
                ResolvedLine(elements=[ResolvedElement(text="FIRSTLINE")]),
                ResolvedLine(elements=[ResolvedElement(text="LASTLINE")]),
            ],
            recordings=[_make_resolved_recording()],
        )
        doc = ResolvedExportDocument(
            layout=_make_layout(),
            show_sections=[section],
            separator=None,
        )
        out_path = tmp_path / "header_last_bold.pdf"

        _result, html = _export_capture_html(doc, out_path)

        assert "font-weight:bold" not in _enclosing_style(html, "FIRSTLINE")
        assert "font-weight:bold" in _enclosing_style(html, "LASTLINE")

    def test_show_header_renders_in_bold_div(self, tmp_path: Path) -> None:
        """The section title reaches the page as a forced-bold <div>.

        Regression: the preview showed the Show Header bold while the
        PDF printed it regular.  The header is now a block-level
        ``<div>`` carrying ``font-weight:bold`` on the element itself,
        so neither the ``<head>`` style block nor an inherited
        paragraph/character format can override it.
        """
        section = ResolvedShowSection(
            show_name="HDRDIV",
            header_lines=[ResolvedLine(elements=[
                ResolvedElement(text="HDRDIV"),
            ])],
            recordings=[_make_resolved_recording()],
        )
        doc = ResolvedExportDocument(
            layout=_make_layout(),
            show_sections=[section],
            separator=None,
        )
        out_path = tmp_path / "header_div_bold.pdf"

        _result, html = _export_capture_html(doc, out_path)

        idx = html.index("HDRDIV")
        opener = html[html.rfind("<", 0, idx):idx]
        assert opener.startswith("<div "), (
            f"show header must render in a <div>, got {opener[:40]!r}"
        )
        style = _enclosing_style(html, "HDRDIV")
        assert "font-weight:bold;" in style
        assert "font-size:12pt;" in style
        # Nothing anywhere in the document may override that weight.
        assert "font-weight:normal" not in html
        assert "font-weight:400" not in html

    def test_show_header_has_no_background_band(
        self, tmp_path: Path,
    ) -> None:
        """The Show Header renders as plain bold text — no band, no fill.

        Backgrounds are abandoned (base-layout pass): even with
        ``header_background_color`` configured the title carries no
        ``background-color``.  It still renders bold at 13 pt in black.
        """
        section = ResolvedShowSection(
            show_name="Banded",
            header_lines=[ResolvedLine(elements=[ResolvedElement(text="HDRBAND")])],
            recordings=[_make_resolved_recording()],
        )
        doc = ResolvedExportDocument(
            layout=_make_layout(
                page_config=PageConfig(header_background_color="#F3F4F6"),
            ),
            show_sections=[section],
            separator=None,
        )
        out_path = tmp_path / "header_band.pdf"

        _result, html = _export_capture_html(doc, out_path)

        assert "background-color" not in html
        style = _enclosing_style(html, "HDRBAND")
        assert "font-weight:bold;" in style
        assert "font-size:12pt;" in style

    def test_show_header_band_uses_plain_div(
        self, tmp_path: Path,
    ) -> None:
        """The Show Header is a plain block div — no inline-box banding.

        ``display: inline-block`` was a thin-band trick; with the band
        gone the title is an ordinary full-width block, still bold 13 pt.
        """
        section = ResolvedShowSection(
            show_name="Inline",
            header_lines=[ResolvedLine(elements=[ResolvedElement(text="HDRBOX")])],
            recordings=[_make_resolved_recording()],
        )
        doc = ResolvedExportDocument(
            layout=_make_layout(
                page_config=PageConfig(header_background_color="#F3F4F6"),
            ),
            show_sections=[section],
            separator=None,
        )
        out_path = tmp_path / "inline_band.pdf"

        _result, html = _export_capture_html(doc, out_path)

        style = _enclosing_style(html, "HDRBOX")
        assert "display: inline-block" not in style
        assert "background-color" not in html


# ---------------------------------------------------------------------------
# Per-element style rendering
# ---------------------------------------------------------------------------

class TestElementStyleRendering:
    """A ResolvedElement's bold/italic reaches the rendered markup."""

    def test_bold_element_wrapped_in_bold_tag(self, tmp_path: Path) -> None:
        """``ElementStyle(bold=True)`` wraps the run in ``<b>``."""
        rec = _make_resolved_recording(
            lines=[ResolvedLine(elements=[
                ResolvedElement(text="BOLDWORD", style=ElementStyle(bold=True)),
            ])],
        )
        doc = _make_document(recordings=[rec])
        out = tmp_path / "bold.pdf"

        result, html = _export_capture_html(doc, out)

        assert _assert_pdf_created(result) == 1
        assert "<b>BOLDWORD</b>" in html

    def test_italic_element_wrapped_in_italic_tag(self, tmp_path: Path) -> None:
        """``ElementStyle(italic=True)`` wraps the run in ``<i>``."""
        rec = _make_resolved_recording(
            lines=[ResolvedLine(elements=[
                ResolvedElement(text="ITALWORD", style=ElementStyle(italic=True)),
            ])],
        )
        doc = _make_document(recordings=[rec])
        out = tmp_path / "italic.pdf"

        result, html = _export_capture_html(doc, out)

        assert _assert_pdf_created(result) == 1
        assert "<i>ITALWORD</i>" in html

    def test_rich_line_collapses_double_spaces_plain_keeps(
        self, tmp_path: Path,
    ) -> None:
        """Qt's rich-text engine collapses whitespace — like the preview.

        The preview's rich path (any line holding a styled element)
        squeezes runs of 2+ spaces to one; the plain path shows the
        literal spaces, pinned in the markup with ``&nbsp;`` so they
        survive the HTML parse into the PDF.  The run-BOUNDARY case
        from RESULTADO1 (space, styled empty run, space) must collapse
        to one — per-run collapsing alone orphaned the trailing ")".
        """
        rich_rec = _make_resolved_recording(
            lines=[ResolvedLine(elements=[
                ResolvedElement(text="RICH -  SEG"),
                ResolvedElement(
                    text=" tail", style=ElementStyle(color="#FF0000"),
                ),
            ])],
        )
        _r, rich_html = _export_capture_html(
            _make_document(recordings=[rich_rec]),
            tmp_path / "rich_spaces.pdf",
        )
        rich_text = _document_text(rich_html)
        assert "RICH -  SEG" not in rich_text, (
            "a rich line must collapse the double space, like the preview"
        )
        assert "RICH - SEG tail" in rich_text, (
            f"expected the collapsed line in {rich_text!r}"
        )

        boundary_rec = _make_resolved_recording(
            lines=[ResolvedLine(elements=[
                ResolvedElement(text="BOUND -  "),
                ResolvedElement(
                    text="", style=ElementStyle(color="#FF0000"),
                ),
                ResolvedElement(text=" TAIL"),
            ])],
        )
        _b, boundary_html = _export_capture_html(
            _make_document(recordings=[boundary_rec]),
            tmp_path / "boundary_spaces.pdf",
        )
        boundary_text = _document_text(boundary_html)
        assert "BOUND -  TAIL" not in boundary_text, (
            "spaces meeting at a run boundary must collapse to one "
            f"(got {boundary_text!r})"
        )
        assert "BOUND - TAIL" in boundary_text, (
            f"expected the boundary-collapsed line in {boundary_text!r}"
        )

        plain_rec = _make_resolved_recording(
            lines=[ResolvedLine(elements=[
                ResolvedElement(text="PLAIN -  KEEP"),
            ])],
        )
        _p, plain_html = _export_capture_html(
            _make_document(recordings=[plain_rec]),
            tmp_path / "plain_spaces.pdf",
        )
        assert "PLAIN - &nbsp;KEEP" in plain_html, (
            "a plain (unstyled) line pins its literal double space so "
            f"the preview's plain-text spacing survives, got {plain_html!r}"
        )
        plain_text = _document_text(plain_html)
        assert "PLAIN -  KEEP" in plain_text, (
            f"the pinned spaces must render as two, got {plain_text!r}"
        )


# ---------------------------------------------------------------------------
# Colour and highlight rendering
# ---------------------------------------------------------------------------

class TestHighlightAndColourRendering:
    """Foreground colour and highlight reach the markup (L15.8.6b)."""

    def test_coloured_element_sets_text_color(self, tmp_path: Path) -> None:
        """An element with color=#FF0000 becomes a colour span."""
        rec = _make_resolved_recording(
            lines=[ResolvedLine(elements=[
                ResolvedElement(text="red", style=ElementStyle(color="#FF0000")),
            ])],
        )
        doc = _make_document(recordings=[rec])
        out_path = tmp_path / "coloured.pdf"

        result, html = _export_capture_html(doc, out_path)

        assert _assert_pdf_created(result) == 1
        assert '<span style="color:#FF0000;">red</span>' in html

    def test_highlighted_line_renders_block_div(
        self, tmp_path: Path,
    ) -> None:
        """A fully highlighted line renders as one full-width <div> block.

        When EVERY element on the line shares the same highlight_color
        the whole line becomes a block-level ``<div>`` with the
        background — never a tight inline-block span hugging the text.
        Inner bold/colour runs keep their own tags inside the block.
        """
        rec = _make_resolved_recording(
            lines=[ResolvedLine(elements=[
                ResolvedElement(
                    text="375 ", style=ElementStyle(highlight_color="#f3f4f6"),
                ),
                ResolvedElement(
                    text="Trois Rivieres",
                    style=ElementStyle(highlight_color="#f3f4f6", bold=True),
                ),
            ])],
        )
        doc = _make_document(recordings=[rec])
        out_path = tmp_path / "highlighted.pdf"

        result, html = _export_capture_html(doc, out_path)

        assert _assert_pdf_created(result) == 1
        assert "Trois Rivieres" in html
        assert (
            '<div style="background-color:#f3f4f6; padding: 8px 12px;'
            ' margin: 4px 0; width: 100%; box-sizing: border-box;">'
            '375 <b>Trois Rivieres</b></div>'
        ) in html
        assert "display:inline-block" not in html
        assert "padding: 4px 8px;" not in html

    def test_colour_run_scoped_to_its_element(self, tmp_path: Path) -> None:
        """[color=#FF0000]red[/color] black: red for the run, then black.

        The colour span opens and closes around the marked element
        only — the uncoloured run stays outside it (the preview's
        colour-bleed fix), so the rest of the line cannot inherit red.
        """
        rec = _make_resolved_recording(
            lines=[ResolvedLine(elements=[
                ResolvedElement(text="red", style=ElementStyle(color="#FF0000")),
                ResolvedElement(text=" black"),
            ])],
        )
        doc = _make_document(recordings=[rec])
        out = tmp_path / "colour_scoped.pdf"

        _result, html = _export_capture_html(doc, out)

        assert '<span style="color:#FF0000;">red</span> black' in html, (
            "the colour span must close before the uncoloured run"
        )

    def test_show_header_element_colour_reaches_html(
        self, tmp_path: Path,
    ) -> None:
        """A coloured header element keeps its span (preview parity).

        Supersedes the fpdf2-era "header always black" rule: the
        preview renders header lines through the same per-element span
        renderer as body text, and the export must match it exactly.
        The header div itself stays black at the configured size for
        unstyled runs.
        """
        section = ResolvedShowSection(
            show_name="Styled Header",
            header_lines=[ResolvedLine(elements=[
                ResolvedElement(text="HDRRED", style=ElementStyle(color="#FF0000")),
            ])],
            recordings=[_make_resolved_recording()],
        )
        doc = ResolvedExportDocument(
            layout=_make_layout(),
            show_sections=[section],
            separator=None,
        )
        out_path = tmp_path / "header_colour.pdf"

        _result, html = _export_capture_html(doc, out_path)

        assert '<span style="color:#FF0000;">HDRRED</span>' in html, (
            "the coloured header element keeps its span"
        )
        # One level up, the header div itself stays black for the rest
        # of the line: find the style that encloses the colour span.
        idx = html.index("HDRRED")
        span_start = html.rfind('style="', 0, idx)
        div_start = html.rfind('style="', 0, span_start)
        assert div_start != -1, "the header line must sit in a styled div"
        div_style = html[div_start + 8:html.index('"', div_start + 8)]
        assert "color:#000000;" in div_style
        assert "font-size:12pt;" in div_style

    def test_bold_marker_show_header_reaches_markup(self, tmp_path: Path) -> None:
        """`**Bold Header**` from the layout parser reaches ``<b>``.

        The visual-review input (Bug 2): bold typed as ``**…**`` in the
        Show Header text must survive parse → resolve → export.
        """
        from bootleg_catalog.core.field_resolver import FieldResolver
        from bootleg_catalog.core.layout_text import parse_layout_lines

        body = parse_layout_lines("**Bold Header**")
        rec = _make_recording()
        resolver = FieldResolver()
        header_lines = [resolver.resolve_line(line, rec)[0] for line in body]
        section = ResolvedShowSection(
            show_name="Show",
            header_lines=header_lines,
            recordings=[_make_resolved_recording()],
        )
        doc = ResolvedExportDocument(
            layout=_make_layout(),
            show_sections=[section],
            separator=None,
        )
        out_path = tmp_path / "bold_marker_header.pdf"

        _result, html = _export_capture_html(doc, out_path)

        assert "<b>Bold Header</b>" in html


# ---------------------------------------------------------------------------
# Per-element highlight boxes (span scoping)
# ---------------------------------------------------------------------------

class TestPerElementHighlightBoxes:
    """Highlights render as per-element padded background boxes.

    A ``highlight_color`` (whether set directly or through ``==…==``)
    wraps the marked run in an outermost block-style span: inline-block
    with padding and margin, so it looks like a box behind the text.
    A line where EVERY element shares the same highlight_color instead
    renders as one full-width block-level ``<div>``.
    """

    def test_highlighted_run_renders_text_with_block_background(
        self, tmp_path: Path,
    ) -> None:
        """==highlighted== renders its text inside a padded background box."""
        rec = _make_resolved_recording(
            lines=[ResolvedLine(elements=[
                ResolvedElement(
                    text="highlighted",
                    style=ElementStyle(highlight_color="#f3f4f6"),
                ),
            ])],
        )
        doc = _make_document(recordings=[rec])
        out_path = tmp_path / "hl_box.pdf"

        _result, html = _export_capture_html(doc, out_path)

        assert "highlighted" in _document_text(html)
        assert (
            '<div style="background-color:#f3f4f6; padding: 8px 12px;'
            ' margin: 4px 0; width: 100%; box-sizing: border-box;">'
            "highlighted</div>"
        ) in html

    def test_plain_line_draws_no_highlight_span(self, tmp_path: Path) -> None:
        """A plain body line renders with no highlight/background span."""
        rec = _make_resolved_recording(
            lines=[ResolvedLine(elements=[ResolvedElement(text="plain text line")])],
        )
        doc = _make_document(recordings=[rec])
        out_path = tmp_path / "plain_line.pdf"

        _result, html = _export_capture_html(doc, out_path)

        assert "plain text line" in _document_text(html)
        assert "background-color" not in html, (
            "a plain line on a default layout carries no background"
        )

    def test_marked_run_keeps_trailing_text(
        self, tmp_path: Path,
    ) -> None:
        """[mark=#f3f4f6]a[/mark] bb cc: the trailing run flows after "a".

        The background box wraps only the marked run; the trailing plain
        run must stay outside the span, so the rest of the line cannot
        inherit the highlight fill.
        """
        rec = _make_resolved_recording(
            lines=[ResolvedLine(elements=[
                ResolvedElement(
                    text="a",
                    style=ElementStyle(highlight_color="#f3f4f6"),
                ),
                ResolvedElement(text=" bb cc"),
            ])],
        )
        doc = _make_document(recordings=[rec])
        out_path = tmp_path / "hl_tight.pdf"

        _result, html = _export_capture_html(doc, out_path)

        assert "a bb cc" in _document_text(html)
        assert (
            '<span style="display:inline-block; background-color:#f3f4f6;'
            ' padding: 4px 8px; margin: 2px 0;">a</span> bb cc'
        ) in html

    def test_span_nesting_matches_the_preview(self, tmp_path: Path) -> None:
        """Nested style tags nest exactly like the preview's _render_line.

        innermost→outermost: text, ``<b>``/``<i>``, foreground span.
        A bold+colour+highlight run on its own line nests the block
        div outermost (full-line highlight), matching the preview's
        rendering.
        """
        rec = _make_resolved_recording(
            lines=[ResolvedLine(elements=[
                ResolvedElement(
                    text="combo",
                    style=ElementStyle(
                        bold=True, color="#FF0000", highlight_color="#f3f4f6",
                    ),
                ),
            ])],
        )
        doc = _make_document(recordings=[rec])
        out_path = tmp_path / "hl_nesting.pdf"

        _result, html = _export_capture_html(doc, out_path)

        assert '<span style="color:#FF0000;"><b>combo</b></span>' in html
        # The full-line highlight block wraps the colour span.
        assert (
            '<div style="background-color:#f3f4f6; padding: 8px 12px;'
            ' margin: 4px 0; width: 100%; box-sizing: border-box;">'
            '<span style="color:#FF0000;"><b>combo</b></span>'
            '</div>'
        ) in html
        assert "display:inline-block" not in html

    def test_highlighted_line_keeps_next_line_on_same_page(
        self, tmp_path: Path,
    ) -> None:
        """A highlight must never push the next line to a new page (v1.1.2 issue 2).

        The spans are inline styling; a two-line recording stays on
        one page.
        """
        rec = _make_resolved_recording(
            lines=[
                ResolvedLine(elements=[
                    ResolvedElement(
                        text="highlighted",
                        style=ElementStyle(highlight_color="#f3f4f6"),
                    ),
                ]),
                ResolvedLine(elements=[ResolvedElement(text="normal")]),
            ],
        )
        doc = _make_document(recordings=[rec])
        out_path = tmp_path / "hl_then_normal.pdf"

        result, html = _export_capture_html(doc, out_path)

        assert _assert_pdf_created(result) == 1
        text = _document_text(html)
        assert "highlighted" in text
        assert "normal" in text

    def test_parsed_highlight_markup_reaches_block_box(
        self, tmp_path: Path,
    ) -> None:
        """[mark=#f3f4f6] from the layout parser reaches a padded block box.

        Built through ``parse_layout_lines`` + ``FieldResolver`` (the
        production chain), so the marker's path from parser to exporter
        is pinned end to end — the run resolves and wraps its text in
        a padded inline-block background box carrying the configured
        colour, not a hardcoded default.
        """
        from bootleg_catalog.core.field_resolver import FieldResolver
        from bootleg_catalog.core.layout_text import parse_layout_lines

        body = parse_layout_lines("plain [mark=#f3f4f6]marked[/mark] tail")
        rec = _make_recording()
        resolver = FieldResolver()
        lines = [resolver.resolve_line(line, rec)[0] for line in body]
        recording = ResolvedRecording(recording=rec, lines=lines)
        doc = _make_document(recordings=[recording], video_body=body)
        out_path = tmp_path / "parsed_highlight.pdf"

        _result, html = _export_capture_html(doc, out_path)

        assert "marked" in _document_text(html)
        assert (
            '<span style="display:inline-block; background-color:#f3f4f6;'
            ' padding: 4px 8px; margin: 2px 0;">marked</span>'
        ) in html


# ---------------------------------------------------------------------------
# Global block backgrounds (PageConfig)
# ---------------------------------------------------------------------------

def _find_text_block(doc, needle: str):
    """First block whose text contains *needle* (None when absent)."""
    block = doc.firstBlock()
    guard = 0
    while block.isValid() and guard < 100_000:
        if needle in block.text():
            return block
        following = block.next()
        if following.position() <= block.position():
            break
        block = following
        guard += 1
    return None


class TestNativeBlockFormatting:
    """page_config.text_background_color / show_header_background_color.

    Qt 6 ignores padding/margins on ``width: 100%`` CSS blocks, so the
    exporter emits invisible ``[[BG_START:#RRGGBB]]`` … ``[[BG_END]]``
    sentinels and rewrites them into ``QTextBlockFormat`` state after
    parsing.  A ``[[PAGE_BREAK]]`` sentinel becomes
    ``PageBreak_AlwaysBefore`` on its block.  No marker may survive as
    visible text.
    """

    def test_body_text_background_becomes_native_block_format(
        self, tmp_path: Path,
    ) -> None:
        """The configured text background paints the body block natively."""
        rec = _make_resolved_recording(
            lines=[ResolvedLine(elements=[ResolvedElement(text="Some text")])],
        )
        doc = _make_document(
            recordings=[rec],
            page_config=PageConfig(text_background_color="#f3f4f6"),
        )
        out_path = tmp_path / "global_text_bg.pdf"

        result, html = _export_capture_html(doc, out_path)

        assert _assert_pdf_created(result) == 1
        # The global text background is a CSS table: Qt paints the cell
        # background on every page, which the removed marker/native
        # block path did not do reliably.
        assert (
            '<table width="100%" cellspacing="0" cellpadding="0" border="0" '
            'style="background-color:#f3f4f6;">'
        ) in html
        assert '<td style="padding:4px 8px;">' in html
        from bootleg_catalog.core.layout_pdf_exporter import _make_text_document

        native = _make_text_document(html, doc.layout.page_config)
        block = _find_text_block(native, "Some text")
        assert block is not None, "the body line must survive formatting"
        assert "[[BG_" not in native.toPlainText(), "markers must never render"

    def test_show_header_uses_show_header_background(
        self, tmp_path: Path,
    ) -> None:
        """The show header gets its own colour; the body stays plain."""
        rec = _make_resolved_recording(
            lines=[ResolvedLine(elements=[ResolvedElement(text="Body text")])],
        )
        doc = _make_document(
            recordings=[rec],
            page_config=PageConfig(show_header_background_color="#E5E7EB"),
        )
        out_path = tmp_path / "global_header_bg.pdf"

        result, html = _export_capture_html(doc, out_path)

        assert _assert_pdf_created(result) == 1
        # The show header is the only element carrying its background.
        assert (
            '<table width="100%" cellspacing="0" cellpadding="0" border="0" '
            'style="background-color:#E5E7EB; margin-bottom:4px;">'
        ) in html
        assert html.count("background-color:#E5E7EB") == 1
        # The body line keeps its plain paragraph, untouched by the
        # show-header background.
        assert (
            '<p style="margin:0; font-family:&quot;Helvetica&quot;; '
            f"font-size:{_BODY_FONT_SIZE_PT}pt; color:#000000;\">Body text</p>"
        ) in html

    def test_explicit_highlight_nests_inside_global_background(
        self, tmp_path: Path,
    ) -> None:
        """An explicit highlight wins per element, inside the global block."""
        rec = _make_resolved_recording(
            lines=[ResolvedLine(elements=[
                ResolvedElement(
                    text="marked",
                    style=ElementStyle(highlight_color="#f3f4f6"),
                ),
            ])],
        )
        doc = _make_document(
            recordings=[rec],
            page_config=PageConfig(text_background_color="#E5E7EB"),
        )
        out_path = tmp_path / "global_bg_nested.pdf"

        result, html = _export_capture_html(doc, out_path)

        assert _assert_pdf_created(result) == 1
        inner = (
            '<div style="background-color:#f3f4f6; padding: 8px 12px;'
            ' margin: 4px 0; width: 100%; box-sizing: border-box;">'
        )
        assert inner in html, "the element highlight keeps its own block"
        # The global background table wraps the line; the full-line
        # highlight div nests inside it and wins on the text itself.
        assert (
            '<table width="100%" cellspacing="0" cellpadding="0" border="0" '
            'style="background-color:#E5E7EB;">'
        ) in html
        assert html.find("background-color:#E5E7EB") < html.find(inner)

    def test_native_formatting_sets_page_break_policy(self) -> None:
        """``[[PAGE_BREAK]]`` becomes PageBreak_AlwaysBefore, then vanishes."""
        from PySide6.QtGui import QTextBlockFormat

        from bootleg_catalog.core.layout_pdf_exporter import _make_text_document

        html = (
            "<html><body><p>Intro</p>"
            "<p>[[PAGE_BREAK]]Forced target</p></body></html>"
        )

        native = _make_text_document(html, PageConfig(), 300.0)

        block = _find_text_block(native, "Forced target")
        assert block is not None
        policy = block.blockFormat().pageBreakPolicy()
        assert policy & (
            QTextBlockFormat.PageBreakFlag.PageBreak_AlwaysBefore
        ), "the sentinel must set the native page-break policy"
        assert "[[PAGE_BREAK]]" not in native.toPlainText()

    def test_forced_block_starts_a_new_page(self) -> None:
        """A block carrying the sentinel begins the next page."""
        from bootleg_catalog.core.layout_pdf_exporter import _make_text_document

        filler = "".join(f"<p>Filler {i}</p>" for i in range(8))
        plain_html = f"<html><body>{filler}<p>Forced target</p></body></html>"
        forced_html = (
            f"<html><body>{filler}"
            "<p>[[PAGE_BREAK]]Forced target</p></body></html>"
        )
        page_h = 300.0

        plain = _make_text_document(plain_html, PageConfig(), page_h)
        plain_block = _find_text_block(plain, "Forced target")
        assert plain_block is not None
        plain_top = plain.documentLayout().blockBoundingRect(plain_block).top()
        assert plain_top < page_h, "fixture drift: target starts on page 1"

        forced = _make_text_document(forced_html, PageConfig(), page_h)
        forced_block = _find_text_block(forced, "Forced target")
        assert forced_block is not None
        forced_top = forced.documentLayout().blockBoundingRect(
            forced_block
        ).top()
        assert page_h - 1.0 <= forced_top < 2 * page_h, (
            "the forced block must start at the top of page 2"
        )

    def test_native_background_preserves_alignment(self) -> None:
        """Background formatting must not reset a centred block to left."""
        from PySide6.QtCore import Qt

        from bootleg_catalog.core.layout_pdf_exporter import _make_text_document

        html = (
            '<html><body><p align="center">'
            "[[BG_START:#f3f4f6]]Centered[[BG_END]]"
            "</p></body></html>"
        )

        doc = _make_text_document(html, PageConfig())

        block = _find_text_block(doc, "Centered")
        assert block is not None
        fmt = block.blockFormat()
        assert fmt.background().color().name() == "#f3f4f6"
        assert fmt.alignment() & Qt.AlignmentFlag.AlignHCenter, (
            "the existing block alignment must survive the background pass"
        )

    def test_header_content_offset_clears_the_band(self) -> None:
        """Body text starts at band_bottom + the content gap."""
        from bootleg_catalog.core.layout_pdf_exporter import (
            _CHROME_CONTENT_GAP_PX,
            _chrome_ops,
            _header_content_offset,
            _margins_px,
            _resolve_slot_row,
        )
        from bootleg_catalog.models.layout_model import HeaderConfig, TextSlot

        page_config = PageConfig(margin_top_mm=5.0)
        header = HeaderConfig(
            enabled=True, scope="all", center=TextSlot(text="Chrome"),
        )
        row = _resolve_slot_row(header, _make_recording())
        ops = _chrome_ops(
            row, page_config, at_top=True, family="Helvetica",
        )

        band = next(op for op in ops if op.kind == "band")
        band_bottom = band.rect[1] + band.rect[3]
        offset = _header_content_offset(ops, page_config)

        assert offset == band_bottom + _CHROME_CONTENT_GAP_PX
        assert offset > _margins_px(page_config)[0], (
            "the band sits lower than the bare top margin"
        )
        assert _header_content_offset([], page_config) == (
            _margins_px(page_config)[0]
        ), "no band leaves the body at the top margin"


# ---------------------------------------------------------------------------
# Inline screenshot rendering (L15.8.5)
# ---------------------------------------------------------------------------

class TestInlineScreenshotRendering:
    """Inline [Screenshot:N] blocks embed images."""

    def test_screenshot_token_draws_images(self, tmp_path: Path) -> None:
        """[Screenshot:2] with 2 real PNGs embeds both in the PDF."""
        paths = [_make_small_png(tmp_path / f"shot{i}.png") for i in range(2)]
        doc = _screenshot_document([str(p) for p in paths], n=2)

        out = tmp_path / "shots.pdf"
        result, html = _export_capture_html(doc, out)

        assert _assert_pdf_created(result) == 1
        assert html.count("<img") == 2
        # The produced PDF carries the embedded image XObjects.
        assert b"/Image" in result.read_bytes()

    def test_screenshot_token_with_no_paths_draws_nothing(
        self, tmp_path: Path,
    ) -> None:
        """[Screenshot:2] with 0 PNGs renders placeholders, no images."""
        doc = _screenshot_document([], n=2)

        out = tmp_path / "noshots.pdf"
        result, html = _export_capture_html(doc, out)

        assert _assert_pdf_created(result) == 1
        assert "<img" not in html
        assert "no screenshot" in html

    def test_screenshot_rows_use_single_line_table(
        self, tmp_path: Path,
    ) -> None:
        """Screenshots render in a strict borderless table, one row each.

        Qt ignores CSS ``max-width``/``height: auto``/floats, so each
        image's real pixel size is read via PIL and scaled to an
        explicit integer ``width``/``height``.  The images sit in a
        ``width="100%" cellspacing="0" cellpadding="0" border="0"``
        table with one centred cell per image: inline flow wrapped the
        third image of a row onto a new line, while the table's fixed
        cell grid keeps the whole row on one line.
        """
        paths = [_make_small_png(tmp_path / f"shot{i}.png") for i in range(3)]
        doc = _screenshot_document([str(p) for p in paths], n=3)
        out = tmp_path / "shot_row.pdf"

        _result, html = _export_capture_html(doc, out)

        assert (
            '<table width="100%" cellspacing="0" cellpadding="0" '
            'border="0" style="margin-top:8px;">'
        ) in html, "the row must be a strict borderless table"
        assert html.count('<td width="') == 3, "one centred cell per image"
        assert 'align="center"' in html
        # line-height: 0 would COLLAPSE Qt's line box: the images keep
        # their frame but every following line (hr, next header)
        # flows at y=0 and paints on top of them.  With the property
        # omitted Qt sizes the image line to exactly the image height.
        assert "line-height" not in html
        assert html.count("<img") == 3
        # Every image carries BOTH dimensions as explicit integers — no auto.
        shots = re.findall(r'<img [^>]*width="(\d+)" height="(\d+)"', html)
        assert len(shots) == 3
        for w_str, h_str in shots:
            assert int(w_str) > 0
            assert int(h_str) > 0
        assert "auto" not in html

    def test_screenshot_row_width_fits_text_column(
        self, tmp_path: Path,
    ) -> None:
        """A 3-up row's images fit inside the usable width minus the safety margin."""
        from bootleg_catalog.core.layout_pdf_exporter import (
            _ROW_SAFETY_PX,
            usable_width_px,
        )

        paths = [_make_small_png(tmp_path / f"shot{i}.png") for i in range(3)]
        doc = _screenshot_document([str(p) for p in paths], n=3)
        out = tmp_path / "shot_fit.pdf"

        _result, html = _export_capture_html(doc, out)

        spacing = doc.layout.screenshot_config.spacing_px
        safe_w = usable_width_px(doc.layout.page_config) - _ROW_SAFETY_PX
        max_col_w = safe_w / 3 - spacing
        max_h = doc.layout.screenshot_config.max_height_px
        shots = re.findall(r'<img [^>]*width="(\d+)" height="(\d+)"', html)
        assert len(shots) == 3
        for w_str, h_str in shots:
            w, h = int(w_str), int(h_str)
            assert w > 0 and h > 0
            assert w <= int(max_col_w), "image wider than its column share"
            assert h <= max_h, "image taller than the height cap"

    def test_screenshots_then_next_recording_stay_on_pages(
        self, tmp_path: Path,
    ) -> None:
        """A full page + image block + next recording flow sanely.

        Recording 1 fills the page, so its [Screenshot:1] block lands
        on a fresh page; recording 2 flows directly after.  Catastrophic
        pagination (one page per item) would blow the page count far
        past the content.
        """
        from bootleg_catalog.core.field_resolver import FieldResolver
        from bootleg_catalog.core.layout_text import parse_layout_lines

        image = _make_small_png(tmp_path / "shot.png")
        rec1 = _make_long_recording(52, screenshot_paths=[str(image)])
        resolver = FieldResolver()
        shot_line = parse_layout_lines("[Screenshot:1]")[0]
        rec1.lines.append(resolver.resolve_line(shot_line, rec1.recording)[0])
        rec2 = _make_long_recording(6)
        doc = _make_document(recordings=[rec1, rec2])
        out = tmp_path / "shots_then_next.pdf"

        result, html = _export_capture_html(doc, out)

        pages = _assert_pdf_created(result)
        assert 2 <= pages <= 3, (
            f"content spans ~2 pages; got {pages} — pagination is broken"
        )
        text = _document_text(html)
        assert "Line 000" in text
        assert "Line 005" in text  # recording 2's last line made it


# ---------------------------------------------------------------------------
# Pagination (Qt handles it)
# ---------------------------------------------------------------------------

class TestQtPagination:
    """The old keep-together/manual-break machinery is gone by spec.

    Qt paginates the QTextDocument itself; these tests pin that long
    content flows onto extra pages and short content stays on one.
    """

    def test_long_recording_paginates_across_pages(
        self, tmp_path: Path,
    ) -> None:
        """A 120-line recording spans multiple pages, losing no text."""
        rec = _make_long_recording(120)
        doc = _make_document(recordings=[rec])
        out = tmp_path / "long_recording.pdf"

        result, html = _export_capture_html(doc, out)

        pages = _assert_pdf_created(result)
        assert pages >= 2, "the long recording must flow onto extra pages"
        text = _document_text(html)
        assert "Line 000" in text
        assert "Line 119" in text

    def test_short_recording_stays_on_one_page(self, tmp_path: Path) -> None:
        """A short recording never gains a spurious second page."""
        doc = _make_document()
        out = tmp_path / "short_recording.pdf"

        result = export_layout_pdf(doc, out)

        assert _assert_pdf_created(result) == 1

    def test_short_document_gets_no_forced_breaks(self) -> None:
        """Recordings that fit flow on — the avoid pass changes nothing.

        The measurement pass must only ever ADD breaks where a
        recording would actually straddle a page boundary; short
        content comes back byte-identical (no gratuitous white pages).
        """
        from bootleg_catalog.core.layout_pdf_exporter import (
            _PAGE_BREAK_MARKER,
            _avoid_straddle_breaks,
            build_document_html,
        )

        doc = _make_document()  # one short recording, one page
        html = build_document_html(doc)

        fixed = _avoid_straddle_breaks(html, doc.layout.page_config)

        assert fixed == html, "fitting content must keep its natural flow"
        assert _PAGE_BREAK_MARKER not in fixed

    def test_avoid_straddle_breaks_returns_final_sets_when_passes_exhaust(
        self,
    ) -> None:
        """Exhausting all passes must re-apply the final break sets."""
        from types import SimpleNamespace
        from bootleg_catalog.core import layout_pdf_exporter as mod

        html = mod._AVOID_MARKER * mod._AVOID_MAX_PASSES

        def fake_apply(source, wrapper_breaks, header_breaks):
            return (
                source
                + "|W=" + ",".join(str(i) for i in sorted(wrapper_breaks))
                + "|H=" + ",".join(str(i) for i in sorted(header_breaks))
            )

        def fake_measure(result, page_config, page_height):
            raw = result.split("|W=", 1)[1].split("|H=", 1)[0]
            applied = {int(part) for part in raw.split(",") if part}
            wrappers = [(0.0, 10.0) for _ in range(mod._AVOID_MAX_PASSES)]
            for index in range(mod._AVOID_MAX_PASSES):
                if index not in applied:
                    wrappers[index] = (
                        95.0 + index * 0.01,
                        105.0 + index * 0.01,
                    )
            return SimpleNamespace(
                wrappers=wrappers,
                wrapper_heights=[10.0] * mod._AVOID_MAX_PASSES,
                header_lines=[],
                header_groups=[],
            )

        with patch.object(
            mod, "_apply_pagination", side_effect=fake_apply,
        ) as apply_mock, patch.object(
            mod, "_measure_layout", side_effect=fake_measure,
        ):
            fixed = mod._avoid_straddle_breaks(
                html, PageConfig(), page_height=100.0,
            )

        expected = fake_apply(
            html, set(range(mod._AVOID_MAX_PASSES)), set(),
        )
        assert fixed == expected
        assert apply_mock.call_args_list[-1].args[1] == set(
            range(mod._AVOID_MAX_PASSES),
        )
        assert apply_mock.call_count >= 2 * mod._AVOID_MAX_PASSES + 1

    def test_avoid_straddle_breaks_adds_one_earliest_break_per_pass(
        self,
    ) -> None:
        """Greedy loop adds only the earliest straddle each pass."""
        from types import SimpleNamespace
        from bootleg_catalog.core import layout_pdf_exporter as mod

        html = mod._AVOID_MARKER * 21
        expected_breaks = {5, 12, 20}

        def fake_apply(source, wrapper_breaks, header_breaks):
            return (
                source
                + "|W=" + ",".join(str(i) for i in sorted(wrapper_breaks))
                + "|H=" + ",".join(str(i) for i in sorted(header_breaks))
            )

        def fake_measure(result, page_config, page_height):
            raw = result.split("|W=", 1)[1].split("|H=", 1)[0]
            applied = {int(part) for part in raw.split(",") if part}
            straddles = expected_breaks - applied
            wrappers = [
                (
                    95.0 + index * 0.01,
                    105.0 + index * 0.01,
                )
                if index in straddles
                else (0.0, 10.0)
                for index in range(21)
            ]
            return SimpleNamespace(
                wrappers=wrappers,
                wrapper_heights=[10.0] * 21,
                header_lines=[],
                header_groups=[],
            )

        with patch.object(
            mod, "_apply_pagination", side_effect=fake_apply,
        ), patch.object(
            mod, "_measure_layout", side_effect=fake_measure,
        ):
            fixed = mod._avoid_straddle_breaks(
                html, PageConfig(), page_height=100.0,
            )

        assert fixed == fake_apply(html, expected_breaks, set())
        final_w = fixed.split("|W=", 1)[1].split("|H=", 1)[0]
        assert final_w == "5,12,20"

    def test_post_prune_remeasure_re_adds_break(self) -> None:
        """A prune that shifts the layout must be re-measured and fixed."""
        from types import SimpleNamespace
        from bootleg_catalog.core import layout_pdf_exporter as mod

        html = mod._AVOID_MARKER
        measurements = iter([
            (95.0, 105.0),  # main pass: wrapper straddles
            (0.0, 10.0),    # prune probe without break 0: stale
            (95.0, 105.0),  # tail re-measure after prune: straddles again
            (95.0, 105.0),  # next prune probe: break is needed
            (0.0, 10.0),    # stable with break re-added
        ])

        def fake_apply(source, wrapper_breaks, header_breaks):
            return (
                source
                + "|W=" + ",".join(str(i) for i in sorted(wrapper_breaks))
                + "|H=" + ",".join(str(i) for i in sorted(header_breaks))
            )

        def fake_measure(result, page_config, page_height):
            top, bottom = next(measurements)
            return SimpleNamespace(
                wrappers=[(top, bottom)],
                wrapper_heights=[10.0],
                header_lines=[],
                header_groups=[],
            )

        with patch.object(mod, "_AVOID_MAX_PASSES", 1), patch.object(
            mod, "_apply_pagination", side_effect=fake_apply,
        ), patch.object(
            mod, "_measure_layout", side_effect=fake_measure,
        ):
            fixed = mod._avoid_straddle_breaks(
                html, PageConfig(), page_height=100.0,
            )

        assert fixed == fake_apply(html, {0}, set())

    def test_blank_break_page_is_pruned_and_not_readded(self) -> None:
        """A break whose placeholder is alone on a page is retired."""
        from types import SimpleNamespace
        from bootleg_catalog.core import layout_pdf_exporter as mod

        html = mod._AVOID_MARKER * 2

        def fake_apply(source, wrapper_breaks, header_breaks):
            return (
                source
                + "|W=" + ",".join(str(i) for i in sorted(wrapper_breaks))
                + "|H=" + ",".join(str(i) for i in sorted(header_breaks))
            )

        def fake_measure(result, page_config, page_height):
            return SimpleNamespace(
                wrappers=[(95.0, 105.0), (0.0, 10.0)],
                wrapper_heights=[10.0, 10.0],
                header_lines=[],
                header_groups=[],
            )

        blank_calls = 0

        def fake_blank(*args, **kwargs):
            nonlocal blank_calls
            blank_calls += 1
            return {("wrapper", 0)} if blank_calls == 1 else set()

        with patch.object(mod, "_AVOID_MAX_PASSES", 2), patch.object(
            mod, "_apply_pagination", side_effect=fake_apply,
        ), patch.object(
            mod, "_measure_layout", side_effect=fake_measure,
        ), patch.object(
            mod,
            "_prune_stale_breaks",
            side_effect=lambda *a, **k: (a[3], a[4]),
        ), patch.object(
            mod, "_blank_break_items", side_effect=fake_blank,
        ):
            fixed = mod._avoid_straddle_breaks(
                html, PageConfig(), page_height=100.0,
            )

        final_w = fixed.split("|W=", 1)[1].split("|H=", 1)[0]
        assert final_w == "", "the blank-page break must not be re-added"

    def test_recording_straddling_page_break_moves_whole(
        self, tmp_path: Path,
    ) -> None:
        """A recording crossing the page break moves to page 2 intact.

        Regression: recording 2 started mid-page 1 and its screenshot
        row sat on page 1 while its tail text ran onto page 2 — the
        recording was split.  Qt 6's CSS has no page-break-inside at
        all, so the exporter measures the layout and adds
        ``page-break-before: always`` where a recording would straddle;
        the screenshot must therefore appear on page 2, not page 1.
        """
        from bootleg_catalog.core.field_resolver import FieldResolver
        from bootleg_catalog.core.layout_text import parse_layout_lines

        image = _make_small_png(tmp_path / "shot.png", size=(400, 300))
        filler = _make_long_recording(40)
        resolver = FieldResolver()
        shot_rec = _make_resolved_recording(
            source_path="C:/media/shot.mkv",
            screenshot_paths=[str(image)],
        )
        shot_line = parse_layout_lines("[Screenshot:1]")[0]
        shot_rec.lines = [
            resolver.resolve_line(shot_line, shot_rec.recording)[0],
        ] + [
            ResolvedLine(elements=[ResolvedElement(text=f"Tail {i:03d}")])
            for i in range(30)
        ]
        doc = _make_document(recordings=[filler, shot_rec])
        out = tmp_path / "avoid_straddle.pdf"

        result = export_layout_pdf(doc, out)

        pages = _assert_pdf_created(result)
        assert pages == 2, "the fixture must straddle exactly one break"
        image_pages = _pdf_page_image_counts(result)
        assert len(image_pages) == pages
        assert image_pages[0] == 0, (
            "the screenshot must not sit on page 1 — the recording "
            "should have moved whole to page 2"
        )
        assert image_pages[1] >= 1, "the screenshot must be on page 2"

    def test_avoid_pass_leaves_no_straddling_recording(
        self, tmp_path: Path,
    ) -> None:
        """After the pass, every fitting recording lies inside one page.

        Pins the measurement loop itself: whatever breaks it inserted,
        no recording wrapper may still cross a page boundary (wrappers
        taller than a page are exempt — they must split).
        """
        from bootleg_catalog.core.field_resolver import FieldResolver
        from bootleg_catalog.core.layout_text import parse_layout_lines
        from bootleg_catalog.core.layout_pdf_exporter import (
            _AVOID_MARKER,
            _PAGE_BREAK_MARKER,
            _avoid_straddle_breaks,
            _make_text_document,
            _measure_wrappers,
            build_document_html,
            usable_height_px,
        )

        image = _make_small_png(tmp_path / "avoid_check.png", size=(400, 300))
        filler = _make_long_recording(40)
        resolver = FieldResolver()
        shot_rec = _make_resolved_recording(
            source_path="C:/media/shot2.mkv",
            screenshot_paths=[str(image)],
        )
        shot_line = parse_layout_lines("[Screenshot:1]")[0]
        shot_rec.lines = [
            resolver.resolve_line(shot_line, shot_rec.recording)[0],
        ] + [
            ResolvedLine(elements=[ResolvedElement(text=f"Tail {i:03d}")])
            for i in range(30)
        ]
        doc = _make_document(recordings=[filler, shot_rec])
        html = build_document_html(doc)

        fixed = _avoid_straddle_breaks(html, doc.layout.page_config)

        assert _PAGE_BREAK_MARKER in fixed, (
            "the straddling recording must receive a forced break"
        )
        assert fixed.count(_PAGE_BREAK_MARKER) == 1, (
            "one page edge means exactly one forced break"
        )
        marker_at = fixed.find(_PAGE_BREAK_MARKER)
        target_table = fixed.find(_AVOID_MARKER, marker_at)
        assert marker_at < target_table, (
            "the sentinel must precede its wrapper's opening <table>"
        )
        page_h = float(usable_height_px(doc.layout.page_config))
        wrappers = _measure_wrappers(fixed, doc.layout.page_config)
        assert wrappers is not None and len(wrappers) == 2
        for index, (top, bottom) in enumerate(wrappers):
            if bottom - top >= page_h - 3.0:
                continue  # taller than a page: splits by necessity
            assert (top % page_h) + (bottom - top) <= page_h, (
                f"wrapper {index} still straddles a page boundary"
            )

        rendered = _make_text_document(fixed, doc.layout.page_config, page_h)
        assert _PAGE_BREAK_MARKER not in rendered.toPlainText(), (
            "the break sentinel must never survive as rendered text"
        )

    def test_wrapper_break_is_a_sibling_before_the_table(self) -> None:
        """A forced break is one placeholder paragraph before the table.

        The sentinel must be a sibling block, not text inside the
        wrapper (or its cell): only a sibling carrying the native
        PageBreak_AlwaysBefore moves the whole wrapper to a fresh page.
        """
        from bootleg_catalog.core.layout_pdf_exporter import (
            _AVOID_MARKER,
            _BREAK_PLACEHOLDER,
            _PAGE_BREAK_MARKER,
            _apply_pagination,
        )

        html = (
            "<html><body>"
            f"{_AVOID_MARKER}<tr><td>One</td></tr></table>"
            f"{_AVOID_MARKER}<tr><td>Two</td></tr></table>"
            "</body></html>"
        )

        fixed = _apply_pagination(html, {1}, set())

        assert fixed.count(_PAGE_BREAK_MARKER) == 1
        assert fixed.count(_BREAK_PLACEHOLDER) == 1
        first_table = fixed.find(_AVOID_MARKER)
        second_table = fixed.find(_AVOID_MARKER, first_table + 1)
        placeholder_at = fixed.find(_BREAK_PLACEHOLDER)
        assert second_table != -1
        assert placeholder_at + len(_BREAK_PLACEHOLDER) == second_table, (
            "the placeholder must end exactly where the target table starts"
        )
        assert fixed.find(_PAGE_BREAK_MARKER) < second_table

    def test_break_placeholder_is_sub_pixel_tall(self) -> None:
        """The break sentinel must not push a page-filling wrapper over."""
        from PySide6.QtGui import QTextBlockFormat

        from bootleg_catalog.core.layout_pdf_exporter import (
            _BREAK_PLACEHOLDER,
            _PAGE_BREAK_MARKER,
            _apply_native_formatting,
        )

        doc = QTextDocument()
        doc.setHtml(
            "<html><body>"
            f"{_BREAK_PLACEHOLDER}<p>after</p>"
            "</body></html>"
        )
        doc.setTextWidth(400)

        block = doc.begin()
        while block.isValid() and _PAGE_BREAK_MARKER not in block.text():
            block = block.next()
        assert block.isValid(), "placeholder block not found"

        layout = doc.documentLayout()
        height = layout.blockBoundingRect(block).height()
        # The parsed HTML alone keeps the line box tiny on every
        # platform (Qt may still round a sub-pixel line up to 1 px).
        assert height < 1.0, (
            f"break placeholder is {height:.3f} px tall; it must stay "
            "below 1 px so it cannot push a near-page-height wrapper "
            "onto the next page"
        )

        # The native pass pins the sentinel (fixed 1 px line height plus
        # a 1 pt run), so the shipped pipeline is deterministic: the
        # minimum line height Qt derives from a block font is platform
        # dependent, and macOS rounds it up to a full text line.
        _apply_native_formatting(doc)
        sentinel = doc.begin()
        assert _PAGE_BREAK_MARKER not in sentinel.text()
        sentinel_format = sentinel.blockFormat()
        assert sentinel_format.lineHeight() == pytest.approx(1.0)
        assert (
            sentinel_format.lineHeightType()
            == QTextBlockFormat.LineHeightTypes.FixedHeight.value
        )
        pinned = doc.documentLayout().blockBoundingRect(sentinel).height()
        # A 1 pt run is ~1.3 px, so Qt rounds the line box up to 2 px at
        # its coarsest; what matters is that it never becomes a full
        # text line (which is what macOS did without the pin).
        assert pinned <= 2.0, (
            f"the native page-break sentinel is {pinned:.3f} px tall"
        )

    def test_block_background_padding_keeps_recording_whole(
        self, tmp_path: Path,
    ) -> None:
        """Nested block tables tip a near-boundary recording over the edge.

        Regression: the wrapper extent was taken from the first/last
        block rect, which stops at the last TEXT block and ignores the
        padding/margin of the nested block-background table around it.
        A recording that overflowed the page by only that padding
        looked like it fit, so no break was inserted and its screenshot
        row stayed on page 1 while its tail text moved to page 2.
        Measurement now uses the wrapper table's own geometry
        (``frameBoundingRect``), which covers every nested table.

        The page is sized so the recording is only ~6 px taller than
        the space left on page 1 — a break is needed, but only just.
        """
        from PySide6.QtGui import QTextTable

        from bootleg_catalog.core.field_resolver import FieldResolver
        from bootleg_catalog.core.layout_text import parse_layout_lines
        from bootleg_catalog.core.layout_pdf_exporter import (
            _PAGE_BREAK_MARKER,
            _avoid_straddle_breaks,
            _make_text_document,
            _measure_wrappers,
            build_document_html,
            usable_height_px,
        )

        def wrapper_frames(document):
            return [
                frame for frame in document.rootFrame().childFrames()
                if isinstance(frame, QTextTable)
                and frame.rows() == 1 and frame.columns() == 1
            ]

        def table_has_image(document, frame) -> bool:
            cell = frame.cellAt(0, 0)
            limit = cell.lastPosition()
            block = document.findBlock(cell.firstPosition())
            while block.isValid() and block.position() < limit:
                if "\ufffc" in block.text():
                    return True
                following = block.next()
                if following.position() <= block.position():
                    break
                block = following
            return False

        def tail_block(document):
            found = None
            block = document.firstBlock()
            while block.isValid():
                if block.text().startswith("Tail "):
                    found = block
                following = block.next()
                if following.position() <= block.position():
                    break
                block = following
            return found

        resolver = FieldResolver()
        shot_rec = _make_resolved_recording(
            source_path="C:/media/edge.mkv",
            screenshot_paths=[],
        )
        shot_line = parse_layout_lines("[Screenshot:1]")[0]
        page_config = PageConfig(
            text_background_color="#F3F4F6",
            margin_top_mm=11.58,
            margin_bottom_mm=11.58,
        )
        page_h = float(usable_height_px(page_config))

        def build_html(image_path: Path) -> tuple[str, bool]:
            """Lay the fixture out; report whether it straddles a page.

            The bug symptom, before the pass: the screenshot row and the
            tail text of the SAME recording sit on different pages (the
            tail's last line runs onto page 2 while the image stays on
            1).
            """
            # Screenshots live on the underlying Recording model, which
            # is what the resolver reads them from.
            shot_rec.recording.screenshot_paths = [str(image_path)]
            shot_rec.lines = [
                resolver.resolve_line(shot_line, shot_rec.recording)[0],
            ] + [
                ResolvedLine(elements=[ResolvedElement(text=f"Tail {i:03d}")])
                for i in range(30)
            ]
            document = _make_document(
                recordings=[_make_long_recording(56), shot_rec],
                page_config=page_config,
            )
            candidate = build_document_html(document)
            unfixed = _make_text_document(candidate, page_config, page_h)
            unfixed_layout = unfixed.documentLayout()
            unfixed_target = wrapper_frames(unfixed)[1]
            tail = tail_block(unfixed)
            if tail is None:
                return candidate, False
            tail_page = int(
                unfixed_layout.blockBoundingRect(tail).bottom() // page_h
            )
            image_pages = {
                int(unfixed_layout.frameBoundingRect(child).top() // page_h)
                for child in unfixed_target.childFrames()
                if table_has_image(unfixed, child)
            }
            return candidate, bool(image_pages) and tail_page not in image_pages

        # Page arithmetic depends on the platform's font metrics, so the
        # straddle is searched for rather than assumed: the screenshot
        # row's height is nudged until the recording is cut by the page
        # edge — the exact case the pass has to repair.
        html = ""
        for height_px in (300, 320, 280, 340, 260, 360, 240, 380, 220, 400):
            image = _make_small_png(
                tmp_path / f"edge_shot_{height_px}.png",
                size=(400, height_px),
            )
            candidate, straddled = build_html(image)
            if straddled:
                html = candidate
                break
        assert html, (
            "fixture drift: the recording must straddle the page edge"
        )

        fixed = _avoid_straddle_breaks(html, page_config)

        forced_at = fixed.find(_PAGE_BREAK_MARKER)
        assert forced_at != -1, (
            "the nested-table overflow must force a break"
        )
        assert fixed.count(_PAGE_BREAK_MARKER) == 1
        assert fixed.find("Line 055") < forced_at < fixed.find("Tail 000"), (
            "the break must sit on the second recording, not the filler"
        )

        measured = _make_text_document(fixed, page_config, page_h)
        layout = measured.documentLayout()
        target = wrapper_frames(measured)[1]
        rect = layout.frameBoundingRect(target)
        top = rect.top()
        bottom = rect.bottom() - target.frameFormat().bottomMargin()
        assert int(top // page_h) == int(bottom // page_h), (
            "the forced recording must lie inside one page"
        )
        tail = tail_block(measured)
        assert tail is not None
        assert int(layout.blockBoundingRect(tail).top() // page_h) == int(
            top // page_h
        ), "the tail text must share its page with the wrapper"
        for child in target.childFrames():
            child_rect = layout.frameBoundingRect(child)
            assert int(child_rect.top() // page_h) == int(top // page_h), (
                "a screenshot row was orphaned from its recording"
            )

        wrappers = _measure_wrappers(fixed, page_config)
        assert wrappers is not None and len(wrappers) == 2
        for index, (w_top, w_bottom) in enumerate(wrappers):
            if w_bottom - w_top >= page_h - 3.0:
                continue  # taller than a page: splits by necessity
            assert (w_top % page_h) + (w_bottom - w_top) <= page_h, (
                f"wrapper {index} still straddles a page boundary"
            )

    def test_wrapper_extent_covers_nested_tables_not_their_margin(
        self,
    ) -> None:
        """Wrapper extents are the table's geometry, padding included.

        The extent must cover the nested background cell padding
        (padding belongs to the recording) but must stop before the
        wrapper's own bottom margin, which is the gap to the next
        recording — a margin crossing a page boundary is whitespace, not
        a split.
        """
        from PySide6.QtGui import QTextTable

        from bootleg_catalog.core.layout_pdf_exporter import (
            _make_text_document,
            _measure_layout,
            build_document_html,
            usable_height_px,
        )

        page_config = PageConfig(text_background_color="#F3F4F6")
        doc = _make_document(page_config=page_config)
        html = build_document_html(doc)
        measure = _measure_layout(html, page_config)
        assert measure is not None and len(measure.wrappers) == 1
        top, bottom = measure.wrappers[0]

        document = _make_text_document(
            html, page_config, float(usable_height_px(page_config)),
        )
        layout = document.documentLayout()
        wrapper = next(
            frame for frame in document.rootFrame().childFrames()
            if isinstance(frame, QTextTable)
            and frame.rows() == 1 and frame.columns() == 1
        )
        raw = layout.frameBoundingRect(wrapper)
        margin = wrapper.frameFormat().bottomMargin()
        assert top == raw.top()
        assert bottom == raw.bottom() - margin, (
            "the inter-recording margin must not count as content"
        )
        assert margin == 12.0, (
            "the emitted gap is PageConfig.recording_gap_px "
            "(default margin-bottom:12px)"
        )

        block = document.firstBlock()
        text_bottom = None
        last_block = None
        while block.isValid():
            if block.text().strip():
                text_bottom = layout.blockBoundingRect(block).bottom()
                last_block = block
            following = block.next()
            if following.position() <= block.position():
                break
            block = following
        assert text_bottom is not None and last_block is not None
        # The CSS background table pads its cell (4 px top/bottom), so
        # the wrapper extent extends past the last text block by that
        # cell padding — the padding is content, the 25 px margin is not.
        assert bottom - text_bottom == 4.0, (
            "the extent includes the background cell padding"
        )
        assert bottom < raw.bottom(), (
            "the inter-recording gap stays outside the content extent"
        )
        assert bottom < raw.bottom(), (
            "the inter-recording gap stays outside the content extent"
        )


# ---------------------------------------------------------------------------
# Screenshot visual config (L15.9.3)
# ---------------------------------------------------------------------------

class TestScreenshotVisualConfig:
    """``spacing_px`` controls the gap; border/background are abandoned.

    Each row is a zero-padding table of centred cells: ``spacing_px`` is
    subtracted from every image's column share, so the share (minus the
    sized image) is the ONLY thing separating neighbours —
    ``spacing_px=0`` lets images touch, larger values open a gap.  A row
    can never widen past the page because the width is derived from the
    column share.
    """

    def test_row_uses_table_with_spacing_share(
        self, tmp_path: Path,
    ) -> None:
        """The row is a strict table; spacing rides in the cell share.

        Qt adds invisible padding inside ``<table>``/``<td>`` whatever
        ``cellpadding`` says, so the row is a zero-padding table and the
        sized images are centred inside an even percentage share of the
        width: ``spacing_px`` is subtracted from that share (see
        ``test_spacing_px_controls_image_width``), which leaves the gap
        between neighbours and keeps the row inside the text column —
        no ``margin-right`` anywhere.
        """
        paths = [_make_small_png(tmp_path / f"shot{i}.png") for i in range(2)]
        doc = _screenshot_document(paths, n=2)
        out = tmp_path / "row_margin.pdf"

        _result, html = _export_capture_html(doc, out)

        assert (
            '<table width="100%" cellspacing="0" cellpadding="0" '
            'border="0" style="margin-top:8px;">'
        ) in html, "the row must be a strict borderless table"
        assert 'cellpadding="0"' in html
        assert html.count('<td width="') == 2, "one cell per image"
        assert 'width="50%"' in html, "two images split the row 50/50"
        assert html.count("<img") == 2
        # The gap comes from the centred cell share, never a margin.
        assert "margin-right" not in html

    def test_spacing_px_controls_image_width(
        self, tmp_path: Path,
    ) -> None:
        """``spacing_px`` is subtracted from the column share (not a constant).

        With ``spacing_px=0`` the images fill their whole column share;
        a larger ``spacing_px`` narrows them.  A hardcoded gutter would
        give both cases the same width.
        """
        from bootleg_catalog.core.layout_pdf_exporter import (
            _ROW_SAFETY_PX,
            usable_width_px,
        )

        def width_for(spacing: int) -> int:
            paths = [
                str(_make_small_png(tmp_path / f"x{spacing}_{i}.png",
                                    size=(500, 100)))
                for i in range(2)
            ]
            doc = _screenshot_document(
                paths, n=2,
                screenshot_config=ScreenshotConfig(spacing_px=spacing),
            )
            _r, html = _export_capture_html(doc, tmp_path / f"x{spacing}.pdf")
            return int(re.findall(r'width="(\d+)"', html)[0])

        safe_w = usable_width_px(PageConfig()) - _ROW_SAFETY_PX
        share = int(safe_w / 2)
        w_touch = width_for(0)
        w_gap = width_for(20)
        assert w_touch == share or w_touch == share - 1, (
            "spacing_px=0 must fill the full (safety-margin) column share"
        )
        assert w_touch > w_gap, "a larger spacing_px must narrow the images"

    def test_screenshot_markup_has_no_whitespace_between_cells(
        self, tmp_path: Path,
    ) -> None:
        """No whitespace around ``<td>``/``<img>``: Qt renders it as a gap.

        Qt's rich-text engine turns markup whitespace (a newline or a
        space) into a rendered space, so a ``spacing_px`` of 0 would
        still show a 2-3px gutter between neighbouring screenshots.
        """
        paths = [_make_small_png(tmp_path / f"shot{i}.png") for i in range(3)]
        doc = _screenshot_document(
            [str(p) for p in paths], n=3,
            screenshot_config=ScreenshotConfig(spacing_px=0),
        )

        _result, html = _export_capture_html(doc, tmp_path / "tight_row.pdf")

        assert re.findall(
            r'<td width="[^"]+" align="center"><img [^>]+></td>', html,
        ), "every cell must open with its image, without any whitespace"
        assert html.count("<td width=") == 3
        assert html.count("</td><td ") == 2, "neighbouring cells must touch"
        for separator in ("> <", ">\n", "\n<", ">\r\n"):
            assert separator not in html

    def test_zero_spacing_cells_match_image_width(
        self, tmp_path: Path,
    ) -> None:
        """``spacing_px=0`` sizes each cell to its image, so they touch."""
        paths = [_make_small_png(tmp_path / f"shot{i}.png") for i in range(3)]
        doc = _screenshot_document(
            [str(p) for p in paths], n=3,
            screenshot_config=ScreenshotConfig(spacing_px=0),
        )

        _result, html = _export_capture_html(doc, tmp_path / "touch_row.pdf")

        pairs = re.findall(
            r'<td width="(\d+)" align="center"><img [^>]*width="(\d+)"',
            html,
        )
        assert len(pairs) == 3
        for cell_w, image_w in pairs:
            assert int(cell_w) == int(image_w), (
                "a zero-spacing cell must be exactly as wide as its image"
            )

    def test_border_width_px_renders_no_border(
        self, tmp_path: Path,
    ) -> None:
        """border_width_px no longer strokes a border behind images.

        Images carry only their inline sizing/spacing style; a
        configured width must never reach the markup as a border.
        """
        paths = [_make_small_png(tmp_path / f"shot{i}.png") for i in range(2)]
        doc = _screenshot_document(
            paths, n=2, screenshot_config=ScreenshotConfig(border_width_px=2),
        )
        out_path = tmp_path / "bordered.pdf"

        _result, html = _export_capture_html(doc, out_path)

        # Match the markup, not the path (the tmp dir name contains "border").
        # Single-section document: no <hr> separator carries a border either.
        assert "border:" not in html
        assert "border-" not in html
        assert html.count("<img") == 2


# ---------------------------------------------------------------------------
# No stray "0" text block
# ---------------------------------------------------------------------------

class TestNoStrayZeros:
    """An impossible field value of 0 must never print a bare "0".

    Regression: ffmpeg reports ``channels=0`` for a broken/silent audio
    stream, and the ``Audio Channels`` resolver used to render that as a
    literal ``"0"`` — a stray digit on every page holding such a
    recording.  Zero now resolves to "unknown", which prints nothing.
    """

    def test_zero_audio_channels_prints_nothing(self, tmp_path: Path) -> None:
        """audio_channels=0 leaves the line blank — no stray '0' block."""
        from bootleg_catalog.core.field_resolver import FieldResolver
        from bootleg_catalog.core.layout_text import parse_layout_lines

        body = parse_layout_lines("Channels: {Audio Channels}")
        resolver = FieldResolver()
        rec = _make_recording(audio_channels=0)
        lines = [resolver.resolve_line(line, rec)[0] for line in body]
        doc = _make_document(
            recordings=[ResolvedRecording(recording=rec, lines=lines)],
            video_body=body,
        )
        out = tmp_path / "no-stray-zero.pdf"

        _result, html = _export_capture_html(doc, out)

        text = _document_text(html)
        assert "Channels:" in text, "the line itself must still render"
        assert "Channels: 0" not in text, (
            "audio_channels=0 must resolve to 'unknown', not a bare 0"
        )
        # Whole-document scan: no standalone 0 text block anywhere.
        assert not re.search(r"(?<![\w.])0(?![\w.])", text), (
            "the rendered PDF text contains a stray '0'"
        )


# ---------------------------------------------------------------------------
# Backgrounds abandoned (base-layout pass)
# ---------------------------------------------------------------------------

class TestNoBackgrounds:
    """Only highlight boxes reach the HTML; every other fill is painted.

    A fully highlighted line ships as one full-width block ``<div>``
    and a per-element ``highlight_color`` ships as a padded
    inline-block background box, but ``page_background_color`` and the
    header/footer band colours are painted directly onto every page by
    the exporter's QPainter (in the margin area for the bands) — they
    must never appear as CSS in the markup.  ``screenshot_config.background_color``
    stays dropped entirely.
    """

    def test_page_background_color_paints_not_embeds(
        self, tmp_path: Path,
    ) -> None:
        """page_background_color is painted per page, never emitted as CSS."""
        from bootleg_catalog.core.layout_pdf_exporter import _page_px

        doc = _make_document(
            page_config=PageConfig(page_background_color="#112233"),
        )
        out = tmp_path / "page-bg.pdf"

        result, html = _export_capture_html(doc, out)

        assert "background-color" not in html
        streams = _pdf_page_streams(result)
        assert streams, "the export must produce a page stream"
        rects = _rects_of_color(streams[0], "#112233")
        assert rects, "the page background must be painted on the page"
        page_w, page_h = _page_px(doc.layout.page_config)
        assert rects[0] == (0.0, 0.0, float(page_w), float(page_h)), (
            f"the page fill must cover the whole page, got {rects[0]}"
        )

    def test_header_background_color_stays_out_of_html(
        self, tmp_path: Path,
    ) -> None:
        """header_background_color no longer bands text rows in the HTML."""
        doc = _make_document(
            page_config=PageConfig(header_background_color="#F3F4F6"),
        )
        out = tmp_path / "row-bands.pdf"

        _result, html = _export_capture_html(doc, out)

        assert "background-color" not in html

    def test_chrome_band_fills_when_configured(self, tmp_path: Path) -> None:
        """header_background_color fills the PAINTED chrome band.

        The band itself is a painter rect (page geometry, full page
        width, centred on the top margin) — the markup still carries
        no ``background-color`` and no chrome text at all.
        """
        header = HeaderConfig(
            enabled=True, scope="all", center=TextSlot(text="Chrome"),
        )
        doc = _make_document(
            header=header,
            page_config=PageConfig(header_background_color="#112233"),
        )
        out = tmp_path / "chrome-bg.pdf"

        result, html, bands = _capture_chrome_ops(doc, out)

        assert "Chrome" not in html, "chrome text is painted, not flowed"
        assert "background-color" not in html
        rect_ops = [op for op in bands[0]["ops"] if op.kind == "rect"]
        assert rect_ops and rect_ops[0].color == "#112233"
        streams = _pdf_page_streams(result)
        assert _rects_of_color(streams[0], "#112233"), (
            "the configured band colour must reach the painted page"
        )

    def test_screenshot_background_color_is_ignored(
        self, tmp_path: Path,
    ) -> None:
        """screenshot_config.background_color no longer fills image cells."""
        paths = [_make_small_png(tmp_path / f"shot{i}.png") for i in range(2)]
        doc = _screenshot_document(
            paths, screenshot_config=ScreenshotConfig(background_color="#445566"),
        )
        out = tmp_path / "shot-bg.pdf"

        result, html = _export_capture_html(doc, out)

        assert _assert_pdf_created(result) == 1
        assert html.count("<img") == 2
        assert "background-color" not in html

    def test_fully_configured_document_has_no_background_color(
        self, tmp_path: Path,
    ) -> None:
        """Only the highlighted run ships a background box in the markup.

        Page, header and screenshot colours plus a highlighted run and
        a chrome header — the known sources of a background — together
        still produce markup whose ONLY ``background-color`` is the
        highlighted run's box; the painted fills never reach the HTML.
        """
        header = HeaderConfig(
            enabled=True, scope="all", center=TextSlot(text="Chrome"),
        )
        paths = [_make_small_png(tmp_path / f"shot{i}.png") for i in range(2)]
        rec = _make_resolved_recording(
            lines=[ResolvedLine(elements=[
                ResolvedElement(
                    text="marked", style=ElementStyle(highlight_color="#f3f4f6"),
                ),
            ])],
            screenshot_paths=paths,
        )
        from bootleg_catalog.core.field_resolver import FieldResolver
        from bootleg_catalog.core.layout_text import parse_layout_lines

        body = parse_layout_lines("[Screenshot:2]")
        resolver = FieldResolver()
        rec.lines.extend(resolver.resolve_line(l, rec.recording)[0] for l in body)
        doc = _make_document(
            recordings=[rec],
            header=header,
            video_body=body,
            page_config=PageConfig(
                page_background_color="#112233",
                header_background_color="#E5E7EB",
            ),
            screenshot_config=ScreenshotConfig(background_color="#445566"),
        )
        out = tmp_path / "all_bg.pdf"

        _result, html = _export_capture_html(doc, out)

        assert "Chrome" not in html, (
            "chrome slots are painted per page, never flowed as markup"
        )
        assert html.count("<img") == 2
        assert (
            '<div style="background-color:#f3f4f6; padding: 8px 12px;'
            ' margin: 4px 0; width: 100%; box-sizing: border-box;">marked</div>'
        ) in html, "the highlighted run keeps its full-width background block"
        for colour in ("#112233", "#E5E7EB", "#445566"):
            assert colour not in html, (
                f"painted fill {colour} must never ship as CSS"
            )


# ---------------------------------------------------------------------------
# Header / footer text slot resolution
# ---------------------------------------------------------------------------

class TestResolveTextSlot:
    def test_resolves_markers_and_plain_text(self) -> None:
        """{Field}/[Field] markers resolve; plain text passes through."""
        rec = _make_recording(show="My Show")
        slot = TextSlot(text="[Show] ({Duration}) literal")
        assert resolve_text_slot(slot, rec) == "My Show (2:00:00) literal"

    def test_missing_field_resolves_to_empty_string(self) -> None:
        """An unregistered field resolves to empty, not an error."""
        rec = _make_recording()
        slot = TextSlot(text="A[NoSuchField]B")
        assert resolve_text_slot(slot, rec) == "AB"


# ---------------------------------------------------------------------------
# Page chrome header / footer (L15.7d)
# ---------------------------------------------------------------------------

class TestPDFHeaderFooter:
    def test_header_resolves_markers_against_recording(
        self, tmp_path: Path,
    ) -> None:
        """A header center slot with [Show] resolves against the recording.

        "Alegría" (í = U+00ED) is latin-1, so validation passes; the
        resolved text reaches the painter as a chrome text op (chrome
        is painted per page, no longer part of the HTML flow).
        """
        header = HeaderConfig(
            enabled=True,
            scope="all",
            center=TextSlot(text="Alegr\u00eda / [Show]"),
        )
        rec = _make_resolved_recording(show="Alegr\u00eda 2010")
        doc = _make_document(recordings=[rec], header=header)
        out = tmp_path / "header_resolve.pdf"

        result, _html, bands = _capture_chrome_ops(doc, out)

        assert _assert_pdf_created(result) == 1
        texts = [op.text for op in bands[0]["ops"] if op.kind == "text"]
        assert "Alegr\u00eda / Alegr\u00eda 2010" in texts

    def test_header_scope_first_renders_once(
        self, tmp_path: Path,
    ) -> None:
        """scope="first": the band paints on page 1 and nowhere else.

        Chrome is painted per page by the exporter's QPainter loop, so
        the scope flag now really means "first page": the band's
        background rectangle exists in page 1's stream and in no other
        page's (the Preview's page-1-only band, per page).
        """
        header = HeaderConfig(
            enabled=True,
            scope="first",
            center=TextSlot(text="First Page Only"),
        )
        rec = _make_long_recording(num_lines=120)
        doc = _make_document(
            recordings=[rec],
            header=header,
            page_config=PageConfig(header_background_color="#00FF00"),
        )
        out = tmp_path / "header_first.pdf"

        result = export_layout_pdf(doc, out)

        pages = _assert_pdf_created(result)
        assert pages >= 2, "the fixture must span multiple pages"
        streams = _pdf_page_streams(result)
        assert len(streams) == pages
        band_pages = [
            index
            for index, stream in enumerate(streams)
            if _rects_of_color(stream, "#00FF00")
        ]
        assert band_pages == [0], (
            f"scope='first' must paint the header on page 1 only, got {band_pages}"
        )

    def test_header_scope_all_renders_the_header(
        self, tmp_path: Path,
    ) -> None:
        """scope="all": the band background paints on EVERY page."""
        header = HeaderConfig(
            enabled=True,
            scope="all",
            center=TextSlot(text="Every Page"),
        )
        rec = _make_long_recording(num_lines=120)
        doc = _make_document(
            recordings=[rec],
            header=header,
            page_config=PageConfig(header_background_color="#00FF00"),
        )
        out = tmp_path / "header_all.pdf"

        result = export_layout_pdf(doc, out)

        pages = _assert_pdf_created(result)
        assert pages >= 2
        streams = _pdf_page_streams(result)
        assert len(streams) == pages
        band_pages = [
            index
            for index, stream in enumerate(streams)
            if _rects_of_color(stream, "#00FF00")
        ]
        assert band_pages == list(range(pages)), (
            f"scope='all' must paint the header on every page, got {band_pages}"
        )

    def test_header_slot_colour_scoped_to_slot(self, tmp_path: Path) -> None:
        """A TextSlot colour styles only that slot's text op (v1.1.2 issue 4).

        The colour rides on the slot's own chrome op — neither the band
        background nor any other slot can inherit it.
        """
        from bootleg_catalog.core.layout_pdf_exporter import _CHROME_TEXT_COLOR

        header = HeaderConfig(
            enabled=True,
            scope="all",
            left=TextSlot(text="Red Header", color="#FF0000"),
            right=TextSlot(text="Plain Right"),
        )
        doc = _make_document(
            recordings=[_make_resolved_recording()],
            header=header,
        )
        out_path = tmp_path / "header_slot_colour.pdf"

        result, _html, bands = _capture_chrome_ops(doc, out_path)

        assert _assert_pdf_created(result) == 1
        text_ops = {
            op.align: op for op in bands[0]["ops"] if op.kind == "text"
        }
        assert text_ops["left"].color == "#FF0000"
        assert text_ops["left"].text == "Red Header"
        assert text_ops["right"].color == _CHROME_TEXT_COLOR, (
            "an uncoloured slot falls back to the preview chrome grey"
        )
        assert text_ops["right"].text == "Plain Right"

    def test_header_band_top_offset_is_5mm(self, tmp_path: Path) -> None:
        """The header band's y is a fixed 5 mm below the page top.

        The band must never sit at the page edge: ``_chrome_ops`` pins
        the header to ``_CHROME_HEADER_TOP_MARGIN_MM`` of top breathing
        room rather than centring it on the top margin.
        """
        from bootleg_catalog.core.layout_pdf_exporter import (
            _CHROME_HEADER_TOP_MARGIN_MM,
            _MM_TO_PX,
        )

        header = HeaderConfig(
            enabled=True, scope="all", center=TextSlot(text="Chrome"),
        )
        doc = _make_document(header=header)
        out = tmp_path / "header_offset.pdf"

        _result, _html, bands = _capture_chrome_ops(doc, out)

        assert bands and bands[0]["at_top"] is True
        band = next(op for op in bands[0]["ops"] if op.kind == "band")
        assert band.rect[1] == round(_CHROME_HEADER_TOP_MARGIN_MM * _MM_TO_PX)
        assert band.rect[1] == round(5 * _MM_TO_PX)

    def test_footer_renders(self, tmp_path: Path) -> None:
        """An enabled footer resolves its text into the footer band ops."""
        footer = FooterConfig(
            enabled=True,
            center=TextSlot(text="Bootleg Catalog [Show]"),
        )
        rec = _make_long_recording(num_lines=120, show="Live 1999")
        doc = _make_document(recordings=[rec], footer=footer)
        out = tmp_path / "footer_all.pdf"

        result, _html, bands = _capture_chrome_ops(doc, out)

        pages = _assert_pdf_created(result)
        assert pages >= 2
        footers = [band for band in bands if band["footer"]]
        assert footers, "the export never planned a footer band"
        assert footers[0]["at_top"] is False
        texts = [op.text for op in footers[0]["ops"] if op.kind == "text"]
        assert "Bootleg Catalog Live 1999" in texts

    def test_footer_text_is_plain_not_bold(self, tmp_path: Path) -> None:
        """Footer text rides an explicit normal-weight 9 pt body-font op.

        The footer band used to inherit the Show Header's bold — the
        footer op now pins 9 pt, ``bold=False`` and the preview's body
        font itself, so no inherited weight can reach it.
        """
        footer = FooterConfig(
            enabled=True,
            center=TextSlot(text="Plain Footer"),
        )
        rec = _make_long_recording(num_lines=3)
        doc = _make_document(recordings=[rec], footer=footer)
        out = tmp_path / "footer_plain.pdf"

        _result, _html, bands = _capture_chrome_ops(doc, out)

        footer_band = next(band for band in bands if band["footer"])
        text_op = next(
            op for op in footer_band["ops"] if op.kind == "text"
        )
        assert text_op.text == "Plain Footer"
        assert text_op.size_pt == 9.0, "the footer renders at 9 pt"
        assert text_op.bold is False, "the footer must never be bold"
        body_font = doc.layout.page_config.body_font or "Helvetica"
        assert text_op.family == body_font, "the footer uses the body font"

    def test_disabled_header_draws_nothing(self, tmp_path: Path) -> None:
        """enabled=False on the header → no chrome band at all."""
        header = HeaderConfig(
            enabled=False,
            scope="all",
            center=TextSlot(text="Never Shown"),
        )
        doc = _make_document(header=header)
        out = tmp_path / "header_disabled.pdf"

        result, html, bands = _capture_chrome_ops(doc, out)

        assert _assert_pdf_created(result) == 1
        assert "Never Shown" not in html
        # A disabled config never resolves to a drawable row, so the
        # painter receives no ops; the markup carries no chrome at all.
        assert all(band["row"] is None for band in bands)
        assert all(band["ops"] == [] for band in bands)
        assert "border-collapse" not in html

    def test_document_without_recordings_skips_header_footer(
        self, tmp_path: Path,
    ) -> None:
        """No recordings → no resolution context → no chrome, no crash."""
        header = HeaderConfig(
            enabled=True, scope="all", center=TextSlot(text="[Show]"),
        )
        footer = FooterConfig(
            enabled=True, center=TextSlot(text="[Duration]"),
        )
        layout = _make_layout(header=header, footer=footer)
        section = ResolvedShowSection(
            show_name="Empty Show",
            header_lines=[ResolvedLine(elements=[ResolvedElement(text="Empty Show")])],
            recordings=[],
        )
        doc = ResolvedExportDocument(
            layout=layout,
            show_sections=[section],
            separator=None,
        )
        out = tmp_path / "no_recordings.pdf"

        result, html = _export_capture_html(doc, out)

        assert _assert_pdf_created(result) == 1
        assert "<table" not in html, (
            "an all-empty chrome row must not draw a band"
        )
        assert "Empty Show" in _document_text(html)


# ---------------------------------------------------------------------------
# Logo slots (L15.7f.3)
# ---------------------------------------------------------------------------

class TestPDFLogoSlots:
    """LogoSlots resolve against app_data_dir()/layouts/."""

    def test_header_logo_slot_embeds_image(
        self, tmp_path: Path,
    ) -> None:
        """A present logo keeps its configured mm width in the band."""
        layouts = tmp_path / "layouts"
        layouts.mkdir()
        _make_small_png(layouts / "test_logo.png")
        header = HeaderConfig(
            enabled=True,
            center=LogoSlot(width_mm=15, logo_file="test_logo.png"),
        )
        doc = _make_document(
            header=header,
            page_config=PageConfig(header_background_color="#F3F4F6"),
        )
        out = tmp_path / "header_logo.pdf"

        with patch(
            "bootleg_catalog.core.layout_pdf_exporter.app_data_dir",
            return_value=tmp_path,
        ):
            # The resolver anchors on app_data_dir()/layouts/, not cwd.
            assert resolve_logo_slot(header.center) == layouts / "test_logo.png"
            result, _html, bands = _capture_chrome_ops(doc, out)

        assert _assert_pdf_created(result) == 1
        image_ops = [
            op for op in bands[0]["ops"] if op.kind == "image"
        ]
        assert len(image_ops) == 1
        assert image_ops[0].path == str(layouts / "test_logo.png")
        # 15 mm at 96 dpi = 57 px; the 100x50 source halves that height.
        assert abs(image_ops[0].rect[2] - 57) <= 1
        assert abs(image_ops[0].rect[3] - 29) <= 1
        text_h = _standard_text_line_height()
        band = next(op for op in bands[0]["ops"] if op.kind == "rect")
        assert band.rect[3] == max(text_h, image_ops[0].rect[3]) + 6
        # Vertically centred: equal space above and below the image.
        top = image_ops[0].rect[1] - band.rect[1]
        bottom = (band.rect[1] + band.rect[3]) - (
            image_ops[0].rect[1] + image_ops[0].rect[3]
        )
        assert abs(top - bottom) <= 1

    def test_logo_only_band_height_is_capped_at_15mm(
        self, tmp_path: Path,
    ) -> None:
        """A 50 mm square logo never pushes the band past 15 mm.

        The band height is hard-clamped to ``_MAX_BAND_H_MM``; a logo
        taller than the cap's content area is scaled down uniformly
        (aspect ratio preserved) until it fits, so a huge ``width_mm``
        cannot eat the page.
        """
        from bootleg_catalog.core.layout_pdf_exporter import (
            _CHROME_BAND_PADDING_PX,
            _MAX_BAND_H_MM,
            _MM_TO_PX,
        )

        layouts = tmp_path / "layouts"
        layouts.mkdir()
        _make_small_png(layouts / "square.png", size=(400, 400))
        header = HeaderConfig(
            enabled=True,
            center=LogoSlot(width_mm=50, logo_file="square.png"),
        )
        doc = _make_document(
            header=header,
            page_config=PageConfig(header_background_color="#F3F4F6"),
        )
        out = tmp_path / "logo_only.pdf"

        with patch(
            "bootleg_catalog.core.layout_pdf_exporter.app_data_dir",
            return_value=tmp_path,
        ):
            result, _html, bands = _capture_chrome_ops(doc, out)

        assert _assert_pdf_created(result) == 1
        rect_ops = [op for op in bands[0]["ops"] if op.kind == "rect"]
        image_ops = [op for op in bands[0]["ops"] if op.kind == "image"]
        assert rect_ops and image_ops
        max_band_h = round(_MAX_BAND_H_MM * _MM_TO_PX)
        logo_w, logo_h = image_ops[0].rect[2], image_ops[0].rect[3]
        assert abs(logo_w - logo_h) <= 1.0, "the square source stays square"
        assert logo_h <= max_band_h - _CHROME_BAND_PADDING_PX, (
            "the logo must fit the capped band's content area"
        )
        band = rect_ops[0]
        assert band.rect[3] <= max_band_h, "the band height must never exceed 15 mm"
        assert band.rect[3] == max_band_h, (
            "a capped band still fills the full 15 mm allowance"
        )
        # Vertically centred: equal space above and below the image.
        top = image_ops[0].rect[1] - band.rect[1]
        bottom = (band.rect[1] + band.rect[3]) - (
            image_ops[0].rect[1] + image_ops[0].rect[3]
        )
        assert abs(top - bottom) <= 1

    def test_logo_width_is_capped_at_half_the_page(
        self, tmp_path: Path,
    ) -> None:
        """A huge width_mm is capped at half the page; the band still fits.

        The tall 1:2 source also proves the logo height drives the band
        once the configured width is honoured.
        """
        from bootleg_catalog.core.layout_pdf_exporter import _page_px

        layouts = tmp_path / "layouts"
        layouts.mkdir()
        _make_small_png(layouts / "tall.png", size=(200, 400))
        page_config = PageConfig(header_background_color="#F3F4F6")
        header = HeaderConfig(
            enabled=True,
            center=LogoSlot(width_mm=300, logo_file="tall.png"),
        )
        doc = _make_document(header=header, page_config=page_config)
        out = tmp_path / "logo_capped.pdf"

        with patch(
            "bootleg_catalog.core.layout_pdf_exporter.app_data_dir",
            return_value=tmp_path,
        ):
            result, _html, bands = _capture_chrome_ops(doc, out)

        assert _assert_pdf_created(result) == 1
        page_w, _page_h = _page_px(page_config)
        image = next(op for op in bands[0]["ops"] if op.kind == "image")
        band = next(op for op in bands[0]["ops"] if op.kind == "rect")
        assert image.rect[2] <= page_w / 2 + 1, (
            "the logo width must be capped at half the page"
        )
        assert abs(image.rect[2] / image.rect[3] - 0.5) < 0.01
        text_h = _standard_text_line_height()
        assert band.rect[3] == max(text_h, image.rect[3]) + 6
        assert image.rect[1] >= band.rect[1]
        assert image.rect[1] + image.rect[3] <= band.rect[1] + band.rect[3] + 1

    def test_header_missing_logo_file_draws_nothing(
        self, tmp_path: Path,
    ) -> None:
        """A logo_file absent from disk → the row draws nothing, no error."""
        header = HeaderConfig(
            enabled=True,
            center=LogoSlot(width_mm=15, logo_file="missing.png"),
        )
        doc = _make_document(header=header)
        out = tmp_path / "header_logo_missing.pdf"

        with patch(
            "bootleg_catalog.core.layout_pdf_exporter.app_data_dir",
            return_value=tmp_path,
        ):
            result, html, bands = _capture_chrome_ops(doc, out)

        assert _assert_pdf_created(result) == 1
        assert "<img" not in html
        # A row whose only slot resolved empty plans no paint at all.
        assert all(band["ops"] == [] for band in bands)
        assert "border-collapse" not in html, (
            "a row whose only slot resolved empty must stay invisible"
        )

    def test_resolve_logo_slot_absent_and_missing(self, tmp_path: Path) -> None:
        """logo_file=None → None; a file absent from layouts/ → None."""
        assert resolve_logo_slot(LogoSlot(logo_file=None)) is None
        with patch(
            "bootleg_catalog.core.layout_pdf_exporter.app_data_dir",
            return_value=tmp_path,
        ):
            assert resolve_logo_slot(LogoSlot(logo_file="missing.png")) is None


# ---------------------------------------------------------------------------
# Font application
# ---------------------------------------------------------------------------

class TestFontApplication:
    """Resolved PageConfig fonts reach the markup.

    Qt resolves (or falls back on) families itself; the exporter's job
    is to hand the configured families to the renderer.  This replaces
    the fpdf2-era file-resolution tests (``_resolve_font``, .ttc/
    variable-font pinning) — machinery removed with the engine.
    """

    def test_default_fonts_reach_html(self, tmp_path: Path) -> None:
        """The default Helvetica body font reaches the body markup."""
        doc = _make_document()
        out = tmp_path / "default_font.pdf"

        _result, html = _export_capture_html(doc, out)

        assert "font-family:&quot;Helvetica&quot;" in html

    def test_custom_body_font_reaches_html(self, tmp_path: Path) -> None:
        """body_font="Arial" reaches the body markup (Bug G)."""
        doc = _make_document(page_config=PageConfig(body_font="Arial"))
        out = tmp_path / "body_custom_font.pdf"

        result, html = _export_capture_html(doc, out)

        assert _assert_pdf_created(result) == 1
        assert "font-family:&quot;Arial&quot;" in html

    def test_header_band_uses_custom_header_font(self, tmp_path: Path) -> None:
        """The chrome band uses header_font; the show title uses body_font."""
        header = HeaderConfig(
            enabled=True, scope="all", center=TextSlot(text="Header Chrome"),
        )
        doc = _make_document(
            header=header,
            page_config=PageConfig(header_font="Arial"),
        )
        out = tmp_path / "header_custom_font.pdf"

        result, html, bands = _capture_chrome_ops(doc, out)

        assert _assert_pdf_created(result) == 1
        # Chrome slot text carries the header family...
        text_op = next(
            op for op in bands[0]["ops"] if op.kind == "text"
        )
        assert text_op.family == "Arial"
        # ...but the show-header title block uses the BODY family
        # ("Helvetica" here), not the chrome header face.
        show_style = _enclosing_style(html, "Test Show")
        assert "Helvetica" in show_style
        assert "Arial" not in show_style

    def test_missing_font_family_still_exports(self, tmp_path: Path) -> None:
        """An uninstalled family exports anyway — Qt falls back.

        Replaces the old warning test: with the file-scan machinery
        removed there is no logger hook; the fallback is Qt's own.
        """
        doc = _make_document(
            page_config=PageConfig(body_font="ThisFontDoesNotExist"),
        )
        out = tmp_path / "missing_font_body.pdf"

        result, html = _export_capture_html(doc, out)

        assert _assert_pdf_created(result) == 1
        assert "ThisFontDoesNotExist" in html

    def test_head_style_block_declares_configured_families(
        self, tmp_path: Path,
    ) -> None:
        """The <head> style block declares the exact configured names.

        Qt matches families by exact spelling ('Google Sans',
        'Manrope'), so the export pins both configured families in a
        CSS block at the top of the document, alongside the inline
        spans that carry them per element.
        """
        doc = _make_document(
            page_config=PageConfig(
                body_font="Google Sans", header_font="Manrope",
            ),
        )
        out = tmp_path / "head_style_families.pdf"

        result, html = _export_capture_html(doc, out)

        assert _assert_pdf_created(result) == 1
        assert "font-family: 'Google Sans', sans-serif;" in html
        assert "font-family: 'Manrope', sans-serif;" in html


# ---------------------------------------------------------------------------
# Screenshot single pass (Bug E)
# ---------------------------------------------------------------------------

class TestScreenshotSinglePass:
    """[Screenshot:N] renders exactly once — no trailing duplicate.

    The export is driven both ways screenshots can reach it: the token
    resolves from ``recording.screenshot_paths`` while the export
    window also passes ``screenshot_paths_by_recording``.  Both
    together must still render each image once, at the token position.
    """

    def test_screenshots_drawn_once_at_token_position(
        self, tmp_path: Path,
    ) -> None:
        """2 screenshots at [Screenshot:2] render 2 images, not 4."""
        from bootleg_catalog.core.field_resolver import FieldResolver
        from bootleg_catalog.core.layout_text import parse_layout_lines

        paths = [
            str(_make_small_png(tmp_path / f"shot{i}.png")) for i in range(2)
        ]
        body = parse_layout_lines("[Screenshot:2]")
        rec = _make_recording(screenshot_paths=paths)
        resolver = FieldResolver()
        resolved_lines = [resolver.resolve_line(line, rec)[0] for line in body]
        recording = ResolvedRecording(recording=rec, lines=resolved_lines)
        doc = _make_document(recordings=[recording], video_body=body)

        _result, html = _export_capture_html(
            doc,
            tmp_path / "single_pass.pdf",
            screenshot_paths_by_recording={rec.source_path: paths},
        )

        assert html.count("<img") == 2


# ---------------------------------------------------------------------------
# Separator fallback (Bug F)
# ---------------------------------------------------------------------------

class TestSeparatorFallback:
    """The separator draws as an unbreakable <hr>, never a repeated glyph.

    Multiplying the separator character (sep * 80) overflowed or wrapped
    whenever the font changed; the rule is now a plain ``<hr>`` that
    always paints as one line, like the Preview's grey divider.  The
    separator string itself only acts as an on/off flag — its glyph
    content never reaches the markup.
    """

    def test_box_separator_reaches_html_verbatim(
        self, tmp_path: Path,
    ) -> None:
        """A configured separator becomes exactly one <hr>, no glyph run."""
        doc = _make_two_section_document("\u2500")
        out = tmp_path / "box_separator.pdf"

        _result, html = _export_capture_html(doc, out)

        assert html.count("<hr") == 1, "one rule between the two sections"
        assert '<hr style="border: 0; border-top: 1px solid #999999; ' in html
        assert 'margin: 10px 0; page-break-inside: avoid;">' in html
        # The character content never reaches the markup, so no repeated
        # glyph run can overflow or wrap when the font changes.
        assert "\u2500" not in html

    def test_default_layout_uses_ascii_separator(self) -> None:
        """default_layout() seeds "-", not the U+2500 box char (F fix 2)."""
        from bootleg_catalog.core.layout_manager import default_layout

        assert default_layout().separator == "-"

    def test_custom_font_with_box_separator(self, tmp_path: Path) -> None:
        """Bugs F+G together: custom family applied, separator still an <hr>."""
        doc = _make_two_section_document(
            "\u2500",
            page_config=PageConfig(body_font="Arial"),
        )
        out = tmp_path / "font_and_separator.pdf"

        _result, html = _export_capture_html(doc, out)

        assert "Arial" in html
        assert html.count("<hr") == 1
        assert "\u2500" not in html


def test_divider_marks_follow_flow_order_and_style() -> None:
    from bootleg_catalog.core.layout_pdf_exporter import build_document_html
    from bootleg_catalog.models.resolved_export import ResolvedMark

    layout = _make_layout(
        page_config=PageConfig(show_header_background_color="#ABCDEF"),
        divider_header_style=ElementStyle(font_size=18, bold=True),
    )
    rec_a = ResolvedRecording(
        recording=_make_recording("C:/media/a.mkv"),
        lines=[ResolvedLine(elements=[ResolvedElement(text="A-BODY")])],
    )
    rec_b = ResolvedRecording(
        recording=_make_recording("C:/media/b.mkv"),
        lines=[ResolvedLine(elements=[ResolvedElement(text="B-BODY")])],
    )
    sections = [
        ResolvedShowSection(
            show_name="Show One",
            header_lines=[ResolvedLine(elements=[ResolvedElement(text="SHOW-ONE")])],
            recordings=[rec_a],
        ),
        ResolvedShowSection(
            show_name="Show Two",
            header_lines=[ResolvedLine(elements=[ResolvedElement(text="SHOW-TWO")])],
            recordings=[rec_b],
        ),
    ]
    doc = ResolvedExportDocument(
        layout=layout,
        show_sections=sections,
        separator="\u2500",
        marks=[
            ResolvedMark("divider", "START", 0),
            ResolvedMark("chapter", "BETWEEN", 1),
            ResolvedMark("divider", "END", 2),
        ],
    )
    html = build_document_html(doc)
    order = [html.index(tok) for tok in (
        "START", "SHOW-ONE", "A-BODY", "BETWEEN", "SHOW-TWO", "B-BODY", "END"
    )]
    assert order == sorted(order)
    assert "background-color:#ABCDEF" in html
    assert "font-size:18pt" in html
    assert "font-weight:bold" in html


def test_mark_before_straddling_wrapper_breaks_before_mark() -> None:
    """A divider immediately before a straddling wrapper moves with it."""
    from bootleg_catalog.core import layout_pdf_exporter as mod
    from bootleg_catalog.core.layout_pdf_exporter import (
        _AVOID_MARKER,
        _BREAK_PLACEHOLDER,
        _DIVIDER_MARKER,
        _PAGE_BREAK_MARKER,
        _avoid_straddle_breaks,
        _measure_layout,
        build_document_html,
    )
    from bootleg_catalog.models.resolved_export import ResolvedMark

    layout = _make_layout()
    recordings = [
        _make_long_recording(30, source_path="C:/media/filler.mkv"),
        _make_long_recording(20, source_path="C:/media/target.mkv"),
    ]
    section = ResolvedShowSection(
        show_name="Shows",
        header_lines=[ResolvedLine(elements=[ResolvedElement(text="Shows")])],
        recordings=recordings,
    )
    doc = ResolvedExportDocument(
        layout=layout,
        show_sections=[section],
        separator=None,
        marks=[ResolvedMark("divider", "KEEP-WITH-NEXT", 1)],
    )
    html = build_document_html(doc)
    page_config = layout.page_config

    base = _measure_layout(html, page_config)
    assert base is not None
    assert len(base.wrappers) == 2
    assert len(base.mark_lines) == 1
    mark_top, mark_bottom, follower = base.mark_lines[0]
    assert follower == 1
    target_top, target_bottom = base.wrappers[1]
    target_height = base.wrapper_heights[1]

    # Pick a page height whose first boundary falls inside the marked
    # target wrapper: it straddles, yet it would fit on a fresh page.
    page_h = (target_top + target_bottom) / 2.0
    assert target_height < page_h - mod._AVOID_MIN_SLACK_PX
    assert target_top < page_h < target_bottom
    assert mark_top < target_top and mark_bottom < target_top

    fixed = _avoid_straddle_breaks(html, page_config, page_height=page_h)
    assert fixed.count(_PAGE_BREAK_MARKER) == 1
    assert (
        f"{_BREAK_PLACEHOLDER}{_DIVIDER_MARKER}" in fixed
    ), "the break must be inserted before the divider mark"
    assert f"{_BREAK_PLACEHOLDER}{_AVOID_MARKER}" not in fixed

    final = _measure_layout(fixed, page_config, page_h)
    assert final is not None
    assert mod._orphaned_mark_blocks(final, page_h) == set()
    for index, (top, bottom) in enumerate(final.wrappers):
        height = final.wrapper_heights[index]
        if height >= page_h - mod._AVOID_MIN_SLACK_PX:
            continue
        assert (top % page_h) + height <= page_h + 1e-6, (
            f"wrapper {index} still crosses a page boundary"
        )


def test_divider_html_style_matches_preview_qfont_default(qt_app) -> None:
    """Default divider typography is identical in PDF HTML and Preview."""
    from bootleg_catalog.core.layout_pdf_exporter import (
        _divider_block_html,
        _load_font,
        build_document_html,
    )
    from bootleg_catalog.models.resolved_export import ResolvedMark
    from bootleg_catalog.ui.widgets.export_preview_widget import PreviewWidget

    layout = _make_layout()
    recording = ResolvedRecording(
        recording=_make_recording("C:/media/divider.mkv"),
        lines=[ResolvedLine(elements=[ResolvedElement(text="BODY")])],
    )
    section = ResolvedShowSection(
        show_name="Show",
        header_lines=[ResolvedLine(elements=[ResolvedElement(text="Show")])],
        recordings=[recording],
    )
    doc = ResolvedExportDocument(
        layout=layout,
        show_sections=[section],
        separator=None,
        marks=[ResolvedMark("divider", "SECTION", 0)],
    )
    body_family = _load_font(layout.page_config.body_font)
    html = build_document_html(doc)
    block = _divider_block_html(doc.marks[0], layout, body_family, None)
    assert block in html
    assert f"font-family:&quot;{body_family}&quot;" in block
    assert "font-size:14pt" in block
    assert block.count("font-weight:bold") == 1
    assert "font-weight:normal" not in block
    assert "font-style:normal" in block

    widget = PreviewWidget()
    widget.set_document(doc)
    divider_ops = [
        op for layout_page in widget._layouts
        for op in layout_page.ops
        if op[0] == "divider"
    ]
    assert len(divider_ops) == 1
    font = divider_ops[0][2]
    assert font.family() == body_family
    assert font.pointSizeF() == pytest.approx(14 * widget._scale)
    assert font.bold() is True
    assert font.italic() is False


# ---------------------------------------------------------------------------
# Heavy header faces: no double bold
# ---------------------------------------------------------------------------

class TestHeavyHeaderFont:
    def test_heavy_markers_detected(self) -> None:
        from bootleg_catalog.core.layout_pdf_exporter import _is_heavy_font

        assert _is_heavy_font("Segoe UI Black") is True
        assert _is_heavy_font("Arial Black") is True
        assert _is_heavy_font("Inter ExtraBold") is True
        assert _is_heavy_font("Ultra Condensed") is True
        assert _is_heavy_font("Helvetica") is False
        assert _is_heavy_font("Segoe UI") is False
        assert _is_heavy_font(None) is False
        assert _is_heavy_font("") is False

    def _header_div(self, body_font: str) -> str:
        # The show-header block now draws with the BODY family, so the
        # heavy-face guard runs on ``body_font``.  ``header_font`` (the
        # chrome band face) is irrelevant to this block.
        from bootleg_catalog.core.layout_resolver import LayoutResolver
        from bootleg_catalog.core.show_grouper import group_by_show
        from bootleg_catalog.models.layout_model import PageConfig

        page_config = PageConfig(body_font=body_font, header_font="Arial")
        layout = _make_layout()
        layout.page_config = page_config
        rec = _make_recording(show="Alegria")
        doc = LayoutResolver().resolve(layout, group_by_show([rec]))
        html = build_document_html(doc)
        match = re.search(
            r"<div style=\"margin:0; padding:0; page-break-after: avoid;[^\"]*\"",
            html,
        )
        assert match is not None
        return match.group(0)

    def test_heavy_header_face_skips_font_weight(self) -> None:
        div = self._header_div("Segoe UI Black")
        assert "font-weight:bold" not in div
        assert "Segoe UI Black" in div

    def test_normal_header_face_still_bold(self) -> None:
        div = self._header_div("Segoe UI")
        assert "font-weight:bold" in div


# ---------------------------------------------------------------------------
# Configured inter-recording gap
# ---------------------------------------------------------------------------

class TestRecordingGap:
    @staticmethod
    def _wrapper_margins(html: str) -> list[str]:
        return re.findall(
            r'cellpadding="0" style="page-break-inside: avoid; '
            r'margin-bottom:(\d+)px;">',
            html,
        )

    def _html(self, gap: int) -> str:
        from bootleg_catalog.core.layout_resolver import LayoutResolver
        from bootleg_catalog.core.show_grouper import group_by_show

        layout = _make_layout()
        layout.page_config = PageConfig(recording_gap_px=gap)
        recs = [
            _make_recording(show="A", venue="V1"),
            _make_recording(show="A", venue="V2"),
        ]
        doc = LayoutResolver().resolve(layout, group_by_show(recs))
        return build_document_html(doc)

    def test_default_gap_is_twelve(self) -> None:
        assert PageConfig().recording_gap_px == 12

    def test_round_trip(self) -> None:
        config = PageConfig(recording_gap_px=30)
        assert PageConfig.from_dict(config.to_dict()).recording_gap_px == 30

    def test_missing_key_falls_back_to_default(self) -> None:
        data = PageConfig().to_dict()
        del data["recording_gap_px"]
        assert PageConfig.from_dict(data).recording_gap_px == 12

    def test_negative_and_garbage_clamp(self) -> None:
        assert PageConfig(recording_gap_px=-5).recording_gap_px == 0
        assert PageConfig(recording_gap_px="nope").recording_gap_px == 12

    def test_wrapper_uses_configured_gap(self) -> None:
        assert self._wrapper_margins(self._html(30)) == ["30", "30"]

    def test_wrapper_uses_default_gap(self) -> None:
        assert self._wrapper_margins(self._html(12)) == ["12", "12"]

    def test_zero_gap_still_finds_wrappers(self) -> None:
        """A 0 px gap must not defeat the pagination wrapper inventory."""
        from bootleg_catalog.core.layout_pdf_exporter import _measure_layout

        page_config = PageConfig(recording_gap_px=0)
        html = self._html(0)
        measure = _measure_layout(html, page_config)
        assert measure is not None
        assert len(measure.wrappers) == 2

    def test_page_setup_spin_loads_and_saves(self, qt_app) -> None:
        from bootleg_catalog.ui.dialogs.layout_designer_dialog import (
            PageSetupDialog,
        )

        dlg = PageSetupDialog(PageConfig(recording_gap_px=40))
        assert dlg._recording_gap_spin.value() == 40

        dlg._recording_gap_spin.setValue(18)
        with patch.object(dlg, "accept"):
            dlg._on_accept()
        assert dlg.result_page_config.recording_gap_px == 18


class TestShowHeaderFontSize:
    """The show-header block size is configurable (default 12 pt)."""

    @staticmethod
    def _show_header_div(page_config: PageConfig) -> str:
        from bootleg_catalog.models.layout_model import HeaderConfig, TextSlot

        header = HeaderConfig(
            enabled=True, scope="all", center=TextSlot(text="CHROME"),
        )
        doc = _make_document(
            show_name="Alegria", header=header, page_config=page_config,
        )
        html = build_document_html(doc)
        return _enclosing_style(html, "Alegria")

    def test_default_size_is_twelve(self) -> None:
        style = self._show_header_div(PageConfig(body_font="Segoe UI"))
        assert "font-size:12pt;" in style

    def test_configured_size_reaches_markup(self) -> None:
        style = self._show_header_div(
            PageConfig(body_font="Segoe UI", show_header_font_size_pt=18)
        )
        assert "font-size:18pt;" in style
        assert "font-size:12pt;" not in style

    def test_fractional_size_formats_cleanly(self) -> None:
        style = self._show_header_div(
            PageConfig(body_font="Segoe UI", show_header_font_size_pt=13.5)
        )
        assert "font-size:13.5pt;" in style

    def test_family_still_body_and_bold(self) -> None:
        """Size is configurable; family stays body_font and bold."""
        style = self._show_header_div(
            PageConfig(
                body_font="Segoe UI",
                header_font="Segoe UI Black",
                show_header_font_size_pt=15,
            )
        )
        assert "font-family:&quot;Segoe UI&quot;" in style
        assert "Segoe UI Black" not in style
        assert "font-weight:bold" in style

    def test_chrome_header_size_is_untouched(self) -> None:
        """The chrome band's font size is not driven by this setting."""
        from bootleg_catalog.core.layout_pdf_exporter import (
            _CHROME_STANDARD_PT,
        )

        # The <head> block declares the chrome family on h1/h2/.header;
        # the show-header size lives only on the inner div, so a large
        # setting must not leak into the chrome rule.
        html = build_document_html(
            _make_document(
                page_config=PageConfig(
                    body_font="Segoe UI",
                    header_font="Segoe UI",
                    show_header_font_size_pt=24,
                ),
            )
        )
        assert "h1, h2, .header { font-family: 'Segoe UI'" in html
        # The chrome size constant is independent of the setting.
        assert _CHROME_STANDARD_PT != 24

    def test_page_setup_spin_loads_and_saves(self, qt_app) -> None:
        from bootleg_catalog.ui.dialogs.layout_designer_dialog import (
            PageSetupDialog,
        )

        dlg = PageSetupDialog(PageConfig(show_header_font_size_pt=17))
        assert dlg._show_header_size_spin.value() == 17
        assert dlg._show_header_size_spin.minimum() == 8
        assert dlg._show_header_size_spin.maximum() == 24

        dlg._show_header_size_spin.setValue(10)
        with patch.object(dlg, "accept"):
            dlg._on_accept()
        assert dlg.result_page_config.show_header_font_size_pt == 10

    def test_page_setup_spin_defaults_to_twelve(self, qt_app) -> None:
        from bootleg_catalog.ui.dialogs.layout_designer_dialog import (
            PageSetupDialog,
        )

        dlg = PageSetupDialog(PageConfig())
        assert dlg._show_header_size_spin.value() == 12


# ---------------------------------------------------------------------------
# Preview / PDF parity: header family and inter-recording gap
# ---------------------------------------------------------------------------

def _two_audio_recordings(page_config: PageConfig, **layout_overrides):
    """Resolve a 2-recording AUDIO document under *page_config*."""
    from bootleg_catalog.core.layout_resolver import LayoutResolver
    from bootleg_catalog.core.show_grouper import group_by_show
    from bootleg_catalog.models.layout_model import FieldType

    layout = _make_layout(
        audio_body=[
            LayoutLine(elements=[
                LayoutElement(
                    kind="field", content="Date", field_type=FieldType.ARCHIVAL,
                ),
            ]),
        ],
        **layout_overrides,
    )
    layout.page_config = page_config
    recs = [
        _make_recording(show="A", date="1994-10-", is_audio=True),
        _make_recording(show="A", date="1994-11-", is_audio=True),
    ]
    return LayoutResolver().resolve(layout, group_by_show(recs))


def _pdf_text_gap(doc, page_config: PageConfig) -> float:
    """Vertical px between the last text line of rec 0 and the first of rec 1."""
    from bootleg_catalog.core.layout_pdf_exporter import (
        _make_text_document,
        usable_height_px,
    )

    html = build_document_html(doc)
    tdoc = _make_text_document(
        html, page_config, float(usable_height_px(page_config))
    )
    doc_layout = tdoc.documentLayout()
    bodies: list[tuple[float, float]] = []
    block = tdoc.firstBlock()
    while block.isValid():
        if block.text().strip().startswith("1994-"):
            rect = doc_layout.blockBoundingRect(block)
            bodies.append((float(rect.top()), float(rect.bottom())))
        block = block.next()
    assert len(bodies) == 2, f"expected 2 body lines, got {bodies}"
    return bodies[1][0] - bodies[0][1]


def _preview_recording_gap(doc, qt_app) -> int:
    """Vertical px between the last body label of rec 0 and the first of rec 1."""
    from PySide6.QtWidgets import QComboBox, QFrame, QLabel

    from bootleg_catalog.ui.widgets.export_preview_widget import PreviewWidget

    widget = PreviewWidget()
    widget.show()
    widget.resize(900, 900)
    widget.findChild(QComboBox, "zoomComboBox").setCurrentText("100%")
    widget.set_document(doc)
    qt_app.processEvents()
    page = widget.findChild(QFrame, "previewPage")
    assert page is not None
    layout = page.layout()
    labels = [
        layout.itemAt(i).widget() for i in range(layout.count())
    ]
    body = [
        lb for lb in labels
        if isinstance(lb, QLabel) and "1994-1" in lb.text()
    ]
    assert len(body) == 2, [getattr(lb, "text", lambda: lb)() for lb in labels]
    first, second = body
    gap = second.geometry().y() - (
        first.geometry().y() + first.geometry().height()
    )
    widget.close()
    for _ in range(3):
        qt_app.processEvents()
    return gap


class TestPreviewPDFParity:
    """The Export Preview and the PDF must agree on the things users see."""

    def test_show_header_family_matches_pdf(self, qt_app) -> None:
        """The show-header block uses the BODY family in both views.

        The chrome ``header_font`` no longer drives the show-header
        block; both the PDF and the preview draw it with the resolved
        body family at 13 pt bold.
        """
        from PySide6.QtWidgets import QComboBox

        from bootleg_catalog.core.layout_pdf_exporter import _load_font
        from bootleg_catalog.ui.widgets.export_preview_widget import (
            PreviewWidget,
        )

        for body_font in ("Segoe UI", "Arial", "Helvetica"):
            page_config = PageConfig(
                body_font=body_font, header_font="Segoe UI Black"
            )
            # ``_make_document`` puts the show name in the header line, so
            # "Test Show" is a unique marker for the show-header block.
            doc = _make_document(show_name="Test Show", page_config=page_config)
            expected = _load_font(body_font)

            # PDF: the show-header div names the resolved BODY family,
            # never the chrome header face.
            html = build_document_html(doc)
            show_div = _enclosing_style(html, "Test Show")
            assert f"font-family:&quot;{expected}&quot;" in show_div
            assert "Segoe UI Black" not in show_div
            assert "font-weight:bold" in show_div
            assert "12pt" in show_div

            # Preview: the first flowed op is the header line; its QFont
            # family must be the SAME resolved body family.
            widget = PreviewWidget()
            widget.show()
            widget.resize(900, 900)
            widget.findChild(QComboBox, "zoomComboBox").setCurrentText("100%")
            widget.set_document(doc)
            qt_app.processEvents()
            header_op = widget._layouts[0].ops[0]
            assert header_op[0] == "line"
            assert header_op[2].family() == expected
            assert header_op[2].bold() is True
            widget.close()
            for _ in range(3):
                qt_app.processEvents()

    def test_chrome_header_family_matches_pdf(self, tmp_path: Path) -> None:
        """The page-chrome header band still draws with header_font."""
        from bootleg_catalog.models.layout_model import (
            HeaderConfig,
            TextSlot,
        )

        for header_font in ("Segoe UI Black", "Arial"):
            header = HeaderConfig(
                enabled=True, scope="all",
                center=TextSlot(text="Header Chrome"),
            )
            doc = _make_document(
                header=header,
                page_config=PageConfig(
                    body_font="Segoe UI", header_font=header_font,
                ),
            )
            result, _html, bands = _capture_chrome_ops(
                doc, tmp_path / f"chrome_{header_font.split()[0]}.pdf",
            )
            assert _assert_pdf_created(result) == 1
            text_op = next(op for op in bands[0]["ops"] if op.kind == "text")
            assert text_op.family == header_font

    def test_preview_gap_matches_pdf_with_block_background(self, qt_app) -> None:
        """A block-background document's preview gap equals the PDF gap.

        Regression guard for the preview/PDF spacing drift: the preview
        drew ``recording_gap_px`` plus its own layout spacing, while the
        PDF drew the wrapper margin plus its block spacing.  Both are now
        reconciled to the PDF's effective gap.
        """
        page_config = PageConfig(
            recording_gap_px=12, text_background_color="#EEEEEE"
        )
        doc = _two_audio_recordings(page_config)
        pdf_gap = _pdf_text_gap(doc, page_config)
        preview_gap = _preview_recording_gap(doc, qt_app)
        assert abs(preview_gap - pdf_gap) <= 2, (
            f"preview gap {preview_gap}px vs PDF gap {pdf_gap}px"
        )


# ---------------------------------------------------------------------------
# Cross-platform font resolution
# ---------------------------------------------------------------------------

class TestLoadFontPlatformGate:
    """Font FILE loading is Windows-only; families resolve via Qt elsewhere."""

    def test_non_windows_never_opens_a_font_file(self, tmp_path) -> None:
        """On macOS/Linux a configured .ttf path is NOT opened as a file."""
        from bootleg_catalog.core import layout_pdf_exporter

        font_file = tmp_path / "Custom.ttf"
        font_file.write_bytes(b"\x00\x00\x01\x00")  # not a real font
        with patch.object(layout_pdf_exporter.sys, "platform", "linux"), \
                patch.object(
                    layout_pdf_exporter,
                    "_ensure_gui_application",
                ) as ensure_gui:
            resolved = layout_pdf_exporter._load_font(str(font_file))
        # The path comes back unchanged and no GUI/font-database work ran.
        assert resolved == str(font_file)
        ensure_gui.assert_not_called()

    def test_non_windows_windows_font_path_is_not_touched(self) -> None:
        """A ``C:\\Windows\\Fonts`` setting is returned verbatim off Windows."""
        from bootleg_catalog.core import layout_pdf_exporter

        windows_path = r"C:\Windows\Fonts\segoeui.ttf"
        with patch.object(layout_pdf_exporter.sys, "platform", "darwin"):
            assert layout_pdf_exporter._load_font(windows_path) == windows_path

    def test_family_names_pass_through_everywhere(self) -> None:
        from bootleg_catalog.core import layout_pdf_exporter

        for platform in ("win32", "darwin", "linux"):
            with patch.object(
                layout_pdf_exporter.sys, "platform", platform
            ):
                assert layout_pdf_exporter._load_font("Segoe UI Black") == (
                    "Segoe UI Black"
                )

    def test_none_falls_back_to_helvetica(self) -> None:
        from bootleg_catalog.core.layout_pdf_exporter import _load_font

        assert _load_font(None) == "Helvetica"
        assert _load_font("") == "Helvetica"


# ---------------------------------------------------------------------------
# No hardcoded catalogue data in production logic
# ---------------------------------------------------------------------------

class TestShowNameIsDocumentDriven:
    """The exporter renders whatever show name the document carries.

    Guards against a hardcoded show constant leaking into production
    logic: two unrelated show names must both round-trip verbatim.
    """

    @pytest.mark.parametrize(
        "show_name",
        ["Zzyzx Test Show 9000", "Completely Different Act", "Ångström Live"],
    )
    def test_arbitrary_show_name_renders_verbatim(self, show_name: str) -> None:
        rec = _make_resolved_recording()
        section = ResolvedShowSection(
            show_name=show_name,
            header_lines=[
                ResolvedLine(elements=[ResolvedElement(text=show_name)])
            ],
            recordings=[rec],
        )
        doc = ResolvedExportDocument(
            layout=_make_layout(),
            show_sections=[section],
            separator=None,
        )
        assert show_name in build_document_html(doc)

def _chapter_export_doc(chapter_positions, n_records=60):
    """A multi-page document with a chapter mark before each given index."""
    import sys

    from bootleg_catalog.core.export_session import SessionMark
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
    from bootleg_catalog.core.field_resolver import ResolvedElement, ResolvedLine

    layout = LayoutModel(
        name="Chapters",
        page_config=PageConfig(),
        screenshot_config=ScreenshotConfig(enabled=False),
        show_header=[LayoutLine(elements=[LayoutElement(
            kind="field", content="Show", field_type=FieldType.ARCHIVAL)])],
        video_body=[LayoutLine(elements=[LayoutElement(
            kind="field", content="Duration", field_type=FieldType.TECHNICAL)])],
    )
    recs = [
        ResolvedRecording(
            recording=ExportRecording(
                source_path=f"/a{i}.mkv", show="A", duration=3600.0,
            ),
            lines=[ResolvedLine(elements=[ResolvedElement(text=f"Row {i}")])],
        )
        for i in range(n_records)
    ]
    section = ResolvedShowSection(
        show_name="A",
        header_lines=[ResolvedLine(elements=[ResolvedElement(text="A")])],
        recordings=recs,
    )
    marks = [
        SessionMark(kind="chapter", text=f"Chapter {i}", before_recording=pos)
        for i, pos in enumerate(chapter_positions)
    ]
    return ResolvedExportDocument(
        layout=layout,
        show_sections=[section],
        separator=None,
        marks=marks,
    )


class TestChapterMarkPDF:
    def test_chapter_block_uses_bigger_style(self) -> None:
        doc = _chapter_export_doc([0])
        html = build_document_html(doc)
        # Chapter block carries the chapter style (default 16 pt bold),
        # a divider would carry 14 pt.
        assert '<table width="100%" border="0" cellspacing="0" cellpadding="0"' \
               ' data-mark="chapter" style="' in html
        assert "font-size:16pt" in html

    def test_real_fitz_toc_matches_rendered_pages(self, tmp_path) -> None:
        """End-to-end: the written PDF's outline points at the real pages."""
        import fitz

        from bootleg_catalog.core.layout_pdf_exporter import (
            _chapter_toc_pages,
            build_document_html,
            export_layout_pdf,
            usable_height_px,
        )

        doc = _chapter_export_doc([0, 50])
        # Ground truth: the pages the layout engine computes for each
        # chapter against the exact markup the renderer lays out.
        html = build_document_html(doc)
        expected = _chapter_toc_pages(
            html, doc.layout.page_config,
            float(usable_height_px(doc.layout.page_config)),
        )
        assert [t for t, _ in expected] == ["Chapter 0", "Chapter 1"]

        out = tmp_path / "chapters.pdf"
        export_layout_pdf(doc, out)

        # The outline must survive a round-trip through the real file and
        # point at exactly those pages (level 1 = top-level bookmark).
        with fitz.open(str(out)) as pdf:
            toc = pdf.get_toc()
            assert toc == [[1, t, p] for t, p in expected], toc
            assert 1 <= toc[0][2] <= pdf.page_count
            assert 1 <= toc[1][2] <= pdf.page_count
            # The two chapters must land on different pages for this to be
            # a meaningful page-mapping check.
            assert toc[0][2] != toc[1][2]

    def test_set_toc_called_with_layout_pages(self, tmp_path, monkeypatch) -> None:
        from unittest.mock import MagicMock

        import bootleg_catalog.core.layout_pdf_exporter as exporter

        fake_pdf = MagicMock()
        fake_fitz = MagicMock()
        fake_fitz.open.return_value = fake_pdf
        monkeypatch.setitem(sys.modules, "fitz", fake_fitz)

        doc = _chapter_export_doc([0])
        out = tmp_path / "toc.pdf"
        exporter.export_layout_pdf(doc, out)

        assert fake_fitz.open.called
        fake_pdf.set_toc.assert_called_once()
        toc = fake_pdf.set_toc.call_args.args[0]
        assert toc[0][0] == 1
        assert toc[0][1] == "Chapter 0"
        assert toc[0][2] == 1
        fake_pdf.save.assert_called_once()
        fake_pdf.close.assert_called_once()

    def test_missing_fitz_still_exports_without_toc(
        self, tmp_path, monkeypatch,
    ) -> None:
        import bootleg_catalog.core.layout_pdf_exporter as exporter

        # ``None`` in sys.modules makes ``import fitz`` raise ImportError,
        # exactly like a machine without PyMuPDF installed.
        monkeypatch.setitem(sys.modules, "fitz", None)

        doc = _chapter_export_doc([0, 50])
        out = tmp_path / "nofitz.pdf"
        exporter.export_layout_pdf(doc, out)
        assert out.is_file() and out.stat().st_size > 0

    def test_divider_only_pdf_has_no_outline(self, tmp_path) -> None:
        import fitz

        from bootleg_catalog.core.export_session import SessionMark
        from bootleg_catalog.core.layout_pdf_exporter import export_layout_pdf

        doc = _chapter_export_doc([0])
        # Replace the chapter with a divider: no outline should be written.
        doc = ResolvedExportDocument(
            layout=doc.layout,
            show_sections=doc.show_sections,
            separator=None,
            marks=[SessionMark(kind="divider", text="Just a divider", before_recording=0)],
        )
        out = tmp_path / "divider.pdf"
        export_layout_pdf(doc, out)
        with fitz.open(str(out)) as pdf:
            assert pdf.get_toc() == []

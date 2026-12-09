"""Tests for the layout-based DOCX exporter (P4a/P4b)."""

from __future__ import annotations

from pathlib import Path

import pytest
from docx.oxml.ns import qn

from bootleg_catalog.core.field_resolver import ResolvedElement, ResolvedLine
from bootleg_catalog.core.layout_docx_exporter import (
    LayoutDOCXExportError,
    export_layout_docx,
)
from bootleg_catalog.models.export_recording import ExportRecording
from bootleg_catalog.models.layout_model import (
    ElementStyle,
    FooterConfig,
    HeaderConfig,
    LayoutElement,
    LayoutLine,
    LayoutModel,
    PageConfig,
    TextSlot,
)
from bootleg_catalog.models.resolved_export import (
    ResolvedExportDocument,
    ResolvedRecording,
    ResolvedShowSection,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_recording(
    source_path: str = "C:/media/concert.mkv",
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
    )
    defaults.update(overrides)
    return ExportRecording(**defaults)


def _make_layout(**overrides) -> LayoutModel:
    defaults = dict(
        name="Test Layout",
        show_header=[
            LayoutLine(elements=[
                LayoutElement(kind="field", content="Show"),
            ]),
        ],
        video_body=[
            LayoutLine(elements=[
                LayoutElement(kind="field", content="Duration"),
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


def _iter_paragraphs(container):
    """Yield every paragraph, including paragraphs inside (nested) tables."""
    for paragraph in container.paragraphs:
        yield paragraph
    for table in container.tables:
        for row in table.rows:
            for cell in row.cells:
                yield from _iter_paragraphs(cell)


def _all_paragraph_text(doc) -> list[str]:
    return [p.text for p in _iter_paragraphs(doc)]


def _header_text(doc) -> str:
    return "\n".join(p.text for p in doc.sections[0].header.paragraphs)


def _footer_text(doc) -> str:
    return "\n".join(p.text for p in doc.sections[0].footer.paragraphs)


def _make_small_jpeg(path: Path) -> Path:
    """Create a minimal valid JPEG file for testing."""
    from PIL import Image
    img = Image.new("RGB", (64, 48), color=(128, 64, 32))
    img.save(path, "JPEG")
    return path


def _make_com_segment_jpeg(path: Path) -> Path:
    """Create a JPEG whose first marker is a COM segment (no JFIF APP0).

    python-docx's own JPEG reader rejects this valid layout, so the
    exporter must fall back to a Pillow re-encode.
    """
    _make_small_jpeg(path)
    data = path.read_bytes()
    payload = b"Lavc62.29.101\x00"
    com = b"\xff\xfe" + (len(payload) + 2).to_bytes(2, "big") + payload
    path.write_bytes(data[:2] + com + data[2:])
    return path


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestLayoutDOCXExport:
    def test_empty_document(self, tmp_path: Path) -> None:
        """Empty document (no sections) creates a valid DOCX."""
        doc_model = ResolvedExportDocument(
            layout=_make_layout(),
            show_sections=[],
            separator=None,
        )
        out = tmp_path / "empty.docx"
        result = export_layout_docx(doc_model, out)
        assert result == out.resolve()
        assert out.exists()
        assert out.stat().st_size > 0
        import docx
        docx.Document(out)  # opens without error

    def test_one_show_one_recording(self, tmp_path: Path) -> None:
        """Body text is present in the generated document."""
        doc_model = _make_document()
        out = tmp_path / "one_show.docx"
        export_layout_docx(doc_model, out)
        import docx
        doc = docx.Document(out)
        texts = _all_paragraph_text(doc)
        assert "Test Show" in texts
        assert "2:00:00" in texts

    def test_header_and_footer_written(self, tmp_path: Path) -> None:
        """Header/footer slot text appears in the Word header/footer."""
        doc_model = _make_document(
            header=HeaderConfig(
                enabled=True,
                center=TextSlot(text="Confidential Header"),
            ),
            footer=FooterConfig(
                enabled=True,
                center=TextSlot(text="Page footer"),
            ),
        )
        out = tmp_path / "chrome.docx"
        export_layout_docx(doc_model, out)
        import docx
        doc = docx.Document(out)
        assert "Confidential Header" in _header_text(doc)
        assert "Page footer" in _footer_text(doc)

    def test_bold_italic_color_preserved(self, tmp_path: Path) -> None:
        """Bold/italic/color element styles become run formatting."""
        lines = [
            ResolvedLine(elements=[
                ResolvedElement(text="Bold Title", style=ElementStyle(bold=True)),
            ]),
            ResolvedLine(elements=[
                ResolvedElement(
                    text="Red Text",
                    style=ElementStyle(italic=True, color="#FF0000"),
                ),
            ]),
        ]
        rec = _make_resolved_recording(lines=lines)
        doc_model = _make_document(recordings=[rec])
        out = tmp_path / "styled.docx"
        export_layout_docx(doc_model, out)
        import docx
        doc = docx.Document(out)

        bold_run = None
        red_run = None
        for paragraph in _iter_paragraphs(doc):
            for run in paragraph.runs:
                if run.text == "Bold Title":
                    bold_run = run
                elif run.text == "Red Text":
                    red_run = run

        assert bold_run is not None and bold_run.bold is True
        assert red_run is not None and red_run.italic is True
        assert str(red_run.font.color.rgb) == "FF0000"

    def test_output_already_exists_raises(self, tmp_path: Path) -> None:
        """Existing destination raises LayoutDOCXExportError."""
        out = tmp_path / "exists.docx"
        out.write_bytes(b"placeholder")
        with pytest.raises(LayoutDOCXExportError):
            export_layout_docx(_make_document(), out)

    def test_output_path_is_absolute(self, tmp_path: Path) -> None:
        """Returned path is always absolute."""
        out = tmp_path / "abs.docx"
        result = export_layout_docx(_make_document(), out)
        assert result.is_absolute()

    # -- P4b: screenshots, backgrounds, keep-together ----------------------

    def test_images_embedded(self, tmp_path: Path) -> None:
        """Three screenshots produce three inline images."""
        images = [_make_small_jpeg(tmp_path / f"shot{i}.jpg") for i in range(3)]
        rec = _make_resolved_recording(source_path="C:/media/shots.mkv")
        doc_model = _make_document(recordings=[rec])
        mapping = {"C:/media/shots.mkv": [str(p) for p in images]}
        out = tmp_path / "images.docx"
        export_layout_docx(
            doc_model, out, screenshot_paths_by_recording=mapping,
        )
        import docx
        doc = docx.Document(out)
        assert len(doc.inline_shapes) == 3

    def test_com_segment_jpeg_still_embeds(self, tmp_path: Path) -> None:
        """A JPEG rejected by python-docx is re-encoded and embedded."""
        image = _make_com_segment_jpeg(tmp_path / "com.jpg")
        rec = _make_resolved_recording(source_path="C:/media/com.mkv")
        doc_model = _make_document(recordings=[rec])
        mapping = {"C:/media/com.mkv": [str(image)]}
        out = tmp_path / "com.docx"
        export_layout_docx(
            doc_model, out, screenshot_paths_by_recording=mapping,
        )
        import docx
        doc = docx.Document(out)
        assert len(doc.inline_shapes) == 1

    def test_image_table_3_columns(self, tmp_path: Path) -> None:
        """Five screenshots use ceil(5 / 3) = 2 rows of 3 columns."""
        images = [_make_small_jpeg(tmp_path / f"shot{i}.jpg") for i in range(5)]
        rec = _make_resolved_recording(source_path="C:/media/shots.mkv")
        doc_model = _make_document(recordings=[rec])
        mapping = {"C:/media/shots.mkv": [str(p) for p in images]}
        out = tmp_path / "grid.docx"
        export_layout_docx(
            doc_model, out, screenshot_paths_by_recording=mapping,
        )
        import docx
        doc = docx.Document(out)
        nested = doc.tables[0].cell(0, 0).tables[0]
        assert len(nested.rows) == 2
        assert len(nested.columns) == 3

    def test_gray_background_applied(self, tmp_path: Path) -> None:
        """text_background_color becomes a w:shd cell fill."""
        doc_model = _make_document(
            page_config=PageConfig(text_background_color="#f3f4f6"),
        )
        out = tmp_path / "grey.docx"
        export_layout_docx(doc_model, out)
        import docx
        doc = docx.Document(out)
        assert 'w:fill="f3f4f6"' in doc._element.xml

    def test_cant_split_on_recording(self, tmp_path: Path) -> None:
        """The outer recording table row carries w:cantSplit."""
        doc_model = _make_document()
        out = tmp_path / "split.docx"
        export_layout_docx(doc_model, out)
        import docx
        doc = docx.Document(out)
        row = doc.tables[0].rows[0]
        trPr = row._tr.trPr
        assert trPr is not None
        assert trPr.find(qn("w:cantSplit")) is not None

    def test_keep_with_next(self, tmp_path: Path) -> None:
        """All in-cell paragraphs but the last have keep_with_next set."""
        doc_model = _make_document()
        out = tmp_path / "keep.docx"
        export_layout_docx(doc_model, out)
        import docx
        doc = docx.Document(out)
        paragraphs = list(doc.tables[0].cell(0, 0).paragraphs)
        assert len(paragraphs) >= 2
        assert all(
            p.paragraph_format.keep_with_next is True
            for p in paragraphs[:-1]
        )

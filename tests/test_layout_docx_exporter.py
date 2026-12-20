"""Tests for the layout-based DOCX exporter (P4a/P4b)."""

from __future__ import annotations

import hashlib
import io
import zipfile
from pathlib import Path

import pytest
from docx.oxml.ns import qn
from docx.shared import Inches, Pt
from docx.text.paragraph import Paragraph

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
    LogoSlot,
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


def _screenshot_line(count: int) -> ResolvedLine:
    return ResolvedLine(elements=[
        ResolvedElement(text="", kind="screenshot", content=str(count)),
    ])


def _image_recording(
    count: int,
    source_path: str = "C:/media/shots.mkv",
) -> ResolvedRecording:
    """A recording whose layout asks for exactly *count* screenshots."""
    return _make_resolved_recording(
        source_path=source_path,
        lines=[
            ResolvedLine(elements=[ResolvedElement(text="2:00:00")]),
            _screenshot_line(count),
        ],
    )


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


def _recording_body_cell(table):
    """The body cell of a recording table (its last row)."""
    return table.cell(len(table.rows) - 1, 0)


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


def _make_small_png(path: Path) -> Path:
    """Create a small RGBA PNG (transparent-capable) for logo tests."""
    from PIL import Image
    img = Image.new("RGBA", (64, 48), color=(200, 160, 40, 255))
    img.save(path, "PNG")
    return path


def _make_transparent_logo(path: Path) -> Path:
    """Create a PNG whose border is fully transparent."""
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 48), color=(0, 0, 0, 0))
    ImageDraw.Draw(img).rectangle((12, 10, 52, 38), fill=(200, 160, 40, 255))
    img.save(path, "PNG")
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

    def test_header_text_center(self, tmp_path: Path) -> None:
        """A centre-only header is a simple centred paragraph."""
        doc_model = _make_document(
            header=HeaderConfig(
                enabled=True,
                center=TextSlot(text="center text"),
            ),
        )
        out = tmp_path / "header_center.docx"
        export_layout_docx(doc_model, out)
        import docx
        doc = docx.Document(out)
        header = doc.sections[0].header
        assert header.paragraphs[0].text == "center text"
        assert header.tables == []

    def test_header_three_slots(self, tmp_path: Path) -> None:
        """Left/centre/right text slots become a 1x3 header table."""
        doc_model = _make_document(
            header=HeaderConfig(
                enabled=True,
                left=TextSlot(text="Left"),
                center=TextSlot(text="Center"),
                right=TextSlot(text="Right"),
            ),
        )
        out = tmp_path / "header_three.docx"
        export_layout_docx(doc_model, out)
        import docx
        doc = docx.Document(out)
        header = doc.sections[0].header
        assert len(header.tables) == 1
        table = header.tables[0]
        assert len(table.rows) == 1
        assert len(table.columns) == 3
        assert [cell.text for cell in table.rows[0].cells] == [
            "Left", "Center", "Right",
        ]

    def test_header_background(self, tmp_path: Path) -> None:
        """A header background shades every table cell."""
        doc_model = _make_document(
            page_config=PageConfig(header_background_color="#aabbcc"),
            header=HeaderConfig(
                enabled=True,
                center=TextSlot(text="Band"),
            ),
        )
        out = tmp_path / "header_bg.docx"
        export_layout_docx(doc_model, out)
        import docx
        doc = docx.Document(out)
        header = doc.sections[0].header
        assert len(header.tables) == 1
        for cell in header.tables[0].rows[0].cells:
            shd = cell._tc.tcPr.find(qn("w:shd"))
            assert shd is not None
            assert shd.get(qn("w:fill")).lower() == "aabbcc"

    def test_header_table_centered(
        self, tmp_path: Path, monkeypatch,
    ) -> None:
        """A logo band is a centred 3-column table pinned at indent zero."""
        logo = _make_small_png(tmp_path / "logo.png")
        import bootleg_catalog.core.layout_docx_exporter as exporter
        monkeypatch.setattr(exporter, "resolve_logo_slot", lambda slot: logo)
        doc_model = _make_document(
            header=HeaderConfig(
                enabled=True,
                center=LogoSlot(width_mm=15, logo_file="logo.png"),
            ),
        )
        out = tmp_path / "header_centred.docx"
        export_layout_docx(doc_model, out)
        import docx
        from docx.enum.text import WD_ALIGN_PARAGRAPH
        doc = docx.Document(out)
        table = doc.sections[0].header.tables[0]
        tblPr = table._tbl.tblPr
        jc = tblPr.find(qn("w:jc"))
        assert jc is not None
        assert jc.get(qn("w:val")) == "center"
        ind = tblPr.find(qn("w:tblInd"))
        assert ind is not None
        assert ind.get(qn("w:w")) == "0"
        grid = table._tbl.find(qn("w:tblGrid"))
        widths = [
            int(gc.get(qn("w:w")))
            for gc in grid.findall(qn("w:gridCol"))
        ]
        assert len(widths) == 3
        assert max(widths) - min(widths) <= 1
        tblW = tblPr.find(qn("w:tblW"))
        assert tblW.get(qn("w:type")) == "dxa"
        assert abs(int(tblW.get(qn("w:w"))) - sum(widths)) <= 1
        cell_widths = [cell.width.twips for cell in table.rows[0].cells]
        assert max(cell_widths) - min(cell_widths) <= 1
        centre = table.rows[0].cells[1].paragraphs[0]
        assert centre.alignment == WD_ALIGN_PARAGRAPH.CENTER

    def test_header_logo(self, tmp_path: Path, monkeypatch) -> None:
        """A logo slot embeds an inline image at the configured width."""
        logo = _make_small_jpeg(tmp_path / "logo.jpg")
        import bootleg_catalog.core.layout_docx_exporter as exporter
        monkeypatch.setattr(exporter, "resolve_logo_slot", lambda slot: logo)
        doc_model = _make_document(
            header=HeaderConfig(
                enabled=True,
                center=LogoSlot(width_mm=15, logo_file="logo.jpg"),
            ),
        )
        out = tmp_path / "header_logo.docx"
        export_layout_docx(doc_model, out)
        import docx
        doc = docx.Document(out)
        header = doc.sections[0].header
        drawings = header._element.xpath(".//w:drawing")
        assert len(drawings) == 1
        extent = drawings[0].find(".//" + qn("wp:extent"))
        assert extent is not None
        expected_emu = (15 / 25.4) * 914400
        assert int(extent.get("cx")) == pytest.approx(expected_emu, abs=20000)

    def test_footer_text_center(self, tmp_path: Path) -> None:
        """A centre-only footer is a simple centred paragraph."""
        doc_model = _make_document(
            footer=FooterConfig(
                enabled=True,
                center=TextSlot(text="footer text"),
            ),
        )
        out = tmp_path / "footer_center.docx"
        export_layout_docx(doc_model, out)
        import docx
        doc = docx.Document(out)
        assert doc.sections[0].footer.paragraphs[0].text == "footer text"

    def test_missing_logo_skipped(self, tmp_path: Path) -> None:
        """A missing logo file is skipped without crashing."""
        doc_model = _make_document(
            header=HeaderConfig(
                enabled=True,
                center=LogoSlot(
                    width_mm=15,
                    logo_file="definitely-missing-logo-42.png",
                ),
            ),
        )
        out = tmp_path / "missing_logo.docx"
        export_layout_docx(doc_model, out)
        import docx
        doc = docx.Document(out)
        header = doc.sections[0].header
        assert len(header._element.xpath(".//w:drawing")) == 0

    def test_logo_not_reencoded(self, tmp_path: Path, monkeypatch) -> None:
        """A PNG logo is embedded verbatim, never re-encoded to JPEG."""
        logo = _make_small_png(tmp_path / "logo.png")
        original = logo.read_bytes()
        import bootleg_catalog.core.layout_docx_exporter as exporter
        monkeypatch.setattr(exporter, "resolve_logo_slot", lambda slot: logo)
        doc_model = _make_document(
            header=HeaderConfig(
                enabled=True,
                center=LogoSlot(width_mm=15, logo_file="logo.png"),
            ),
        )
        out = tmp_path / "logo_png.docx"
        export_layout_docx(doc_model, out)
        with zipfile.ZipFile(out) as archive:
            media = [
                name for name in archive.namelist()
                if name.startswith("word/media/")
            ]
            assert media
            suffixes = {Path(name).suffix.lower() for name in media}
            assert ".png" in suffixes
            assert ".jpeg" not in suffixes
            assert any(archive.read(name) == original for name in media)

    def test_header_band_has_padding(
        self, tmp_path: Path, monkeypatch,
    ) -> None:
        """Row height leaves at least 0.24 in around the tallest logo."""
        logo = _make_small_png(tmp_path / "logo.png")
        import bootleg_catalog.core.layout_docx_exporter as exporter
        monkeypatch.setattr(exporter, "resolve_logo_slot", lambda slot: logo)
        doc_model = _make_document(
            header=HeaderConfig(
                enabled=True,
                center=LogoSlot(width_mm=15, logo_file="logo.png"),
            ),
        )
        out = tmp_path / "band_padding.docx"
        export_layout_docx(doc_model, out)
        import docx
        doc = docx.Document(out)
        header = doc.sections[0].header
        extent = header._element.xpath(".//w:drawing")[0].find(
            ".//" + qn("wp:extent")
        )
        logo_height_in = int(extent.get("cy")) / 914400
        row = header.tables[0].rows[0]
        assert row.height.inches + 0.001 >= logo_height_in + 0.24

    def test_header_sits_below_page_top(self, tmp_path: Path) -> None:
        """Header distance leaves a 0.35 in gap from the page edge."""
        doc_model = _make_document(
            header=HeaderConfig(
                enabled=True,
                center=TextSlot(text="center text"),
            ),
        )
        out = tmp_path / "header_distance.docx"
        export_layout_docx(doc_model, out)
        import docx
        doc = docx.Document(out)
        section = doc.sections[0]
        assert section.header_distance == Inches(0.35)
        assert section.footer_distance == Inches(0.35)

    def test_body_does_not_overlap_header(
        self, tmp_path: Path, monkeypatch,
    ) -> None:
        """Top margin always clears the header band plus a body gap."""
        logo = _make_small_png(tmp_path / "logo.png")
        import bootleg_catalog.core.layout_docx_exporter as exporter
        monkeypatch.setattr(exporter, "resolve_logo_slot", lambda slot: logo)
        doc_model = _make_document(
            header=HeaderConfig(
                enabled=True,
                center=LogoSlot(width_mm=15, logo_file="logo.png"),
            ),
        )
        out = tmp_path / "header_margin.docx"
        export_layout_docx(doc_model, out)
        import docx
        doc = docx.Document(out)
        section = doc.sections[0]
        band_height = section.header.tables[0].rows[0].height
        assert section.top_margin >= (
            section.header_distance + band_height + Inches(0.15)
        )

    def test_scope_first_does_not_bump_margin(
        self, tmp_path: Path, monkeypatch,
    ) -> None:
        """scope='first' only reserves band + 0.1 in, not the full P4g formula."""
        logo = _make_small_png(tmp_path / "logo.png")
        import bootleg_catalog.core.layout_docx_exporter as exporter
        monkeypatch.setattr(exporter, "resolve_logo_slot", lambda slot: logo)
        doc_model = _make_document(
            page_config=PageConfig(margin_top_mm=0.79 * 25.4),
            header=HeaderConfig(
                enabled=True,
                scope="first",
                center=LogoSlot(width_mm=15.58, logo_file="logo.png"),
            ),
        )
        out = tmp_path / "scope_first.docx"
        export_layout_docx(doc_model, out)
        import docx
        doc = docx.Document(out)
        section = doc.sections[0]
        band = section.first_page_header.tables[0].rows[0].height
        assert section.top_margin == pytest.approx(
            band + Inches(0.1), abs=Inches(0.002),
        )
        assert section.top_margin.inches == pytest.approx(0.8, abs=0.02)
        assert section.header_distance == Inches(0.05)

    def test_scope_all_bumps_margin(
        self, tmp_path: Path, monkeypatch,
    ) -> None:
        """scope='all' keeps the 0.35 + band + 0.15 formula."""
        logo = _make_small_png(tmp_path / "logo.png")
        import bootleg_catalog.core.layout_docx_exporter as exporter
        monkeypatch.setattr(exporter, "resolve_logo_slot", lambda slot: logo)
        doc_model = _make_document(
            page_config=PageConfig(margin_top_mm=0.5 * 25.4),
            header=HeaderConfig(
                enabled=True,
                center=LogoSlot(width_mm=15.58, logo_file="logo.png"),
            ),
        )
        out = tmp_path / "scope_all.docx"
        export_layout_docx(doc_model, out)
        import docx
        doc = docx.Document(out)
        section = doc.sections[0]
        assert section.top_margin.inches == pytest.approx(1.2, abs=0.02)
        assert section.header_distance == Inches(0.35)

    def test_logo_alpha_preserved(
        self, tmp_path: Path, monkeypatch,
    ) -> None:
        """A transparent PNG keeps its alpha channel (no flattening)."""
        logo = _make_transparent_logo(tmp_path / "logo.png")
        import bootleg_catalog.core.layout_docx_exporter as exporter
        monkeypatch.setattr(exporter, "resolve_logo_slot", lambda slot: logo)
        doc_model = _make_document(
            page_config=PageConfig(header_background_color="#f3f4f6"),
            header=HeaderConfig(
                enabled=True,
                center=LogoSlot(width_mm=15, logo_file="logo.png"),
            ),
        )
        out = tmp_path / "logo_alpha.docx"
        export_layout_docx(doc_model, out)
        from PIL import Image
        with zipfile.ZipFile(out) as archive:
            data = next(
                archive.read(name)
                for name in archive.namelist()
                if name.startswith("word/media/")
                and Path(name).suffix.lower() == ".png"
            )
        with Image.open(io.BytesIO(data)) as embedded:
            assert embedded.mode == "RGBA"
            # Transparent padding was trimmed to the artwork.
            assert embedded.size == (41, 29)

    def test_logo_padding_trimmed(self, tmp_path: Path) -> None:
        """Transparent padding is cropped so the visible art is centred."""
        from PIL import Image, ImageDraw
        logo = tmp_path / "padded.png"
        img = Image.new("RGBA", (200, 100), (0, 0, 0, 0))
        ImageDraw.Draw(img).rectangle(
            (80, 20, 140, 80), fill=(175, 130, 46, 255),
        )
        img.save(logo, "PNG")
        import bootleg_catalog.core.layout_docx_exporter as exporter
        source, _foreground = exporter._prepare_band_logo(logo)
        with Image.open(source) as embedded:
            assert embedded.mode == "RGBA"
            assert embedded.size == (61, 61)

    def test_logo_bytes_verbatim_when_no_icc(
        self, tmp_path: Path, monkeypatch,
    ) -> None:
        """An already-trimmed PNG without an ICC profile keeps its bytes."""
        logo = _make_small_png(tmp_path / "logo.png")
        digest = hashlib.sha256(logo.read_bytes()).hexdigest()
        import bootleg_catalog.core.layout_docx_exporter as exporter
        monkeypatch.setattr(exporter, "resolve_logo_slot", lambda slot: logo)
        doc_model = _make_document(
            page_config=PageConfig(header_background_color="#f3f4f6"),
            header=HeaderConfig(
                enabled=True,
                center=LogoSlot(width_mm=15, logo_file="logo.png"),
            ),
        )
        out = tmp_path / "logo_verbatim.docx"
        export_layout_docx(doc_model, out)
        with zipfile.ZipFile(out) as archive:
            data = next(
                archive.read(name)
                for name in archive.namelist()
                if name.startswith("word/media/")
                and name.endswith(".png")
            )
        assert hashlib.sha256(data).hexdigest() == digest

    def test_logo_srgb_converted(self, tmp_path: Path, monkeypatch) -> None:
        """An embedded ICC profile never survives into the DOCX media."""
        from PIL import Image, ImageCms
        logo = tmp_path / "profile.png"
        profile = ImageCms.ImageCmsProfile(
            ImageCms.createProfile("sRGB")
        ).tobytes()
        Image.new("RGBA", (64, 48), (200, 160, 40, 255)).save(
            logo, "PNG", icc_profile=profile,
        )
        import bootleg_catalog.core.layout_docx_exporter as exporter
        monkeypatch.setattr(exporter, "resolve_logo_slot", lambda slot: logo)
        doc_model = _make_document(
            header=HeaderConfig(
                enabled=True,
                center=LogoSlot(width_mm=15, logo_file="profile.png"),
            ),
        )
        out = tmp_path / "logo_srgb.docx"
        export_layout_docx(doc_model, out)
        with zipfile.ZipFile(out) as archive:
            media = [
                name for name in archive.namelist()
                if name.startswith("word/media/")
            ]
            data = next(
                archive.read(name) for name in media
                if Path(name).suffix.lower() == ".png"
            )
        with Image.open(io.BytesIO(data)) as embedded:
            assert embedded.mode == "RGBA"
            icc = embedded.info.get("icc_profile")
            if icc is not None:
                name = ImageCms.getProfileName(
                    ImageCms.ImageCmsProfile(io.BytesIO(icc))
                )
                assert "srgb" in name.lower()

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
        """A [Screenshot:3] line produces three inline images."""
        images = [_make_small_jpeg(tmp_path / f"shot{i}.jpg") for i in range(3)]
        rec = _image_recording(3)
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
        rec = _image_recording(1, source_path="C:/media/com.mkv")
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
        rec = _image_recording(5)
        doc_model = _make_document(recordings=[rec])
        mapping = {"C:/media/shots.mkv": [str(p) for p in images]}
        out = tmp_path / "grid.docx"
        export_layout_docx(
            doc_model, out, screenshot_paths_by_recording=mapping,
        )
        import docx
        doc = docx.Document(out)
        nested = _recording_body_cell(doc.tables[0]).tables[0]
        assert len(nested.rows) == 2
        assert len(nested.columns) == 3

    def test_respects_layout_screenshot_n(self, tmp_path: Path) -> None:
        """[Screenshot:3] embeds 3 of the 5 on-disk screenshots."""
        images = [_make_small_jpeg(tmp_path / f"shot{i}.jpg") for i in range(5)]
        rec = _image_recording(3)
        doc_model = _make_document(recordings=[rec])
        mapping = {"C:/media/shots.mkv": [str(p) for p in images]}
        out = tmp_path / "n3.docx"
        export_layout_docx(
            doc_model, out, screenshot_paths_by_recording=mapping,
        )
        import docx
        doc = docx.Document(out)
        assert len(doc.inline_shapes) == 3
        nested = _recording_body_cell(doc.tables[0]).tables[0]
        assert len(nested.rows) == 1

    def test_no_screenshot_token_no_images(self, tmp_path: Path) -> None:
        """No [Screenshot:N] token means no images, even if files exist."""
        images = [_make_small_jpeg(tmp_path / f"shot{i}.jpg") for i in range(5)]
        rec = _make_resolved_recording(source_path="C:/media/shots.mkv")
        doc_model = _make_document(recordings=[rec])
        mapping = {"C:/media/shots.mkv": [str(p) for p in images]}
        out = tmp_path / "none.docx"
        export_layout_docx(
            doc_model, out, screenshot_paths_by_recording=mapping,
        )
        import docx
        doc = docx.Document(out)
        assert len(doc.inline_shapes) == 0
        assert _recording_body_cell(doc.tables[0]).tables == []

    def test_image_cells_have_zero_margins(self, tmp_path: Path) -> None:
        """The nested image table has zero cell margins on every side."""
        images = [_make_small_jpeg(tmp_path / f"shot{i}.jpg") for i in range(3)]
        rec = _image_recording(3)
        doc_model = _make_document(recordings=[rec])
        mapping = {"C:/media/shots.mkv": [str(p) for p in images]}
        out = tmp_path / "margins.docx"
        export_layout_docx(
            doc_model, out, screenshot_paths_by_recording=mapping,
        )
        import docx
        doc = docx.Document(out)
        nested = _recording_body_cell(doc.tables[0]).tables[0]
        cell_mar = nested._tbl.tblPr.find(qn("w:tblCellMar"))
        assert cell_mar is not None
        for edge in ("top", "left", "bottom", "right"):
            node = cell_mar.find(qn(f"w:{edge}"))
            assert node is not None
            assert node.get(qn("w:w")) == "0"

    def test_image_table_has_no_borders(self, tmp_path: Path) -> None:
        """The nested image table has every border set to nil."""
        images = [_make_small_jpeg(tmp_path / f"shot{i}.jpg") for i in range(3)]
        rec = _image_recording(3)
        doc_model = _make_document(recordings=[rec])
        mapping = {"C:/media/shots.mkv": [str(p) for p in images]}
        out = tmp_path / "borders.docx"
        export_layout_docx(
            doc_model, out, screenshot_paths_by_recording=mapping,
        )
        import docx
        doc = docx.Document(out)
        nested = _recording_body_cell(doc.tables[0]).tables[0]
        borders = nested._tbl.tblPr.find(qn("w:tblBorders"))
        assert borders is not None
        for edge in (
            "top", "left", "bottom", "right", "insideH", "insideV",
        ):
            node = borders.find(qn(f"w:{edge}"))
            assert node is not None
            assert node.get(qn("w:val")) == "nil"

    def test_image_table_no_gaps(self, tmp_path: Path) -> None:
        """The photo grid is gapless: no margins, borders, spacing or fillers."""
        images = [_make_small_jpeg(tmp_path / f"shot{i}.jpg") for i in range(3)]
        rec = _image_recording(3)
        doc_model = _make_document(recordings=[rec])
        mapping = {"C:/media/shots.mkv": [str(p) for p in images]}
        out = tmp_path / "nogaps.docx"
        export_layout_docx(
            doc_model, out, screenshot_paths_by_recording=mapping,
        )
        import docx
        doc = docx.Document(out)
        nested = _recording_body_cell(doc.tables[0]).tables[0]
        tblPr = nested._tbl.tblPr
        cell_mar = tblPr.find(qn("w:tblCellMar"))
        assert cell_mar is not None
        for edge in ("top", "left", "bottom", "right"):
            assert cell_mar.find(qn(f"w:{edge}")).get(qn("w:w")) == "0"
        borders = tblPr.find(qn("w:tblBorders"))
        assert borders is not None
        for edge in (
            "top", "left", "bottom", "right", "insideH", "insideV",
        ):
            assert borders.find(qn(f"w:{edge}")).get(qn("w:val")) == "nil"
        spacing = tblPr.find(qn("w:tblCellSpacing"))
        assert spacing is not None
        assert spacing.get(qn("w:w")) == "0"
        layout = tblPr.find(qn("w:tblLayout"))
        assert layout is not None
        assert layout.get(qn("w:type")) == "fixed"
        for row in nested.rows:
            for grid_cell in row.cells:
                paragraphs = grid_cell.paragraphs
                assert len(paragraphs) == 1
                assert paragraphs[0].text == ""
                assert paragraphs[0]._p.findall(
                    ".//" + qn("w:drawing"),
                )
                snap = paragraphs[0]._p.find(".//" + qn("w:snapToGrid"))
                assert snap is not None
                assert snap.get(qn("w:val")) == "0"

    def test_spacer_between_recordings(self, tmp_path: Path) -> None:
        """Exactly one 6 pt spacer paragraph sits between recordings."""
        rec1 = _make_resolved_recording(source_path="C:/media/a.mkv")
        rec2 = _make_resolved_recording(source_path="C:/media/b.mkv")
        doc_model = _make_document(recordings=[rec1, rec2])
        out = tmp_path / "spacer.docx"
        export_layout_docx(doc_model, out)
        import docx
        doc = docx.Document(out)
        body = list(doc.element.body)
        table_indexes = [
            i for i, child in enumerate(body) if child.tag == qn("w:tbl")
        ]
        assert len(table_indexes) == 2
        between = body[table_indexes[0] + 1:table_indexes[1]]
        assert len(between) == 1
        spacer = between[0]
        assert spacer.tag == qn("w:p")
        sizes = spacer.findall(".//" + qn("w:sz"))
        assert sizes
        assert all(node.get(qn("w:val")) == "36" for node in sizes)

    def test_spacer_is_18pt(self, tmp_path: Path) -> None:
        """The spacer paragraph is exactly 18 pt with no other spacing."""
        rec1 = _make_resolved_recording(source_path="C:/media/a.mkv")
        rec2 = _make_resolved_recording(source_path="C:/media/b.mkv")
        doc_model = _make_document(recordings=[rec1, rec2])
        out = tmp_path / "spacer18.docx"
        export_layout_docx(doc_model, out)
        import docx
        doc = docx.Document(out)
        body = list(doc.element.body)
        table_indexes = [
            i for i, child in enumerate(body) if child.tag == qn("w:tbl")
        ]
        spacer = Paragraph(body[table_indexes[0] + 1], doc)
        assert spacer.paragraph_format.line_spacing == Pt(18)
        assert spacer.paragraph_format.space_before == Pt(0)
        assert spacer.paragraph_format.space_after == Pt(0)

    def test_no_default_paragraph_spacing(self, tmp_path: Path) -> None:
        """Every paragraph in a recording block has zero before/after."""
        images = [_make_small_jpeg(tmp_path / f"shot{i}.jpg") for i in range(3)]
        rec = _image_recording(3)
        doc_model = _make_document(recordings=[rec])
        mapping = {"C:/media/shots.mkv": [str(p) for p in images]}
        out = tmp_path / "nospacing.docx"
        export_layout_docx(
            doc_model, out, screenshot_paths_by_recording=mapping,
        )
        import docx
        doc = docx.Document(out)
        cell = _recording_body_cell(doc.tables[0])
        paragraphs = list(cell.paragraphs)
        for grid in cell.tables:
            for row in grid.rows:
                for grid_cell in row.cells:
                    paragraphs.extend(grid_cell.paragraphs)
        assert paragraphs
        for paragraph in paragraphs:
            assert paragraph.paragraph_format.space_before == Pt(0)
            assert paragraph.paragraph_format.space_after == Pt(0)

    def test_images_inside_gray_block(self, tmp_path: Path) -> None:
        """Nested image cells carry the same fill as the parent block."""
        images = [_make_small_jpeg(tmp_path / f"shot{i}.jpg") for i in range(3)]
        rec = _image_recording(3)
        doc_model = _make_document(
            page_config=PageConfig(text_background_color="#f3f4f6"),
            recordings=[rec],
        )
        mapping = {"C:/media/shots.mkv": [str(p) for p in images]}
        out = tmp_path / "graygrid.docx"
        export_layout_docx(
            doc_model, out, screenshot_paths_by_recording=mapping,
        )
        import docx
        doc = docx.Document(out)
        cell = _recording_body_cell(doc.tables[0])
        parent_shd = cell._tc.tcPr.find(qn("w:shd"))
        assert parent_shd is not None
        parent_fill = parent_shd.get(qn("w:fill"))
        assert parent_fill == "f3f4f6"
        grids = cell.tables
        assert grids
        for grid in grids:
            for row in grid.rows:
                for grid_cell in row.cells:
                    shd = grid_cell._tc.tcPr.find(qn("w:shd"))
                    assert shd is not None
                    assert shd.get(qn("w:fill")) == parent_fill

    def test_no_spacer_after_last_recording(self, tmp_path: Path) -> None:
        """The last recording is followed by the show separator, no spacer."""
        rec1 = _make_resolved_recording(source_path="C:/media/a.mkv")
        rec2 = _make_resolved_recording(source_path="C:/media/b.mkv")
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
        doc_model = ResolvedExportDocument(
            layout=_make_layout(),
            show_sections=[section1, section2],
            separator="\u2500",
        )
        out = tmp_path / "last.docx"
        export_layout_docx(doc_model, out)
        import docx
        doc = docx.Document(out)
        body = list(doc.element.body)
        table_indexes = [
            i for i, child in enumerate(body) if child.tag == qn("w:tbl")
        ]
        assert len(table_indexes) == 2
        between = body[table_indexes[0] + 1:table_indexes[1]]
        assert len(between) == 1
        separator = between[0]
        assert separator.tag == qn("w:p")
        text = "".join(t.text or "" for t in separator.iter(qn("w:t")))
        assert text == ""
        bottom = separator.find(
            ".//" + qn("w:pBdr") + "/" + qn("w:bottom")
        )
        assert bottom is not None
        assert bottom.get(qn("w:val")) == "single"
        assert bottom.get(qn("w:sz")) == "6"
        assert bottom.get(qn("w:color")) == "999999"

    def test_separator_is_paragraph_border(self, tmp_path: Path) -> None:
        """The show separator is a thin grey paragraph bottom border."""
        rec1 = _make_resolved_recording(source_path="C:/media/a.mkv")
        rec2 = _make_resolved_recording(source_path="C:/media/b.mkv")
        section1 = ResolvedShowSection(
            show_name="Show 1",
            header_lines=[
                ResolvedLine(elements=[ResolvedElement(text="Show 1")]),
            ],
            recordings=[rec1],
        )
        section2 = ResolvedShowSection(
            show_name="Show 2",
            header_lines=[
                ResolvedLine(elements=[ResolvedElement(text="Show 2")]),
            ],
            recordings=[rec2],
        )
        doc_model = ResolvedExportDocument(
            layout=_make_layout(),
            show_sections=[section1, section2],
            separator="\u2500",
        )
        out = tmp_path / "sep_border.docx"
        export_layout_docx(doc_model, out)
        import docx
        doc = docx.Document(out)
        body = list(doc.element.body)
        table_indexes = [
            i for i, child in enumerate(body) if child.tag == qn("w:tbl")
        ]
        separator = body[table_indexes[0] + 1]
        assert separator.tag == qn("w:p")
        text = "".join(t.text or "" for t in separator.iter(qn("w:t")))
        assert text == ""
        bottom = separator.find(
            ".//" + qn("w:pBdr") + "/" + qn("w:bottom")
        )
        assert bottom is not None
        assert bottom.get(qn("w:val")) == "single"
        assert bottom.get(qn("w:sz")) == "6"
        assert bottom.get(qn("w:space")) == "1"
        assert bottom.get(qn("w:color")) == "999999"
        spacing = separator.find(".//" + qn("w:spacing"))
        assert spacing.get(qn("w:before")) == "120"
        assert spacing.get(qn("w:after")) == "120"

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

    def test_header_body_separate_rows(self, tmp_path: Path) -> None:
        """Show header, spacer and body are three distinct table rows."""
        doc_model = _make_document(
            page_config=PageConfig(
                show_header_background_color="#f3f4f6",
                text_background_color="#f3f4f6",
            ),
        )
        out = tmp_path / "split_rows.docx"
        export_layout_docx(doc_model, out)
        import docx
        doc = docx.Document(out)
        table = doc.tables[0]
        assert len(table.rows) == 3
        fills = []
        for row in table.rows:
            shd = row.cells[0]._tc.tcPr.find(qn("w:shd"))
            fills.append(None if shd is None else shd.get(qn("w:fill")))
        assert fills == ["f3f4f6", None, "f3f4f6"]
        assert table.rows[1].height.inches == pytest.approx(
            4.0 / 72.0, abs=0.01,
        )
        assert "Test Show" in table.rows[0].cells[0].text
        assert "2:00:00" in table.rows[2].cells[0].text

    def test_keep_with_next(self, tmp_path: Path) -> None:
        """All in-cell paragraphs but the last have keep_with_next set."""
        rec = _make_resolved_recording(lines=[
            ResolvedLine(elements=[ResolvedElement(text="line one")]),
            ResolvedLine(elements=[ResolvedElement(text="line two")]),
        ])
        doc_model = _make_document(recordings=[rec])
        out = tmp_path / "keep.docx"
        export_layout_docx(doc_model, out)
        import docx
        doc = docx.Document(out)
        paragraphs = list(_recording_body_cell(doc.tables[0]).paragraphs)
        assert len(paragraphs) >= 2
        assert all(
            p.paragraph_format.keep_with_next is True
            for p in paragraphs[:-1]
        )


def test_divider_mark_is_styled_paragraph_not_heading(tmp_path: Path) -> None:
    import docx
    from bootleg_catalog.models.resolved_export import ResolvedMark

    rec = _make_resolved_recording()
    doc_model = _make_document(recordings=[rec])
    doc_model.marks = [ResolvedMark("divider", "Intervalo", 0)]
    out = tmp_path / "divider.docx"
    export_layout_docx(doc_model, out)
    doc = docx.Document(out)
    matches = [p for p in doc.paragraphs if p.text == "Intervalo"]
    assert len(matches) == 1
    paragraph = matches[0]
    assert not paragraph.style.name.lower().startswith("heading")
    assert paragraph.runs[0].bold is True
    assert paragraph.runs[0].font.size == Pt(14)
    shd = paragraph._p.find(qn("w:pPr") + "/" + qn("w:shd"))
    assert shd is not None
    assert shd.get(qn("w:fill")).lower() == "cccccc"

def _chapter_doc(mark_kind, text, **style_kwargs):
    """A one-recording document carrying a single free-position mark."""
    from bootleg_catalog.core.export_session import SessionMark
    from bootleg_catalog.models.layout_model import (
        ElementStyle,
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
    from bootleg_catalog.models.export_recording import ExportRecording
    from bootleg_catalog.core.field_resolver import ResolvedElement, ResolvedLine

    layout = LayoutModel(
        name="Marks",
        page_config=PageConfig(),
        screenshot_config=ScreenshotConfig(enabled=False),
        show_header=[LayoutLine(elements=[LayoutElement(
            kind="field", content="Show", field_type=FieldType.ARCHIVAL)])],
        video_body=[LayoutLine(elements=[LayoutElement(
            kind="field", content="Duration", field_type=FieldType.TECHNICAL)])],
    )
    for attr, value in style_kwargs.items():
        setattr(layout, attr, ElementStyle(**value))
    rec = ResolvedRecording(
        recording=ExportRecording(source_path="/a.mkv", show="A", duration=3600.0),
        lines=[ResolvedLine(elements=[ResolvedElement(text="Row")])],
    )
    section = ResolvedShowSection(
        show_name="A",
        header_lines=[ResolvedLine(elements=[ResolvedElement(text="A")])],
        recordings=[rec],
    )
    return ResolvedExportDocument(
        layout=layout,
        show_sections=[section],
        separator=None,
        marks=[SessionMark(kind=mark_kind, text=text, before_recording=0)],
    )


class TestChapterMarkDOCX:
    def _paragraphs(self, doc, tmp_path):
        from docx import Document
        from bootleg_catalog.core.layout_docx_exporter import export_layout_docx

        out = tmp_path / "marks.docx"
        export_layout_docx(doc, out)
        return Document(str(out))

    def test_chapter_is_a_heading_1(self, tmp_path) -> None:
        document = self._paragraphs(
            _chapter_doc("chapter", "Act One"), tmp_path,
        )
        headings = [
            p for p in document.paragraphs
            if p.style.name.startswith("Heading") and p.text.strip()
        ]
        assert headings, [p.style.name for p in document.paragraphs]
        assert headings[0].text == "Act One"
        assert headings[0].style.name == "Heading 1"

    def test_divider_is_not_a_heading(self, tmp_path) -> None:
        document = self._paragraphs(
            _chapter_doc("divider", "A divider"), tmp_path,
        )
        assert not [
            p for p in document.paragraphs
            if p.style.name.startswith("Heading") and p.text.strip()
        ]
        assert any(p.text == "A divider" for p in document.paragraphs)

    def test_heading_sized_from_chapter_style(self, tmp_path) -> None:
        from docx.shared import Pt

        document = self._paragraphs(
            _chapter_doc(
                "chapter", "Big", chapter_header_style={"font_size": 22},
            ),
            tmp_path,
        )
        assert document.styles["Heading 1"].font.size == Pt(22)
        heading = next(
            p for p in document.paragraphs if p.style.name == "Heading 1"
        )
        assert heading.runs[0].font.size == Pt(22)

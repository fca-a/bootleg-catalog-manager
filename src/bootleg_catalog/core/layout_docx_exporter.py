"""Layout-based DOCX exporter.

Consumes a :class:`ResolvedExportDocument` and produces a Word ``.docx``
file with the document title, per-show headers, styled body paragraphs,
optional page header/footer text, embedded screenshots, and the same
grey background bands the PDF uses.

Screenshots are laid out in a nested 3-column table inside a per-recording
outer table.  The outer row and every nested row carry ``cantSplit`` and
every paragraph in the recording block (except the trailing empty one)
carries ``keep_with_next`` so Word keeps a recording together on one page.

Shows flow continuously: a separator paragraph is emitted between shows,
never a forced page break.

Public API
----------
- :func:`export_layout_docx` — the single entry point.
"""

from __future__ import annotations

import io
import math
import os
import re
import tempfile
from pathlib import Path

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor
from PIL import Image

from bootleg_catalog.models.resolved_export import ResolvedExportDocument


class LayoutDOCXExportError(Exception):
    """Raised when the layout DOCX export fails."""


_MM_PER_INCH = 25.4
_PX_PER_INCH = 96.0
_DEFAULT_FONT = "Segoe UI"
_BODY_FONT_SIZE_PT = 10
_SECTION_HEADER_SIZE_PT = 13
_FONT_FILE_SUFFIXES = {".ttf", ".otf", ".ttc"}
_HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_SCREENSHOT_COLUMNS = 3
# ~4 px top/bottom and ~8 px left/right at 96 DPI (1 px = 15 twips).
_CELL_MARGIN_VERTICAL_TWIPS = 60
_CELL_MARGIN_HORIZONTAL_TWIPS = 120
_SCREENSHOT_CELL_PADDING_IN = 0.08
_GAP_FONT_SIZE_PT = 4


# ---------------------------------------------------------------------------
# Validation / font helpers
# ---------------------------------------------------------------------------

def _validate_destination(path: Path) -> None:
    """Raise LayoutDOCXExportError if the destination already exists."""
    if path.exists():
        raise LayoutDOCXExportError(
            f"File already exists: {path}\n"
            "Delete it first or choose a different name."
        )


def _load_font(value: str | None) -> str:
    """Return a font family name usable by Word.

    A configured font is normally an installed family name; a path to a
    font file cannot be registered with python-docx, so its stem is used
    as a best-effort family.  ``None`` falls back to Segoe UI.
    """
    if not value:
        return _DEFAULT_FONT
    path = Path(value)
    if path.suffix.lower() in _FONT_FILE_SUFFIXES:
        return path.stem or _DEFAULT_FONT
    return value


def _slot_text(config) -> str:
    """Join the left/center/right text slots of a header/footer config.

    Returns an empty string when the config is absent or disabled.
    Logo slots (and missing text slots) are skipped in this phase.
    """
    if config is None or not getattr(config, "enabled", False):
        return ""
    parts: list[str] = []
    for slot in (config.left, config.center, config.right):
        text = getattr(slot, "text", "")
        if text:
            parts.append(text)
    return "   ".join(parts)


def _line_text(line) -> str:
    return "".join(elem.text for elem in line.elements)


def _section_header_text(section) -> str:
    """Join every show-header line's elements into one string."""
    lines = [text for text in (_line_text(line) for line in section.header_lines) if text]
    text = "\n".join(lines).strip()
    return text or section.show_name or ""


def _apply_run_style(run, style) -> None:
    if style is None:
        return
    if style.bold:
        run.bold = True
    if style.italic:
        run.italic = True
    if style.color and _HEX_RE.match(style.color):
        run.font.color.rgb = RGBColor.from_string(style.color.lstrip("#").upper())
    if style.font_size:
        run.font.size = Pt(style.font_size)


# ---------------------------------------------------------------------------
# Table / cell XML helpers
# ---------------------------------------------------------------------------

def _set_cell_shading(cell, hex_color: str) -> None:
    """Fill a table cell with *hex_color* (the only exposure python-docx has)."""
    tcPr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), hex_color.lstrip("#"))
    tcPr.append(shd)


def _set_row_cant_split(row) -> None:
    """Prevent Word from splitting this table row across pages."""
    trPr = row._tr.get_or_add_trPr()
    trPr.append(OxmlElement("w:cantSplit"))


def _set_cell_margins(
    cell,
    top: int = _CELL_MARGIN_VERTICAL_TWIPS,
    bottom: int = _CELL_MARGIN_VERTICAL_TWIPS,
    left: int = _CELL_MARGIN_HORIZONTAL_TWIPS,
    right: int = _CELL_MARGIN_HORIZONTAL_TWIPS,
) -> None:
    tcPr = cell._tc.get_or_add_tcPr()
    tcMar = OxmlElement("w:tcMar")
    for tag, value in (
        ("w:top", top),
        ("w:left", left),
        ("w:bottom", bottom),
        ("w:right", right),
    ):
        node = OxmlElement(tag)
        node.set(qn("w:w"), str(value))
        node.set(qn("w:type"), "dxa")
        tcMar.append(node)
    tcPr.append(tcMar)


def _set_table_no_borders(table) -> None:
    """Remove all table borders so only cell shading is visible."""
    tblPr = table._tbl.tblPr
    borders = OxmlElement("w:tblBorders")
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        node = OxmlElement(f"w:{edge}")
        node.set(qn("w:val"), "nil")
        borders.append(node)
    tblPr.append(borders)


# ---------------------------------------------------------------------------
# Screenshot table
# ---------------------------------------------------------------------------

def _add_image_table(cell, paths: list[str], usable_width_in: float) -> None:
    """Append a nested 3-column image grid to *cell*."""
    columns = _SCREENSHOT_COLUMNS
    rows = math.ceil(len(paths) / columns)
    table = cell.add_table(rows=rows, cols=columns)
    _set_table_no_borders(table)
    max_width_in = max(usable_width_in / columns - _SCREENSHOT_CELL_PADDING_IN, 0.1)

    for index, raw_path in enumerate(paths):
        row_idx, col_idx = divmod(index, columns)
        img_cell = table.cell(row_idx, col_idx)
        _set_cell_margins(img_cell, top=0, bottom=0, left=0, right=0)
        try:
            path = Path(raw_path)
            if not path.is_file():
                continue
            with Image.open(path) as image:
                pixel_width = image.size[0]
            width_in = min(pixel_width / _PX_PER_INCH, max_width_in)
            run = img_cell.paragraphs[0].add_run()
            try:
                run.add_picture(str(path), width=Inches(width_in))
            except Exception:
                # python-docx's JPEG reader rejects some otherwise valid
                # files (e.g. a COM segment before the JFIF APP0 marker).
                # Re-encode through Pillow so every readable screenshot
                # still embeds instead of being silently dropped.
                with Image.open(path) as image:
                    buffer = io.BytesIO()
                    image.convert("RGB").save(
                        buffer, format="JPEG", quality=95,
                    )
                buffer.seek(0)
                run.add_picture(buffer, width=Inches(width_in))
        except Exception:
            # A missing/unreadable screenshot is skipped, mirroring the
            # render layer's "stale reference is not an error" policy.
            continue

    for row in table.rows:
        _set_row_cant_split(row)


# ---------------------------------------------------------------------------
# Recording rendering
# ---------------------------------------------------------------------------

def _screenshot_paths(resolved_rec, screenshot_map: dict[str, list[str]]) -> list[str]:
    source_path = resolved_rec.recording.source_path
    if source_path in screenshot_map:
        return list(screenshot_map[source_path])
    return list(getattr(resolved_rec.recording, "screenshot_paths", []) or [])


def _add_recording(
    doc,
    section,
    resolved_rec,
    *,
    include_header: bool,
    page_config,
    screenshot_map: dict[str, list[str]],
    usable_width_in: float,
) -> None:
    """Render one recording as a single keep-together outer table."""
    table = doc.add_table(rows=1, cols=1)
    _set_table_no_borders(table)
    row = table.rows[0]
    _set_row_cant_split(row)
    cell = table.cell(0, 0)

    header_text = _section_header_text(section) if include_header else ""
    show_header_bg = getattr(page_config, "show_header_background_color", None)
    text_bg = getattr(page_config, "text_background_color", None)

    # One cell can carry one fill: the show-header colour wins when the
    # show header is rendered here, otherwise the body colour.
    fill = show_header_bg if (header_text and show_header_bg) else text_bg
    if fill:
        _set_cell_shading(cell, fill)
    _set_cell_margins(cell)

    first_used = False

    def add_paragraph():
        nonlocal first_used
        if not first_used:
            first_used = True
            return cell.paragraphs[0]
        return cell.add_paragraph()

    if header_text:
        for header_line in header_text.split("\n"):
            run = add_paragraph().add_run(header_line)
            run.bold = True
            run.font.size = Pt(_SECTION_HEADER_SIZE_PT)
        # Small gap between header and body.
        gap_run = add_paragraph().add_run("")
        gap_run.font.size = Pt(_GAP_FONT_SIZE_PT)

    for line in resolved_rec.lines:
        paragraph = add_paragraph()
        for elem in line.elements:
            if elem.kind == "screenshot":
                continue
            run = paragraph.add_run(elem.text)
            _apply_run_style(run, elem.style)

    paths = _screenshot_paths(resolved_rec, screenshot_map)
    if paths:
        _add_image_table(cell, paths, usable_width_in)
        # Word requires a paragraph after a table at the end of a cell;
        # this is the one paragraph excluded from keep_with_next.
        cell.add_paragraph()

    # Keep every paragraph but the trailing empty one with the next one.
    paragraphs = list(cell.paragraphs)
    for paragraph in paragraphs[:-1]:
        paragraph.paragraph_format.keep_with_next = True


def _add_header_only_table(doc, section, page_config) -> None:
    """Render a show header for a section that has no recordings."""
    table = doc.add_table(rows=1, cols=1)
    _set_table_no_borders(table)
    _set_row_cant_split(table.rows[0])
    cell = table.cell(0, 0)
    show_header_bg = getattr(page_config, "show_header_background_color", None)
    text_bg = getattr(page_config, "text_background_color", None)
    fill = show_header_bg or text_bg
    if fill:
        _set_cell_shading(cell, fill)
    _set_cell_margins(cell)

    header_text = _section_header_text(section)
    first_used = False

    def add_paragraph():
        nonlocal first_used
        if not first_used:
            first_used = True
            return cell.paragraphs[0]
        return cell.add_paragraph()

    for header_line in header_text.split("\n"):
        run = add_paragraph().add_run(header_line)
        run.bold = True
        run.font.size = Pt(_SECTION_HEADER_SIZE_PT)

    paragraphs = list(cell.paragraphs)
    for paragraph in paragraphs[:-1]:
        paragraph.paragraph_format.keep_with_next = True


# ---------------------------------------------------------------------------
# Main export function
# ---------------------------------------------------------------------------

def export_layout_docx(
    document: ResolvedExportDocument,
    output_path: str | Path,
    *,
    screenshot_paths_by_recording: dict[str, list[str]] | None = None,
) -> Path:
    """Generate a DOCX from a fully-resolved export document.

    Parameters
    ----------
    document:
        The resolved document (already resolved by LayoutResolver).
    output_path:
        Destination for the DOCX file.
    screenshot_paths_by_recording:
        Mapping of ``recording.source_path`` -> list of screenshot file
        paths.  When a recording is absent from the mapping, its
        ``recording.screenshot_paths`` fallback is used.

    Returns
    -------
    Path
        Absolute path of the created DOCX.

    Raises
    ------
    LayoutDOCXExportError
        If validation fails or generation errors.
    """
    output = Path(output_path)
    _validate_destination(output)

    layout = document.layout
    page_config = layout.page_config
    screenshot_map = screenshot_paths_by_recording or {}

    doc = Document()

    # --- Default body font ---
    normal = doc.styles["Normal"]
    normal.font.name = _load_font(page_config.body_font)
    normal.font.size = Pt(_BODY_FONT_SIZE_PT)

    # --- Page margins (mm -> inches) ---
    top, right, bottom, left = page_config.effective_margins_mm()
    for section in doc.sections:
        section.top_margin = Inches(top / _MM_PER_INCH)
        section.right_margin = Inches(right / _MM_PER_INCH)
        section.bottom_margin = Inches(bottom / _MM_PER_INCH)
        section.left_margin = Inches(left / _MM_PER_INCH)

    usable_width_in = max(
        (page_config.width_mm - left - right) / _MM_PER_INCH, 0.1,
    )

    # --- Page header / footer text ---
    header_text = _slot_text(getattr(layout, "header", None))
    footer_text = _slot_text(getattr(layout, "footer", None))
    for section in doc.sections:
        if header_text:
            section.header.paragraphs[0].text = header_text
        if footer_text:
            section.footer.paragraphs[0].text = footer_text

    # --- Show sections (continuous, no forced page breaks) ---
    for index, section in enumerate(document.show_sections):
        if index > 0 and document.separator:
            doc.add_paragraph(document.separator)

        if not section.recordings:
            _add_header_only_table(doc, section, page_config)
            continue

        for rec_index, resolved_rec in enumerate(section.recordings):
            _add_recording(
                doc,
                section,
                resolved_rec,
                include_header=(rec_index == 0),
                page_config=page_config,
                screenshot_map=screenshot_map,
                usable_width_in=usable_width_in,
            )

    # --- Save via temp file (atomic) ---
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        tmp_fd, tmp_path = tempfile.mkstemp(
            suffix=".docx", dir=str(output.parent),
        )
        try:
            os.close(tmp_fd)
            doc.save(tmp_path)
            Path(tmp_path).replace(output)
        except Exception:
            try:
                Path(tmp_path).unlink(missing_ok=True)
            except OSError:
                pass
            raise
    except LayoutDOCXExportError:
        raise
    except Exception as exc:
        raise LayoutDOCXExportError(
            f"Failed to generate DOCX: {exc}"
        ) from exc

    return output.resolve()

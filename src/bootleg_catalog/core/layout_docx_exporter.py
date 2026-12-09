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

from bootleg_catalog.core.layout_pdf_exporter import _split_screenshot_segments
from bootleg_catalog.models.resolved_export import ResolvedExportDocument


class LayoutDOCXExportError(Exception):
    """Raised when the layout DOCX export fails."""


_MM_PER_INCH = 25.4
_DEFAULT_FONT = "Segoe UI"
_BODY_FONT_SIZE_PT = 10
_SECTION_HEADER_SIZE_PT = 13
_FONT_FILE_SUFFIXES = {".ttf", ".otf", ".ttc"}
_HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_SCREENSHOT_COLUMNS = 3
# ~4 px top/bottom and ~8 px left/right at 96 DPI (1 px = 15 twips).
_CELL_MARGIN_VERTICAL_TWIPS = 60
_CELL_MARGIN_HORIZONTAL_TWIPS = 120
_GAP_FONT_SIZE_PT = 4
_JPEG_QUALITY = 85
_RECORDING_SPACER_PT = 18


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


def _insert_tblpr_child(tblPr, child, successors: tuple[str, ...]) -> None:
    """Insert a ``w:tblPr`` child in schema order.

    ``BaseOxmlElement.insert_element_before`` places *child* before the
    first sibling whose tag is listed in *successors*; falling back to an
    append keeps this working if the private helper disappears.
    """
    try:
        tblPr.insert_element_before(child, *successors)
    except (AttributeError, ValueError):
        tblPr.append(child)


def _set_table_no_borders(table) -> None:
    """Remove all table borders so only cell shading is visible."""
    tblPr = table._tbl.tblPr
    borders = OxmlElement("w:tblBorders")
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        node = OxmlElement(f"w:{edge}")
        node.set(qn("w:val"), "nil")
        borders.append(node)
    _insert_tblpr_child(
        tblPr,
        borders,
        ("w:shd", "w:tblLayout", "w:tblCellMar", "w:tblLook"),
    )


def _set_table_zero_cell_margins(table) -> None:
    """Set every table-level cell margin to zero (images touch)."""
    tblPr = table._tbl.tblPr
    cell_mar = OxmlElement("w:tblCellMar")
    for edge in ("top", "left", "bottom", "right"):
        node = OxmlElement(f"w:{edge}")
        node.set(qn("w:w"), "0")
        node.set(qn("w:type"), "dxa")
        cell_mar.append(node)
    _insert_tblpr_child(tblPr, cell_mar, ("w:tblLook",))


def _set_table_zero_spacing(table) -> None:
    """Zero the table's cell spacing and indent.

    Word has no per-table before/after margin for inline tables — the
    surrounding paragraph spacing controls that — but ``tblCellSpacing``
    and ``tblInd`` can still introduce visible offsets, so both are
    pinned to zero.
    """
    tblPr = table._tbl.tblPr

    cell_spacing = OxmlElement("w:tblCellSpacing")
    cell_spacing.set(qn("w:w"), "0")
    cell_spacing.set(qn("w:type"), "dxa")
    _insert_tblpr_child(
        tblPr,
        cell_spacing,
        (
            "w:tblInd", "w:tblBorders", "w:shd", "w:tblLayout",
            "w:tblCellMar", "w:tblLook",
        ),
    )

    indent = OxmlElement("w:tblInd")
    indent.set(qn("w:w"), "0")
    indent.set(qn("w:type"), "dxa")
    _insert_tblpr_child(
        tblPr,
        indent,
        (
            "w:tblBorders", "w:shd", "w:tblLayout", "w:tblCellMar",
            "w:tblLook",
        ),
    )


def _set_paragraph_mark_size(paragraph, size_pt: float) -> None:
    """Set the paragraph mark's font size (half-points in ``w:sz``)."""
    pPr = paragraph._p.get_or_add_pPr()
    rPr = pPr.find(qn("w:rPr"))
    if rPr is None:
        rPr = OxmlElement("w:rPr")
        pPr.append(rPr)
    for old in rPr.findall(qn("w:sz")):
        rPr.remove(old)
    sz = OxmlElement("w:sz")
    sz.set(qn("w:val"), str(round(size_pt * 2)))
    rPr.append(sz)


def _zero_paragraph_spacing(paragraph, *, line_spacing_pt: float | None = None) -> None:
    """Remove Word's default paragraph spacing.

    *line_spacing_pt* sets an exact line height; otherwise single
    spacing is used.
    """
    fmt = paragraph.paragraph_format
    fmt.space_before = Pt(0)
    fmt.space_after = Pt(0)
    if line_spacing_pt is None:
        fmt.line_spacing = 1.0
    else:
        fmt.line_spacing = Pt(line_spacing_pt)

    # The default template defines an 18 pt document grid; with
    # snap-to-grid left on Word rounds every line height up to the grid,
    # which silently reintroduces large gaps.  Opt out per paragraph.
    pPr = paragraph._p.get_or_add_pPr()
    if pPr.find(qn("w:snapToGrid")) is None:
        snap = OxmlElement("w:snapToGrid")
        snap.set(qn("w:val"), "0")
        pPr.insert_element_before(
            snap,
            "w:spacing", "w:ind", "w:contextualSpacing",
            "w:mirrorIndents", "w:suppressOverlap", "w:jc",
            "w:textDirection", "w:textAlignment", "w:textboxTightWrap",
            "w:outlineLvl", "w:divId", "w:cnfStyle", "w:rPr",
        )


# ---------------------------------------------------------------------------
# Screenshot table
# ---------------------------------------------------------------------------

def _add_image_table(
    cell,
    paths: list[str],
    usable_width_in: float,
    fill: str | None = None,
) -> None:
    """Append a nested 3-column image grid to *cell*.

    Images fill their cell edge-to-edge: the table has no borders, zero
    cell margins and fixed column widths of one third of the usable
    width.  Every image is re-encoded to JPEG first (smaller document,
    and it also rescues JPEGs python-docx cannot parse directly).  When
    *fill* is given, every grid cell carries the same shading as the
    parent block so the images sit visually inside the grey band.
    """
    columns = _SCREENSHOT_COLUMNS
    rows = math.ceil(len(paths) / columns)
    table = cell.add_table(rows=rows, cols=columns)
    # python-docx appends a required paragraph after the table; keep it
    # but collapse it to a 1 pt line so it adds no visible padding.
    if cell.paragraphs:
        trailing = cell.paragraphs[-1]
        _zero_paragraph_spacing(trailing, line_spacing_pt=1)
        trailing.add_run("").font.size = Pt(1)
        _set_paragraph_mark_size(trailing, 1)
    _set_table_no_borders(table)
    _set_table_zero_cell_margins(table)
    _set_table_zero_spacing(table)
    table.autofit = False

    column_width_in = usable_width_in / columns
    for column in table.columns:
        column.width = Inches(column_width_in)
    for table_cell in table._cells:
        table_cell.width = Inches(column_width_in)
        _set_cell_margins(table_cell, top=0, bottom=0, left=0, right=0)
        if fill:
            _set_cell_shading(table_cell, fill)
        for paragraph in table_cell.paragraphs:
            _zero_paragraph_spacing(paragraph)

    for index, raw_path in enumerate(paths):
        row_idx, col_idx = divmod(index, columns)
        img_cell = table.cell(row_idx, col_idx)
        try:
            path = Path(raw_path)
            if not path.is_file():
                continue
            with Image.open(path) as image:
                buffer = io.BytesIO()
                image.convert("RGB").save(
                    buffer, format="JPEG", quality=_JPEG_QUALITY,
                )
            buffer.seek(0)
            paragraph = img_cell.paragraphs[0]
            _zero_paragraph_spacing(paragraph)
            paragraph.add_run().add_picture(
                buffer, width=Inches(column_width_in),
            )
        except Exception:
            # A missing/unreadable screenshot is skipped, mirroring the
            # render layer's "stale reference is not an error" policy.
            continue

    for row in table.rows:
        _set_row_cant_split(row)


def _add_recording_spacer(doc) -> None:
    """Add an 18 pt spacer paragraph between two recording blocks."""
    paragraph = doc.add_paragraph()
    fmt = paragraph.paragraph_format
    fmt.space_before = Pt(0)
    fmt.space_after = Pt(0)
    fmt.line_spacing = Pt(_RECORDING_SPACER_PT)
    run = paragraph.add_run("")
    run.font.size = Pt(_RECORDING_SPACER_PT)

    # The paragraph mark itself must be the spacer size too, otherwise
    # the empty paragraph still occupies a full 10 pt line.
    _set_paragraph_mark_size(paragraph, _RECORDING_SPACER_PT)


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
    _set_table_zero_spacing(table)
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

    def add_paragraph(*, line_spacing_pt: float | None = None):
        nonlocal first_used
        if not first_used:
            first_used = True
            paragraph = cell.paragraphs[0]
        else:
            paragraph = cell.add_paragraph()
        _zero_paragraph_spacing(paragraph, line_spacing_pt=line_spacing_pt)
        return paragraph

    if header_text:
        for header_line in header_text.split("\n"):
            run = add_paragraph().add_run(header_line)
            run.bold = True
            run.font.size = Pt(_SECTION_HEADER_SIZE_PT)
        # Small gap between header and body.
        gap_paragraph = add_paragraph(line_spacing_pt=_GAP_FONT_SIZE_PT)
        gap_run = gap_paragraph.add_run("")
        gap_run.font.size = Pt(_GAP_FONT_SIZE_PT)
        _set_paragraph_mark_size(gap_paragraph, _GAP_FONT_SIZE_PT)

    paths = _screenshot_paths(resolved_rec, screenshot_map)
    cursor = 0
    pending_blanks = 0

    def flush_blank_lines() -> None:
        nonlocal pending_blanks
        for _ in range(pending_blanks):
            add_paragraph()
        pending_blanks = 0

    for line in resolved_rec.lines:
        segments = _split_screenshot_segments(line)
        if not segments:
            # Preserve blank layout lines, but hold them until we know
            # what follows (an image table must touch the text above).
            pending_blanks += 1
            continue
        for kind, payload in segments:
            if kind == "screenshot":
                # Drop blank lines directly before a screenshot grid so
                # the images sit flush against the body text.
                pending_blanks = 0
                try:
                    count = int(payload.content)
                except (TypeError, ValueError):
                    count = 0
                chunk = paths[cursor:cursor + count]
                cursor += count
                if chunk:
                    _add_image_table(
                        cell, chunk, usable_width_in, fill=fill,
                    )
                continue
            flush_blank_lines()
            paragraph = add_paragraph()
            for elem in payload.elements:
                run = paragraph.add_run(elem.text)
                _apply_run_style(run, elem.style)
    flush_blank_lines()

    # Keep every paragraph but the trailing empty one with the next one.
    paragraphs = list(cell.paragraphs)
    for paragraph in paragraphs[:-1]:
        paragraph.paragraph_format.keep_with_next = True


def _add_header_only_table(doc, section, page_config) -> None:
    """Render a show header for a section that has no recordings."""
    table = doc.add_table(rows=1, cols=1)
    _set_table_no_borders(table)
    _set_table_zero_spacing(table)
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
            paragraph = cell.paragraphs[0]
        else:
            paragraph = cell.add_paragraph()
        _zero_paragraph_spacing(paragraph)
        return paragraph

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
        ``recording.screenshot_paths`` fallback is used.  Only as many
        screenshots as the layout's ``[Screenshot:N]`` tokens request are
        embedded (consumed in order); extras on disk are ignored.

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
            separator = doc.add_paragraph(document.separator)
            _zero_paragraph_spacing(separator)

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
            # Gap between recordings (never after the last one: the
            # show separator paragraph follows).
            if rec_index < len(section.recordings) - 1:
                _add_recording_spacer(doc)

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

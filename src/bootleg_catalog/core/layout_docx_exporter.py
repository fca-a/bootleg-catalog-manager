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
import logging
import math
import os
import re
import tempfile
from pathlib import Path

from docx import Document
from docx.enum.table import WD_ALIGN_VERTICAL, WD_ROW_HEIGHT_RULE
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor
from PIL import Image, ImageCms

from bootleg_catalog.core.layout_pdf_exporter import (
    _split_screenshot_segments,
    resolve_logo_slot,
    resolve_text_slot,
)
from bootleg_catalog.models.layout_model import LogoSlot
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
# Unshaded spacer row between the show-header block and the body block.
_HEADER_BODY_GAP_PT = 4.0
# ~4 px top/bottom and ~8 px left/right at 96 DPI (1 px = 15 twips).
_CELL_MARGIN_VERTICAL_TWIPS = 60
_CELL_MARGIN_HORIZONTAL_TWIPS = 120
_GAP_FONT_SIZE_PT = 4
_JPEG_QUALITY = 85
_RECORDING_SPACER_PT = 18
_BAND_LOGO_PADDING_IN = 0.24
_BAND_TEXT_PADDING_IN = 0.28
_HEADER_FOOTER_DISTANCE_IN = 0.35
_BAND_BODY_GAP_IN = 0.15

logger = logging.getLogger(__name__)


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


def _reset_container(container):
    """Drop every block in a header/footer and return a fresh paragraph."""
    element = container._element
    for child in list(element):
        element.remove(child)
    return container.add_paragraph()


def _band_slots(band_config, recording) -> list[tuple | None]:
    """Resolve left/center/right slots to ``(kind, payload, slot)`` rows.

    Missing slots, empty text and unreadable logos become ``None`` so
    the renderer never draws them.  Text slots are resolved against
    *recording* when one is available (``{Field}`` markers).
    """
    resolved: list[tuple | None] = []
    for slot in (band_config.left, band_config.center, band_config.right):
        if slot is None:
            resolved.append(None)
            continue
        if isinstance(slot, LogoSlot):
            path = resolve_logo_slot(slot)
            resolved.append(("logo", path, slot) if path is not None else None)
            continue
        text = (
            resolve_text_slot(slot, recording)
            if recording is not None
            else slot.text
        )
        resolved.append(("text", text, slot) if text else None)
    return resolved


def _style_band_run(
    run,
    slot,
    *,
    default_font_pt: float,
    font_name: str,
    plain_footer: bool,
) -> float:
    """Apply slot typography to *run* and return its line height in inches."""
    run.font.name = font_name
    size_pt = 9.0 if plain_footer else float(
        getattr(slot, "font_size", default_font_pt) or default_font_pt
    )
    run.font.size = Pt(size_pt)
    run.bold = False if plain_footer else bool(getattr(slot, "bold", False))
    color = getattr(slot, "color", None)
    if color and _HEX_RE.match(str(color)):
        run.font.color.rgb = RGBColor.from_string(color.lstrip("#").upper())
    return size_pt / 72.0


def _average_foreground_luminance(img) -> float | None:
    """Mean luminance of opaque pixels (alpha >= 128), or ``None``."""
    rgba = img.convert("RGBA")
    rgba.thumbnail((128, 128))
    width, height = rgba.size
    total = 0.0
    count = 0
    for y in range(height):
        for x in range(width):
            red, green, blue, alpha = rgba.getpixel((x, y))
            if alpha >= 128:
                total += 0.299 * red + 0.587 * green + 0.114 * blue
                count += 1
    return total / count if count else None


def _hex_luminance(background: str | None) -> float | None:
    """Luminance of a ``#RRGGBB`` colour, or ``None`` if malformed."""
    hex_color = (background or "#FFFFFF").lstrip("#")
    try:
        red, green, blue = (
            int(hex_color[index:index + 2], 16) for index in (0, 2, 4)
        )
    except (TypeError, ValueError):
        return None
    return 0.299 * red + 0.587 * green + 0.114 * blue


def _visible_bbox(img):
    """Bounding box of visibly opaque pixels.

    A plain ``getbbox()`` also counts the near-invisible anti-aliasing
    halo (alpha 1-15) some exported PNGs carry, so the canvas is never
    trimmed and the artwork stays off-centre.  Thresholding the alpha
    channel at 16 trims only padding a viewer can actually see.
    """
    try:
        alpha = img.getchannel("A")
    except (ValueError, OSError):
        return img.getbbox()
    return alpha.point(lambda value: 255 if value >= 16 else 0).getbbox()


def _prepare_band_logo(path):
    """Return ``(picture_source, foreground_luminance)`` for a logo.

    Transparent padding is trimmed so the visible artwork — not the
    padded canvas — is centred in its slot.  PNGs carrying an ICC
    profile are converted to sRGB with the alpha channel preserved.
    When neither conversion nor trimming is needed the original bytes
    are embedded verbatim, and the alpha channel is always kept so Word
    composites the logo against the band exactly like Qt does.
    """
    if Path(path).suffix.lower() != ".png":
        return str(path), None
    try:
        with Image.open(path) as opened:
            opened.load()
            img = opened.copy()
            info = dict(opened.info)
    except Exception:
        return str(path), None

    if "transparency" in info and img.mode not in ("RGBA", "LA"):
        img = img.convert("RGBA")
    has_alpha = img.mode in ("RGBA", "LA")
    foreground = (
        _average_foreground_luminance(img) if has_alpha else None
    )
    modified = False
    icc_bytes = info.get("icc_profile")
    if icc_bytes:
        try:
            source_profile = ImageCms.ImageCmsProfile(io.BytesIO(icc_bytes))
            srgb_profile = ImageCms.createProfile("sRGB")
            img = ImageCms.profileToProfile(
                img,
                source_profile,
                srgb_profile,
                outputMode="RGBA" if has_alpha else "RGB",
            )
        except Exception:
            # Unsupported or mismatched profile: embed the original
            # untouched bytes.
            img = None
        if img is None:
            return str(path), foreground
        img.info.pop("icc_profile", None)
        has_alpha = img.mode in ("RGBA", "LA")
        modified = True

    bbox = _visible_bbox(img)
    if bbox is not None and bbox != (0, 0, *img.size):
        img = img.crop(bbox)
        modified = True

    if not modified:
        return str(path), foreground
    buffer = io.BytesIO()
    img.save(buffer, "PNG")
    buffer.seek(0)
    return buffer, foreground


def _render_band(
    container,
    band_config,
    default_font_pt: float,
    *,
    is_header: bool,
    page_config,
    recording=None,
    content_width_in: float = 6.5,
    font_name: str = _DEFAULT_FONT,
) -> float:
    """Render one header/footer band into *container*.

    A "simple" band (only centred text, no background, no logo) is a
    single centred paragraph.  Anything else becomes a full-width 1x3
    table with left/centre/right alignment, vertically centred cells,
    optional shading on every cell, and a row height tall enough for the
    tallest logo or text slot.
    """
    if band_config is None or not getattr(band_config, "enabled", False):
        return 0.0
    slots = _band_slots(band_config, recording)
    if not any(slots):
        return 0.0

    background = (
        page_config.header_background_color
        if is_header
        else page_config.footer_background_color
    )
    simple = (
        background is None
        and slots[0] is None
        and slots[2] is None
        and slots[1] is not None
        and slots[1][0] == "text"
    )
    plain_footer = not is_header

    if simple:
        paragraph = _reset_container(container)
        paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
        _zero_paragraph_spacing(paragraph)
        _kind, text, slot = slots[1]
        run = paragraph.add_run(text)
        return _style_band_run(
            run, slot, default_font_pt=default_font_pt,
            font_name=font_name, plain_footer=plain_footer,
        )

    # A table cannot be the first element of a Word header, and the
    # header must end with a paragraph.  Both padding paragraphs are
    # collapsed to a 1 pt exact line so they add no visible height.
    lead = _reset_container(container)
    _zero_paragraph_spacing(lead, line_spacing_pt=1)
    lead.add_run("").font.size = Pt(1)
    _set_paragraph_mark_size(lead, 1)

    occupied = [i for i, entry in enumerate(slots) if entry is not None]
    single_index = occupied[0] if len(occupied) == 1 else None
    has_logo = any(
        entry is not None and entry[0] == "logo" for entry in slots
    )
    # A logo always gets the middle of a three-column band so its centre
    # is the band centre.  A single text slot keeps the full width so
    # footer text never wraps inside a third-width cell.
    column_count = 1 if single_index is not None and not has_logo else 3

    table = container.add_table(
        rows=1, cols=column_count, width=Inches(max(content_width_in, 0.1)),
    )
    _set_table_no_borders(table)
    _set_table_zero_cell_margins(table)
    _set_table_zero_spacing(table)
    table.autofit = False

    tblPr = table._tbl.tblPr
    tblW = tblPr.find(qn("w:tblW"))
    if tblW is None:
        tblW = OxmlElement("w:tblW")
        _insert_tblpr_child(
            tblPr,
            tblW,
            (
                "w:jc", "w:tblCellSpacing", "w:tblInd", "w:tblBorders",
                "w:shd", "w:tblLayout", "w:tblCellMar", "w:tblLook",
            ),
        )
    tblW.set(qn("w:type"), "dxa")
    tblW.set(
        qn("w:w"),
        str(round(max(content_width_in, 0.1) * 1440)),
    )

    # Centre the band in the text column and pin the indent to zero so a
    # centred logo sits exactly on the page centre line.
    justify = OxmlElement("w:jc")
    justify.set(qn("w:val"), "center")
    _insert_tblpr_child(
        tblPr,
        justify,
        (
            "w:tblCellSpacing", "w:tblInd", "w:tblBorders", "w:shd",
            "w:tblLayout", "w:tblCellMar", "w:tblLook",
        ),
    )

    alignments = (
        WD_ALIGN_PARAGRAPH.LEFT,
        WD_ALIGN_PARAGRAPH.CENTER,
        WD_ALIGN_PARAGRAPH.RIGHT,
    )
    if column_count == 1:
        # One text slot: give it the whole band so long text never wraps
        # inside a third-width cell.
        column_width_in = max(content_width_in, 0.1)
        cells_to_fill = [(
            table.rows[0].cells[0], slots[single_index],
            alignments[single_index],
        )]
    else:
        # Three equal thirds; a lone logo occupies the centre cell.
        column_width_in = max(content_width_in, 0.1) / 3.0
        cells_to_fill = list(zip(table.rows[0].cells, slots, alignments))
    max_height_in = 0.2

    for cell, entry, alignment in cells_to_fill:
        cell.width = Inches(column_width_in)
        cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
        paragraph = cell.paragraphs[0]
        _zero_paragraph_spacing(paragraph)
        paragraph.alignment = alignment
        if background:
            _set_cell_shading(cell, background)
        if entry is None:
            continue
        kind, payload, slot = entry
        if kind == "text":
            run = paragraph.add_run(payload)
            max_height_in = max(
                max_height_in,
                _style_band_run(
                    run, slot, default_font_pt=default_font_pt,
                    font_name=font_name, plain_footer=plain_footer,
                ) + _BAND_TEXT_PADDING_IN,
            )
            continue
        logo_source, foreground = _prepare_band_logo(payload)
        if background and foreground is not None:
            band = _hex_luminance(background)
            if band is not None and abs(foreground - band) < 0.2 * 255:
                logger.warning(
                    "Logo '%s' has low contrast against the band color; "
                    "consider a darker logo variant.",
                    slot.logo_file or Path(payload).name,
                )
        try:
            shape = paragraph.add_run().add_picture(
                logo_source, width=Inches(slot.width_mm / _MM_PER_INCH),
            )
        except Exception:
            continue  # unreadable/missing logo: never crash the export
        max_height_in = max(
            max_height_in, shape.height.inches + _BAND_LOGO_PADDING_IN,
        )

    for cell in table.rows[0].cells:
        cell.width = Inches(column_width_in)
    for column in table.columns:
        column.width = Inches(column_width_in)
    row = table.rows[0]
    row.height = Inches(max_height_in)
    row.height_rule = WD_ROW_HEIGHT_RULE.AT_LEAST

    tail = container.add_paragraph()
    _zero_paragraph_spacing(tail, line_spacing_pt=1)
    tail.add_run("").font.size = Pt(1)
    _set_paragraph_mark_size(tail, 1)
    return max_height_in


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

    # Pin the grid to the exact usable width in twips; a percentage/auto
    # width lets Word redistribute columns and leaves gaps between photos.
    grid_width = table._tbl.tblPr.find(qn("w:tblW"))
    if grid_width is None:
        grid_width = OxmlElement("w:tblW")
        _insert_tblpr_child(
            table._tbl.tblPr,
            grid_width,
            (
                "w:jc", "w:tblCellSpacing", "w:tblInd", "w:tblBorders",
                "w:shd", "w:tblLayout", "w:tblCellMar", "w:tblLook",
            ),
        )
    grid_width.set(qn("w:type"), "dxa")
    grid_width.set(
        qn("w:w"), str(round(max(usable_width_in, 0.1) * 1440)),
    )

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


def _add_chapter_mark(doc, mark, layout) -> None:
    """Render a chapter mark as a real Word Heading 1.

    A Heading 1 paragraph is what makes the entry appear in Word's
    navigation pane and a generated table of contents.  It is drawn
    WITHOUT the grey background table a divider uses — headings carry
    their own document-level formatting.  The Heading 1 style's font size
    is aligned to ``chapter_header_style.font_size`` (default 16 pt); the
    style is sized once, on the first chapter, so later headings inherit
    it.  Bold follows the configured style.
    """
    style = getattr(layout, "chapter_header_style", None)
    font_size = 16
    bold = True
    if style is not None:
        if getattr(style, "font_size", None):
            font_size = style.font_size
        bold = bool(getattr(style, "bold", False))

    heading = doc.add_heading(mark.text, level=1)

    # Size the shared Heading 1 style once; every later chapter inherits
    # it.  A per-run size keeps this chapter correct even if the style
    # object is later replaced.
    if not getattr(doc, "_bcm_heading_sized", False):
        try:
            doc.styles["Heading 1"].font.size = Pt(font_size)
        except (KeyError, ValueError):
            pass
        doc._bcm_heading_sized = True
    for run in heading.runs:
        run.font.size = Pt(font_size)
        run.bold = bold
    _zero_paragraph_spacing(heading)
    heading.paragraph_format.space_before = Pt(6)
    heading.paragraph_format.space_after = Pt(6)


def _add_divider_mark(doc, mark, layout, page_config) -> None:
    """Render a divider/chapter mark as a styled (non-heading) paragraph.

    The paragraph carries Word shading for the full-width grey block and
    the run uses the divider style (default 14 pt bold).  It is a plain
    paragraph, never a Word heading, so it never enters the document
    outline/TOC.
    """
    style = getattr(layout, "divider_header_style", None)
    font_size = 14
    bold = True
    italic = False
    color: str | None = None
    if style is not None:
        if getattr(style, "font_size", None):
            font_size = style.font_size
        bold = bool(getattr(style, "bold", False))
        italic = bool(getattr(style, "italic", False))
        raw_color = getattr(style, "color", None)
        if isinstance(raw_color, str) and re.match(r"^#[0-9A-Fa-f]{6}$", raw_color):
            color = raw_color

    paragraph = doc.add_paragraph()
    _zero_paragraph_spacing(paragraph)
    paragraph.paragraph_format.space_before = Pt(6)
    paragraph.paragraph_format.space_after = Pt(6)
    paragraph.paragraph_format.keep_with_next = False

    fill = getattr(page_config, "show_header_background_color", None) or "#CCCCCC"
    pPr = paragraph._p.get_or_add_pPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), fill.lstrip("#"))
    try:
        pPr.insert_element_before(shd, "w:snapToGrid", "w:spacing", "w:ind")
    except (AttributeError, ValueError):
        pPr.append(shd)

    run = paragraph.add_run(mark.text)
    run.bold = bold
    run.italic = italic
    run.font.size = Pt(font_size)
    if color:
        run.font.color.rgb = RGBColor.from_string(color.lstrip("#"))
    return paragraph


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
    """Render one recording as a keep-together outer table.

    When the show header is rendered here it gets its own shaded row,
    followed by an unshaded spacer row and then the body row, so the
    header and body never merge into one grey block.
    """
    header_text = _section_header_text(section) if include_header else ""
    show_header_bg = getattr(page_config, "show_header_background_color", None)
    text_bg = getattr(page_config, "text_background_color", None)

    row_count = 3 if header_text else 1
    table = doc.add_table(rows=row_count, cols=1)
    _set_table_no_borders(table)
    _set_table_zero_spacing(table)
    for row in table.rows:
        _set_row_cant_split(row)

    if header_text:
        header_cell = table.cell(0, 0)
        if show_header_bg:
            _set_cell_shading(header_cell, show_header_bg)
        _set_cell_margins(header_cell)
        first_header = True
        for header_line in header_text.split("\n"):
            if first_header:
                paragraph = header_cell.paragraphs[0]
                first_header = False
            else:
                paragraph = header_cell.add_paragraph()
            _zero_paragraph_spacing(paragraph)
            paragraph.paragraph_format.keep_with_next = True
            run = paragraph.add_run(header_line)
            run.bold = True
            run.font.size = Pt(_SECTION_HEADER_SIZE_PT)

        # Unshaded spacer row: the white gap between the two grey blocks.
        spacer_row = table.rows[1]
        spacer_cell = table.cell(1, 0)
        _set_cell_margins(spacer_cell, top=0, bottom=0, left=0, right=0)
        spacer_paragraph = spacer_cell.paragraphs[0]
        _zero_paragraph_spacing(spacer_paragraph, line_spacing_pt=1)
        spacer_paragraph.add_run("").font.size = Pt(1)
        _set_paragraph_mark_size(spacer_paragraph, 1)
        spacer_row.height = Pt(_HEADER_BODY_GAP_PT)
        spacer_row.height_rule = WD_ROW_HEIGHT_RULE.EXACTLY

        cell = table.cell(2, 0)
        if text_bg:
            _set_cell_shading(cell, text_bg)
        _set_cell_margins(cell)
    else:
        cell = table.cell(0, 0)
        if text_bg:
            _set_cell_shading(cell, text_bg)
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
                        cell, chunk, usable_width_in, fill=text_bg,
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

    # --- Page header / footer bands ---
    header_config = getattr(layout, "header", None)
    footer_config = getattr(layout, "footer", None)
    first_recording = None
    for show_section in document.show_sections:
        if show_section.recordings:
            first_recording = show_section.recordings[0].recording
            break

    font_name = _load_font(page_config.body_font)
    primary_section = doc.sections[0]
    header_active = header_config is not None and header_config.enabled
    footer_active = footer_config is not None and footer_config.enabled

    header_band_in = 0.0
    footer_band_in = 0.0

    # Only the first section is rendered: later sections stay linked to
    # it, so every page shares the same band without duplicating parts.
    if header_active:
        if getattr(header_config, "scope", "all") == "first":
            primary_section.different_first_page_header_footer = True
            header_container = primary_section.first_page_header
        else:
            header_container = primary_section.header
        header_band_in = _render_band(
            header_container,
            header_config,
            _BODY_FONT_SIZE_PT,
            is_header=True,
            page_config=page_config,
            recording=first_recording,
            content_width_in=usable_width_in,
            font_name=font_name,
        )
    if footer_active:
        footer_targets = [primary_section.footer]
        if primary_section.different_first_page_header_footer:
            # Turning on "different first page" also blanks the first-page
            # footer, so mirror the footer there to keep it on every page.
            footer_targets.append(primary_section.first_page_footer)
        for footer_container in footer_targets:
            footer_band_in = max(
                footer_band_in,
                _render_band(
                    footer_container,
                    footer_config,
                    _BODY_FONT_SIZE_PT,
                    is_header=False,
                    page_config=page_config,
                    recording=first_recording,
                    content_width_in=usable_width_in,
                    font_name=font_name,
                ),
            )

    header_scope = (
        getattr(header_config, "scope", "all") if header_active else "all"
    )
    base_top = Inches(top / _MM_PER_INCH)
    base_bottom = Inches(bottom / _MM_PER_INCH)

    if header_active or footer_active:
        for section in doc.sections:
            if header_active:
                if header_scope == "first":
                    needed = Inches(header_band_in + 0.1)
                    if base_top >= needed:
                        section.top_margin = base_top
                        section.header_distance = base_top - needed
                    else:
                        section.top_margin = needed
                        section.header_distance = Inches(0.05)
                else:
                    section.header_distance = Inches(
                        _HEADER_FOOTER_DISTANCE_IN
                    )
                    needed = Inches(
                        _HEADER_FOOTER_DISTANCE_IN
                        + header_band_in + _BAND_BODY_GAP_IN
                    )
                    if needed > section.top_margin:
                        section.top_margin = needed
            else:
                section.header_distance = Inches(
                    _HEADER_FOOTER_DISTANCE_IN
                )

            if footer_active:
                needed = Inches(footer_band_in + 0.1)
                if base_bottom >= needed:
                    section.bottom_margin = base_bottom
                    section.footer_distance = base_bottom - needed
                else:
                    section.bottom_margin = needed
                    section.footer_distance = Inches(0.05)
            else:
                section.footer_distance = Inches(
                    _HEADER_FOOTER_DISTANCE_IN
                )

    # --- Show sections (continuous, no forced page breaks) ---
    marks_by_pos: dict[int, list] = {}
    for mark in document.marks:
        marks_by_pos.setdefault(mark.before_recording, []).append(mark)

    def emit_marks(position: int) -> None:
        for mark in marks_by_pos.pop(position, []):
            if getattr(mark, "kind", "divider") == "chapter":
                _add_chapter_mark(doc, mark, layout)
            else:
                _add_divider_mark(doc, mark, layout, page_config)

    next_recording_index = 0

    for index, section in enumerate(document.show_sections):
        if index > 0 and document.separator:
            # Thin grey rule between shows (the separator string itself is
            # no longer printed as a dash).
            separator = doc.add_paragraph()
            _zero_paragraph_spacing(separator)
            separator.paragraph_format.space_before = Pt(6)
            separator.paragraph_format.space_after = Pt(6)
            pPr = separator._p.get_or_add_pPr()
            pBdr = OxmlElement("w:pBdr")
            bottom = OxmlElement("w:bottom")
            bottom.set(qn("w:val"), "single")
            bottom.set(qn("w:sz"), "6")
            bottom.set(qn("w:space"), "1")
            bottom.set(qn("w:color"), "999999")
            pBdr.append(bottom)
            try:
                pPr.insert_element_before(
                    pBdr, "w:snapToGrid", "w:spacing", "w:ind",
                )
            except (AttributeError, ValueError):
                pPr.append(pBdr)

        # Marks at this show's first recording render before its header.
        emit_marks(next_recording_index)

        if not section.recordings:
            _add_header_only_table(doc, section, page_config)
            continue

        for rec_index, resolved_rec in enumerate(section.recordings):
            # Marks inside a show render between recordings.
            emit_marks(next_recording_index)
            _add_recording(
                doc,
                section,
                resolved_rec,
                include_header=(rec_index == 0),
                page_config=page_config,
                screenshot_map=screenshot_map,
                usable_width_in=usable_width_in,
            )
            next_recording_index += 1
            # Gap between recordings (never after the last one: the
            # show separator paragraph follows).
            if rec_index < len(section.recordings) - 1:
                _add_recording_spacer(doc)

    # Marks after the last recording, plus any position past the end.
    emit_marks(next_recording_index)
    for position in sorted(marks_by_pos):
        emit_marks(position)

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

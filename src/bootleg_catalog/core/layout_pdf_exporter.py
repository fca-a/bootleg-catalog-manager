"""Layout-based PDF export (Qt native writer).

Rendering uses Qt's own PDF backend — :class:`PySide6.QtGui.QPdfWriter`
driven by a :class:`PySide6.QtGui.QTextDocument` — fed HTML built from
a :class:`ResolvedExportDocument`, structurally mirroring the Export
Preview (bold 13 pt section titles, per-element spans,
screenshot runs).  Pagination, line wrapping and image embedding are
all handled by Qt, not by hand-calculated rectangles.

Because Qt ignores CSS ``width``/``max-width``, ``height: auto`` and
floats, the base layout is pinned from Python: the text column is
bounded by ``QTextDocument.setTextWidth(usable_width_px(...))``, every
screenshot is sized to exact integer ``width``/``height`` (real pixel
dimensions read via PIL, scaled to fit a share of that column) inside a
fixed-layout ``<table>``, and the configured families are declared in
the ``<head>`` style block (and loaded from file when the setting is a
font path).

Page chrome — the page/header/footer background fills and the
header/footer slot text — is NOT part of that HTML: a QTextDocument can
only emit a band once, in the flow, so :func:`export_layout_pdf` paints
chrome itself with a :class:`PySide6.QtGui.QPainter` loop, once per
page, before drawing that page's body slice on top with
``QTextDocument.drawContents``.  The writer carries ZERO page margins so
the painter works in plain page coordinates (0,0 = page top-left); the
PageConfig margins are applied by translating the body into the content
box — which is also what lets the chrome sit inside the margin area,
centred on each margin's midline like the Preview's bands.

The document is paginated against the PageConfig-derived box
(``setPageSize(usable_width_px, usable_height_px)``) so every page slice
has an exact height.  Because Qt 6's CSS has no ``page-break-inside``
support at all, recordings that would straddle a page break are found by
a measurement pass and moved whole with ``page-break-before: always``
(``_avoid_straddle_breaks``); the same pass moves an orphaned Show
Header onto the page with its first recording, since Qt also ignores
``page-break-after: avoid``.  Recording wrappers carry a bottom margin of
``PageConfig.recording_gap_px`` (default 12 px) and screenshot tables an
8 px top margin for the spacing between blocks (Qt honours longhand
``margin-*`` on tables).

Public entry point is :func:`export_layout_pdf`, whose signature is
unchanged.  Validation (latin-1 text, destination, screenshots) and the
header/footer slot resolution helpers are shared with the preview and
XLSX paths and are unchanged.
"""

from __future__ import annotations

import logging
import math
import os
import re
import sys
import tempfile
from html import escape
from html import unescape
from pathlib import Path
from typing import NamedTuple

from bootleg_catalog.core.field_resolver import FieldResolver, ResolvedLine
from bootleg_catalog.core.layout_text import parse_layout_lines
from bootleg_catalog.models.export_recording import ExportRecording
from bootleg_catalog.models.layout_model import (
    FooterConfig,
    HeaderConfig,
    LogoSlot,
    PageConfig,
    ScreenshotConfig,
    TextSlot,
)
from bootleg_catalog.models.resolved_export import ResolvedExportDocument
from bootleg_catalog.utils.paths import app_data_dir

_LOG = logging.getLogger(__name__)


class LayoutPDFExportError(Exception):
    """Raised when the layout PDF export fails."""


# ---------------------------------------------------------------------------
# Header / footer text resolution
# ---------------------------------------------------------------------------

def resolve_text_slot(slot: TextSlot, recording: ExportRecording) -> str:
    """Resolve ``{Field}``/``[Field]`` markers in ``slot.text``.

    Returns the plain string.  Missing fields resolve to an empty
    string (consistent with the rest of the resolver).

    Marker parsing is delegated to the canonical layout parser
    (:func:`bootleg_catalog.core.layout_text.parse_layout_lines`) and
    field lookup to :class:`FieldResolver` — no marker parsing is
    re-implemented here.  This helper lives in the PDF exporter; the
    preview render imports it from here.
    """
    resolver = FieldResolver()
    resolved_lines: list[str] = []
    for line in parse_layout_lines(slot.text):
        resolved, _errors = resolver.resolve_line(line, recording)
        resolved_lines.append("".join(elem.text for elem in resolved.elements))
    return "\n".join(resolved_lines)


def resolve_logo_slot(slot: LogoSlot) -> Path | None:
    """Return the absolute path to the logo image.

    ``None`` when ``slot.logo_file`` is unset, or when the file does not
    exist under ``app_data_dir()/layouts/``.  A stale reference is never
    an error and never raises — the render layer simply skips it, the
    same policy as missing referenced screenshots.
    """
    if not slot.logo_file:
        return None
    path = app_data_dir() / "layouts" / slot.logo_file
    if not path.is_file():
        return None
    return path


class _SlotDraw(NamedTuple):
    """A pre-resolved header/footer slot.

    The text has already had its markers replaced; ``font_size``,
    ``bold`` and ``color`` ride along so the drawing code never touches
    the model.  ``color`` is a "#RRGGBB" string or None (default
    black).
    """
    text: str
    font_size: int
    bold: bool
    color: str | None = None


class _LogoDraw(NamedTuple):
    """A pre-resolved header/footer logo slot.

    ``path`` is an absolute path that EXISTS on disk (resolution via
    :func:`resolve_logo_slot` already dropped missing files); the
    natural pixel size is read at draw time.  ``width_mm`` rides along
    so the drawing code never touches the model.
    """
    path: Path
    width_mm: float


_ResolvedSlot = _SlotDraw | _LogoDraw | None


def _resolve_slot_row(
    config: HeaderConfig | FooterConfig | None,
    recording: ExportRecording | None,
) -> tuple[_ResolvedSlot, _ResolvedSlot, _ResolvedSlot] | None:
    """Pre-resolve a header/footer config's three slots (left, center, right).

    Returns ``None`` when the config is absent, disabled, or there is
    no recording to resolve against (documents without recordings skip
    header/footer entirely).  Slots that are ``None`` — or whose text
    resolves to an empty string — stay ``None`` so nothing is drawn.
    A :class:`LogoSlot` resolves to :class:`_LogoDraw` only when its
    file exists (missing logos become ``None``: nothing drawn, and a
    row whose only slot was a missing logo stays invisible).
    """
    if config is None or not config.enabled or recording is None:
        return None
    resolved: list[_ResolvedSlot] = []
    for raw in (config.left, config.center, config.right):
        if raw is None:
            resolved.append(None)
            continue
        if isinstance(raw, LogoSlot):
            path = resolve_logo_slot(raw)
            resolved.append(
                _LogoDraw(path=path, width_mm=raw.width_mm)
                if path is not None
                else None
            )
            continue
        if not raw.text:
            resolved.append(None)
            continue
        text = resolve_text_slot(raw, recording)
        if not text:
            resolved.append(None)
            continue
        resolved.append(
            _SlotDraw(
                text=text,
                font_size=raw.font_size,
                bold=raw.bold,
                color=getattr(raw, "color", None),
            )
        )
    if not any(r is not None for r in resolved):
        return None
    return (resolved[0], resolved[1], resolved[2])


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def _validate_screenshots(
    screenshot_paths_by_recording: dict[str, list[str]],
) -> None:
    """Raise LayoutPDFExportError for missing or unreadable screenshots.

    Missing files are collected and reported together; an existing but
    corrupt image raises through :func:`_image_dimensions`, whose
    LayoutPDFExportError names the file ("not a valid image").
    """
    missing: list[str] = []
    existing: list[Path] = []
    for paths in screenshot_paths_by_recording.values():
        for p in paths:
            if not Path(p).is_file():
                missing.append(p)
            else:
                existing.append(Path(p))
    if missing:
        names = "\n".join(f"  {p}" for p in missing)
        raise LayoutPDFExportError(
            f"Screenshot file(s) not found ({len(missing)}):\n{names}"
        )
    for p in existing:
        _image_dimensions(p)


def _validate_destination(path: Path) -> None:
    """Raise LayoutPDFExportError if destination already exists."""
    if path.exists():
        raise LayoutPDFExportError(
            f"File already exists: {path}\n"
            "Delete it first or choose a different name."
        )


def _validate_text_encoding(
    document: ResolvedExportDocument,
    extra_texts: list[tuple[str, str]] | None = None,
) -> None:
    """Raise LayoutPDFExportError if any user text contains non-latin-1 chars.

    Even though Qt can render any Unicode the system font supports, the
    PDF exporter keeps the latin-1 policy for consistency with the XLSX
    path and to fail early rather than silently substitute glyphs.  Text
    outside this range would otherwise be silently replaced, which
    breaks consistency with Preview and XLSX.  Instead we fail early
    with a clear message showing up to 3 offending examples.

    *extra_texts* carries already-resolved header/footer slot strings
    (text, location) so page-chrome text obeys the same policy as the
    body.
    """
    _MAX_CODEPOINT = 0xFF
    examples: list[str] = []
    _MAX_EXAMPLES = 3

    def _check_text(text: str, location: str) -> None:
        nonlocal examples
        if len(examples) >= _MAX_EXAMPLES:
            return
        for ch in text:
            if ord(ch) > _MAX_CODEPOINT:
                snippet = text[:40]
                examples.append(f'  "{snippet}"  ({location})')
                break

    for text, location in extra_texts or []:
        _check_text(text, location)

    for section in document.show_sections:
        loc_show = f'show "{section.show_name}"'
        for line in section.header_lines:
            for elem in line.elements:
                _check_text(elem.text, f'{loc_show}, header')
        for resolved_rec in section.recordings:
            loc_rec = (
                f'{loc_show}, recording '
                f'"{Path(resolved_rec.recording.source_path).name}"'
            )
            for line in resolved_rec.lines:
                for elem in line.elements:
                    _check_text(elem.text, f'{loc_rec}')

    if examples:
        joined = "\n".join(examples)
        suffix = ""
        if len(examples) == _MAX_EXAMPLES:
            suffix = "\n  ...and possibly more."
        raise LayoutPDFExportError(
            "PDF export cannot render non-latin-1 characters. "
            "The following text could not be rendered:\n"
            f"{joined}{suffix}\n"
            "Consider simplifying the text or exporting to XLSX instead."
        )


def _image_dimensions(path: Path) -> tuple[int, int]:
    """Return (width, height) in pixels of an image file.

    Raises LayoutPDFExportError for unreadable/corrupt images — the
    exporter's contract is to never leak raw PIL errors to callers.
    """
    from PIL import Image

    try:
        with Image.open(path) as img:
            return img.size
    except Exception as exc:
        raise LayoutPDFExportError(
            f"Screenshot file is not a valid image: {path}\n{exc}"
        ) from exc


# ---------------------------------------------------------------------------
# Markup helpers
# ---------------------------------------------------------------------------

_HEX6_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")


def _valid_hex(value) -> str | None:
    """Return *value* when it is a "#RRGGBB" string, else None.

    Only the six-digit form is accepted — named colours and 3-digit
    hex are deliberately not parsed.  Shared policy with the preview
    widget (duplicated rather than imported so each module stays
    self-contained).
    """
    if isinstance(value, str) and _HEX6_RE.match(value) is not None:
        return value
    return None


# Invisible sentinels emitted into the HTML and rewritten into native
# QTextBlockFormat state after Qt parses the markup (see
# :func:`_apply_native_formatting`).  CSS backgrounds on full-width
# blocks and CSS page-break rules are unreliable in Qt 6, so the block
# background and the forced page break both go through the block format
# API instead.
_BG_START_PREFIX = "[[BG_START:"
_BG_END_MARKER = "[[BG_END]]"
_PAGE_BREAK_MARKER = "[[PAGE_BREAK]]"


def _bg_start_marker(hex_color: str) -> str:
    """Open marker for a native block-background range."""
    return f"{_BG_START_PREFIX}{hex_color}]]"


def _apply_global_bg(content: str, hex_color: str | None) -> str:
    """Wrap *content* in native-background sentinels.

    A block-level ``<div>`` (a fully highlighted line) keeps the marker
    INSIDE its opening tag: text placed before the div would be parsed
    as a separate block and receive the background instead of the line.
    """
    if not hex_color:
        return content
    start = _bg_start_marker(hex_color)
    if content.startswith("<div "):
        close = content.index(">") + 1
        tail = content[close:]
        if tail.endswith("</div>"):
            tail = tail[: -len("</div>")]
        return f"{content[:close]}{start}{tail}{_BG_END_MARKER}</div>"
    return f"{start}{content}{_BG_END_MARKER}"


def _split_screenshot_segments(line: ResolvedLine) -> list[tuple[str, object]]:
    """Split a resolved line into renderable segments.

    Returns ``("text", ResolvedLine)`` and ``("screenshot",
    ResolvedElement)`` items in order.  A line with no screenshot
    elements yields exactly one text segment.
    """
    segments: list[tuple[str, object]] = []
    text_elems = []
    for elem in line.elements:
        if elem.kind == "screenshot":
            if text_elems:
                segments.append(("text", ResolvedLine(elements=text_elems)))
                text_elems = []
            segments.append(("screenshot", elem))
        else:
            text_elems.append(elem)
    if text_elems:
        segments.append(("text", ResolvedLine(elements=text_elems)))
    return segments


def _dominant_style(line: ResolvedLine):
    """The last element's style on *line* (the preview's dominant style)."""
    last_style = None
    for elem in line.elements:
        if elem.style is not None:
            last_style = elem.style
    return last_style


def _full_line_highlight(line: ResolvedLine) -> str | None:
    """Shared highlight colour when EVERY element on *line* carries it.

    Returns the common ``highlight_color`` only when the line is
    non-empty, every element has a highlight, and they are all
    identical.  A line with mixed or absent highlights returns ``None``
    and renders element-by-element instead of as one solid block.
    """
    if not line.elements:
        return None
    colours: list[str] = []
    for elem in line.elements:
        hex_bg = None
        if elem.style is not None:
            hex_bg = _valid_hex(getattr(elem.style, "highlight_color", None))
        if hex_bg is None:
            return None
        colours.append(hex_bg)
    return colours[0] if len(set(colours)) == 1 else None


def _line_spans(line: ResolvedLine, *, highlight: bool = True) -> str:
    """Rich-text spans for *line* — bold, italic, foreground and highlight.

    When ANY element carries bold/italic/colour/highlight, each element
    is escaped and wrapped in its own tags; a line with no styled
    element is plain escaped text — where Qt's HTML parser would
    collapse whitespace, runs of 2+ spaces are pinned with ``&nbsp;`` so
    the literal spacing the preview's plain path shows survives into the
    PDF.

    Nesting order (innermost first) mirrors the preview: text,
    ``<b>``/``<i>``, foreground span, per-element highlight span.  A
    line whose elements ALL share the same highlight renders as ONE
    full-width block-level ``<div>`` instead of tight inline boxes —
    that div is returned as the line's complete markup, so the caller
    must not wrap it in a ``<p>``.
    """
    if highlight:
        full_bg = _full_line_highlight(line)
    else:
        full_bg = None
    styled = [
        e for e in line.elements
        if e.style is not None and (
            e.style.bold or e.style.italic
            or _valid_hex(getattr(e.style, "color", None))
            or (highlight and _valid_hex(getattr(e.style, "highlight_color", None)))
        )
    ]
    if not styled:
        plain = escape("".join(e.text for e in line.elements))
        return plain.replace("  ", " &nbsp;")
    parts: list[str] = []
    for elem in line.elements:
        frag = escape(elem.text)
        if elem.style is not None:
            if elem.style.bold:
                frag = f"<b>{frag}</b>"
            if elem.style.italic:
                frag = f"<i>{frag}</i>"
            fg = _valid_hex(getattr(elem.style, "color", None))
            if fg:
                frag = f'<span style="color:{fg};">{frag}</span>'
            if highlight and full_bg is None:
                bg = _valid_hex(getattr(elem.style, "highlight_color", None))
                if bg:
                    frag = (
                        f'<span style="display:inline-block; '
                        f'background-color:{bg}; padding: 4px 8px; '
                        f'margin: 2px 0;">{frag}</span>'
                    )
        parts.append(frag)
    joined = "".join(parts)
    if full_bg:
        return (
            f'<div style="background-color:{full_bg}; padding: 8px 12px;'
            f' margin: 4px 0; width: 100%; box-sizing: border-box;">'
            f"{joined}</div>"
        )
    return joined


def _body_line_html(
    line_html: str, hex_color: str | None, font_css: str,
) -> str:
    inner = f'<p style="margin:0; {font_css}">{line_html}</p>'
    if hex_color:
        return (
            f'<table width="100%" cellspacing="0" cellpadding="0" border="0" '
            f'style="background-color:{hex_color};">'
            f'<tr><td style="padding:4px 8px;">{inner}</td></tr></table>'
        )
    return inner


# Physical mapping at the 96 DPI the Preview and this exporter share.
_DPI = 96
_MM_PER_INCH = 25.4
_MM_TO_PX = _DPI / _MM_PER_INCH


def usable_width_px(page_config: PageConfig) -> int:
    """Text-column width in pixels: page width minus left/right margins.

    Qt honours ``QTextDocument.setTextWidth`` (not CSS ``width``), so this
    value is what actually bounds the rendered text and images to the
    page margins.  Converted at the exporter's 96 DPI.
    """
    mt, mr, mb, ml = page_config.effective_margins_mm()
    usable_mm = page_config.width_mm - ml - mr
    return int(usable_mm * _DPI / _MM_PER_INCH)


def usable_height_px(page_config: PageConfig) -> int:
    """Printable height in pixels: page height minus top/bottom margins.

    Paired with :func:`usable_width_px` this is the box the document is
    paginated against (``QTextDocument.setPageSize``).  A finite page
    size is what keeps ``QTextDocument.print()`` on its paginated path:
    the fallback path clones the document, injects its own 2 cm
    root-frame margins and prints a page number on every page — the
    huge double borders.
    """
    mt, mr, mb, ml = page_config.effective_margins_mm()
    usable_mm = page_config.height_mm - mt - mb
    return int(usable_mm * _DPI / _MM_PER_INCH)


_FONT_FILE_SUFFIXES = {".ttf", ".otf", ".ttc"}

# Name fragments that identify an inherently heavy face.  Requesting
# font-weight:bold on one of these makes Qt synthesise a second bold on
# an already-black face, which renders far heavier than intended.
_HEAVY_FONT_MARKERS = ("black", "heavy", "ultra", "extrabold", "extrab")


def _is_heavy_font(family: str | None) -> bool:
    """True when *family* is already a bold/heavy face.

    Matches by name fragment (``Segoe UI Black``, ``Arial Black``,
    ``Inter ExtraBold``) or by Qt reporting the resolved face as bold
    (a "Black" style is reported bold even though ``QFont.bold()`` is
    False).  Never raises: font queries need a GUI application.
    """
    if not family:
        return False
    lowered = family.lower()
    if any(marker in lowered for marker in _HEAVY_FONT_MARKERS):
        return True
    try:
        from PySide6.QtGui import QFont, QFontInfo

        return bool(QFontInfo(QFont(family)).bold())
    except Exception:  # pragma: no cover - defensive: no font database
        return False



def _load_font(value: str | None) -> str:
    """Return a Qt-usable font family, registering a font FILE if given.

    A configured font is normally an installed family name (it comes from
    a font combo box), which Qt matches directly.  When it is instead a
    path to a ``.ttf``/``.otf``/``.ttc`` file, the file is registered with
    the application font database and its real family name is returned so
    ``QFont``/CSS can reference it.  ``None`` falls back to Helvetica.

    Font-file loading is Windows-only.  Windows is where a user is likely
    to point the setting at a specific ``.ttf`` (e.g. a Segoe UI face
    under ``C:\\Windows\\Fonts``); on macOS/Linux the same setting is a
    plain family name that Qt already resolves through the system font
    database, so we skip the file read entirely.  Gating it here means a
    cross-platform config never attempts to open a ``C:\\Windows`` path
    (which would fail and, worse, could crash if the font database is not
    yet up) — the family name is simply returned unchanged.
    """
    if not value:
        return "Helvetica"
    if sys.platform == "win32":
        path = Path(value)
        if path.suffix.lower() in _FONT_FILE_SUFFIXES and path.is_file():
            # Registering a font requires a live QGuiApplication: adding it
            # before Qt's font database exists crashes the process.
            _ensure_gui_application()
            from PySide6.QtGui import QFontDatabase

            font_id = QFontDatabase.addApplicationFont(str(path))
            families = QFontDatabase.applicationFontFamilies(font_id)
            if families:
                return families[0]
    return value

# Preview visual constants (kept identical so the PDF matches).
_CHROME_TEXT_COLOR = "#374151"
_SCREENSHOT_PLACEHOLDER_COLOR = "#9CA3AF"
# Placeholder cell content for a missing screenshot (no size, no gap).
_PLACEHOLDER_HTML = (
    f'<span style="color:{_SCREENSHOT_PLACEHOLDER_COLOR};">no screenshot</span>'
)
_SCREENSHOT_GRID_COLUMNS = 3
_BODY_FONT_SIZE_PT = 10
# Default / fallback point size of the show-header block.  The live value
# comes from PageConfig.show_header_font_size_pt; this constant is only
# the fallback for a missing/invalid setting (e.g. a hand-edited layout).
_HEADER_FONT_SIZE_PT = 12
_HEADER_FONT_SIZE_MIN_PT = 8.0
_HEADER_FONT_SIZE_MAX_PT = 24.0


def _normalise_header_size_pt(value) -> float:
    """Clamp *value* into the supported show-header range (8–24 pt)."""
    try:
        size = float(value)
    except (TypeError, ValueError):
        return float(_HEADER_FONT_SIZE_PT)
    if size <= 0:
        return float(_HEADER_FONT_SIZE_PT)
    return min(_HEADER_FONT_SIZE_MAX_PT, max(_HEADER_FONT_SIZE_MIN_PT, size))


def _fmt_pt(size: float) -> str:
    """Format a point size for CSS: ``12`` not ``12.0``."""
    return str(int(size)) if float(size).is_integer() else f"{size:g}"
# Slack so a full row of inline images can never reach (and wrap at)
# the exact text-column edge: rows are sized to usable width minus this.
_ROW_SAFETY_PX = 10


def _esc(text: str) -> str:
    return escape(text)


def _screenshot_rows_html(
    elem,
    screenshot_paths: list[str],
    config: ScreenshotConfig,
    content_w_px: int,
) -> str:
    """HTML for one inline [Screenshot:N] block.

    Qt's rich-text engine does NOT honour CSS ``max-width``,
    ``height: auto`` or floats — an ``<img>`` given only a width renders
    at its natural (often huge) height and overlaps the surrounding
    text.  So the exact rendered size of every image is computed here in
    Python: the real pixel dimensions are read with PIL, then scaled by
    a single factor that fits the image inside BOTH an even share of the
    usable width (minus a safety margin, minus the configured spacing)
    and the configured ``max_height_px``.  Both ``width`` and ``height``
    are written as explicit integers, so Qt can never fall back to the
    natural size.

    Each row is wrapped in a strict borderless table
    (``width="100%" cellspacing="0" cellpadding="0" border="0"``) with
    one centred cell per image: inline flow wrapped the third image of
    a row onto a new line, while the table's fixed cell grid keeps the
    whole row on one line.  The cell width is an even percentage share
    of the row and ``_ROW_SAFETY_PX`` keeps the sized images small
    enough that cell padding can never push the row past the text
    column; ``spacing_px`` is subtracted from the share, so the gap
    between neighbours falls out of the centred cells themselves.
    """
    n = int(elem.content)
    if n <= 0:
        return ""
    paths = list(screenshot_paths)[:n]
    cells: list[str | None] = list(paths)
    cells.extend([""] * (n - len(cells)))  # "" marks a placeholder
    if not cells:
        return ""

    grid_cols = getattr(config, "photos_per_row", _SCREENSHOT_GRID_COLUMNS)
    cols = grid_cols if config.layout == "grid" else len(cells)
    cols = max(1, min(cols, len(cells)))
    # One image's slot: an even share of the usable width (minus the
    # wrap-safety margin, minus the configured spacing — spacing_px == 0
    # lets images touch), capped by the configured height.  A single
    # scale factor preserves aspect ratio so the exact integer
    # width/height below never distort.
    spacing = max(0, config.spacing_px)
    safe_usable_w = content_w_px - _ROW_SAFETY_PX
    max_col_w = (safe_usable_w / cols) - spacing
    max_h = max(1, config.max_height_px)

    def _img(path: str | None) -> tuple[str, int | None]:
        if not path:
            return _PLACEHOLDER_HTML, None
        try:
            orig_w, orig_h = _image_dimensions(Path(path))
        except Exception:
            return _PLACEHOLDER_HTML, None
        if orig_w <= 0 or orig_h <= 0:
            return _PLACEHOLDER_HTML, None
        scale = min(max_col_w / orig_w, max_h / orig_h)
        new_w = max(1, int(orig_w * scale))
        new_h = max(1, int(orig_h * scale))
        from PySide6.QtCore import QUrl
        url = QUrl.fromLocalFile(str(path)).toString()
        # Explicit width/height (integers, never "auto"); the row's
        # spacing comes from the centred cell share, not a margin.
        return (
            f'<img src="{url}" width="{new_w}" height="{new_h}">',
            new_w,
        )

    rows_html: list[str] = []
    for start in range(0, len(cells), cols):
        chunk = cells[start:start + cols]
        # Percentage width per cell: an even share that fills the row
        # (33% each for the default 3-up grid).  With spacing_px == 0
        # the cell is pinned to its image's exact pixel width so
        # neighbouring cells touch instead of inheriting a percentage
        # that leaves a sub-pixel gutter.
        pct = max(1, 100 // len(chunk))
        tds_parts: list[str] = []
        for p in chunk:
            img_html, img_w = _img(p)
            width_attr = (
                f"{img_w}" if spacing == 0 and img_w is not None else f"{pct}%"
            )
            tds_parts.append(
                f'<td width="{width_attr}" align="center">{img_html}</td>'
            )
        tds = "".join(tds_parts)
        rows_html.append(
            '<table width="100%" cellspacing="0" cellpadding="0" '
            'border="0" style="margin-top:8px;">'
            f"<tr>{tds}</tr></table>"
        )
    return "".join(rows_html)


def _mark_style(layout, kind: str):
    """Return the resolved (font_size, bold, italic, color) for a mark.

    ``kind="chapter"`` uses ``chapter_header_style`` (default 16 pt bold);
    every other kind uses ``divider_header_style`` (default 14 pt bold).
    """
    if kind == "chapter":
        style = getattr(layout, "chapter_header_style", None)
        font_size = 16
    else:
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
    return font_size, bold, italic, color


def _divider_block_html(
    mark,
    layout,
    body_font: str,
    header_bg: str | None,
) -> str:
    """Render a divider/chapter mark as a full-width shaded block."""
    font_size, bold, italic, color = _mark_style(
        layout, getattr(mark, "kind", "divider")
    )
    color = _valid_hex(color) or "#000000"
    fill = header_bg or "#CCCCCC"
    # The divider uses the resolved BODY family (same as the Preview's
    # divider QFont), never the header family, so both render identically.
    # A single font-weight declaration avoids double-bold inheritance.
    # Declare the font properties FIRST: _HEADER_MARKER is the prefix
    # ``<div style="margin:0; padding:0; `` and must only match real Show
    # Header divs, never the inner div of a divider block.
    css = (
        f"font-family:&quot;{_esc(body_font)}&quot;; "
        f"font-size:{font_size}pt; color:{color}; "
        f"font-weight:{'bold' if bold else 'normal'}; "
        f"font-style:{'italic' if italic else 'normal'}; "
        f"margin:0; padding:0; page-break-after:avoid;"
    )
    return (
        f"{_DIVIDER_MARKER}{fill}; page-break-inside:avoid; "
        f'margin:10px 0;">'
        f'<tr><td style="padding:4px 8px;">'
        f'<div style="{css}">{_DIVIDER_SENTINEL}{_esc(mark.text)}</div>'
        f"</td></tr></table>"
    )


def _chapter_block_html(
    mark,
    layout,
    body_font: str,
    header_bg: str | None,
) -> str:
    """Render a chapter mark as a full-width shaded block.

    Structurally identical to :func:`_divider_block_html` (same table +
    inner div, same sentinel) but sized with ``chapter_header_style``
    and tagged with :data:`_CHAPTER_MARKER_ATTR` so the outline pass can
    tell chapters from dividers without re-reading the model.
    """
    inner = _divider_block_html(mark, layout, body_font, header_bg)
    # Inject the distinguishing attribute into the opening <table> tag so
    # the outline pass can tell a chapter from a divider in the markup.
    return inner.replace(
        '<table width="100%" border="0" cellspacing="0" cellpadding="0" style="',
        '<table width="100%" border="0" cellspacing="0" cellpadding="0"'
        ' data-mark="chapter" style="',
        1,
    )


def build_document_html(
    document: ResolvedExportDocument,
    *,
    screenshot_paths_by_recording: dict[str, list[str]] | None = None,
) -> str:
    """Build the full-document HTML that both the Preview and PDF render.

    This is the single source of visual truth: it reproduces the target
    preview's output (bold 13 pt section titles, per-element spans,
    separators, screenshot rows) as inline-styled HTML.  Page chrome
    (header/footer bands and slot text) is NOT in this markup — a
    QTextDocument can only emit a band once in the flow, so
    :func:`export_layout_pdf` paints chrome per page with a QPainter.
    Body backgrounds, highlights and page colours stay out of the
    markup too: the page is white and the text black unless the painter
    fills the page background.

    Two invariants keep the render inside the page margins:

    * the ``<head>`` style block declares the configured families (Qt
      honours ``body``/``h2`` selectors), and the ``<body>`` element
      additionally pins the body family inline; and
    * the document carries NO explicit width — the exporter constrains
      the text column with ``QTextDocument.setTextWidth`` against the
      computed usable pixel width, which is what actually makes Qt wrap
      text and flow images inside the margins.
    """
    page_config: PageConfig = document.layout.page_config
    screenshot_config: ScreenshotConfig = document.layout.screenshot_config
    # Resolve configured families THROUGH _load_font: a font-file path
    # must become the registered family name Qt can actually match, and
    # a raw path inside CSS makes Qt drop the declaration entirely.
    body_font = _load_font(page_config.body_font)
    header_font = _load_font(page_config.header_font or page_config.body_font)
    body_bg = _valid_hex(page_config.text_background_color)
    header_bg = _valid_hex(page_config.show_header_background_color)
    content_w_px = usable_width_px(page_config)
    # Inter-recording gap: the wrapper's bottom margin in the PDF, and
    # the spacer between recordings in the Preview — one shared value.
    recording_gap_px = page_config.recording_gap_px

    body: list[str] = []

    marks_by_pos: dict[int, list] = {}
    for mark in document.marks:
        marks_by_pos.setdefault(mark.before_recording, []).append(mark)

    def emit_marks(position: int) -> None:
        for mark in marks_by_pos.pop(position, []):
            if getattr(mark, "kind", "divider") == "chapter":
                body.append(
                    _chapter_block_html(
                        mark, document.layout, body_font, header_bg
                    )
                )
            else:
                body.append(
                    _divider_block_html(
                        mark, document.layout, body_font, header_bg
                    )
                )

    next_recording_index = 0

    for section_idx, section in enumerate(document.show_sections):
        # Separator between sections.  ``document.separator`` acts as an
        # on/off flag only — the character content never reaches the
        # markup.  Multiplying a character (sep * 80) overflowed or
        # wrapped whenever the font changed, so the rule is now a plain
        # <hr> that always draws as one unbreakable line, like the
        # Preview's grey divider.
        if section_idx > 0 and document.separator:
            body.append(
                '<hr style="border: 0; border-top: 1px solid #999999; '
                'margin: 10px 0; page-break-inside: avoid;">'
            )

        # Marks pointing at this show's first recording render before the
        # show header (never splitting a show's grouping).
        emit_marks(next_recording_index)

        # Show header lines: the last one is the section title and is
        # forced bold at 13 pt (the preview builds its header fonts at
        # fallback_size=13 and setBold(True) on the last line).  A <div>
        # carries the weight explicitly so nothing in the <head> style
        # block or an inherited paragraph format can override it.
        # Plain white background, black text.  ``page-break-after:
        # avoid`` asks Qt to keep the header with the block after it —
        # Qt ignores the value, so the measurement pass below actually
        # enforces it (see _avoid_straddle_breaks).
        last_header_idx = len(section.header_lines) - 1
        # The show-header block uses the BODY font family (not the chrome
        # header face) at the configured ``show_header_font_size_pt``, so
        # it reads as regular bold content even when the user picked a
        # very heavy ``header_font`` for the page chrome band.  The
        # heavy-face guard runs on the BODY family: if that face is
        # already bold, adding font-weight:bold would double-embolden it.
        header_is_heavy = _is_heavy_font(body_font)
        header_size_pt = _normalise_header_size_pt(
            getattr(page_config, "show_header_font_size_pt", None)
        )
        for line_idx, line in enumerate(section.header_lines):
            spans = _line_spans(line, highlight=False)
            # Never double-bold: if the spans already carry <b>/font-weight,
            # the div must not add its own weight on top.
            spans_already_bold = "<b>" in spans or "font-weight" in spans
            bold_css = (
                "font-weight:bold;"
                if line_idx == last_header_idx
                and not header_is_heavy
                and not spans_already_bold
                else ""
            )
            div_html = (
                f'<div style="margin:0; padding:0; '
                f'page-break-after: avoid; '
                f'font-family:&quot;{_esc(body_font)}&quot;; '
                f'{bold_css}'
                f'font-size:{_fmt_pt(header_size_pt)}pt; color:#000000;">'
                f"{spans}</div>"
            )
            if header_bg:
                div_html = (
                    f'<table width="100%" cellspacing="0" cellpadding="0" '
                    f'border="0" style="background-color:{header_bg}; '
                    f'margin-bottom:4px;">'
                    f'<tr><td style="padding:4px 8px;">{div_html}</td></tr>'
                    f'</table>'
                )
            body.append(div_html)

        for resolved_rec in section.recordings:
            # Marks inside a show render between recordings.
            emit_marks(next_recording_index)
            next_recording_index += 1
            screenshot_paths = (screenshot_paths_by_recording or {}).get(
                resolved_rec.recording.source_path
            ) or resolved_rec.recording.screenshot_paths
            body_font_css = (
                f'font-family:&quot;{_esc(body_font)}&quot;; '
                f'font-size:{_BODY_FONT_SIZE_PT}pt; color:#000000;'
            )
            rec_body: list[str] = []
            for line in resolved_rec.lines:
                segments = _split_screenshot_segments(line)
                if len(segments) == 1 and segments[0][0] == "text":
                    rec_body.append(
                        _body_line_html(
                            _line_spans(segments[0][1]),
                            body_bg,
                            body_font_css,
                        )
                    )
                    continue
                for kind, payload in segments:
                    if kind == "text":
                        rec_body.append(
                            _body_line_html(
                                _line_spans(payload),
                                body_bg,
                                body_font_css,
                            )
                        )
                    else:
                        html = _screenshot_rows_html(
                            payload, screenshot_paths, screenshot_config,
                            content_w_px,
                        )
                        if html:
                            rec_body.append(html)
            if rec_body:
                # Fix 3: the WHOLE recording (text lines + screenshot
                # rows) rides in one avoid-break table.  Qt ignores
                # page-break-inside: avoid on <div>/<p> — it only
                # honours it on <table> — so a recording can no longer
                # be split across a page break.  (A recording taller
                # than one page is still split by Qt; avoid only moves
                # whole recordings.)  The bottom margin is the gap
                # between consecutive recordings, driven by
                # PageConfig.recording_gap_px (Qt honours longhand
                # margin-* on tables).  The Preview uses the same value
                # so both views agree.
                # border/cellspacing/cellpadding="0": Qt's table
                # defaults (cellSpacing=2) inset the cell 2 px right
                # and down, which misaligned body text and screenshots
                # against the header/footer margins — the same
                # zero-spacing attrs the screenshot rows already use.
                body.append(_avoid_marker(recording_gap_px) + "<tr><td>")
                body.extend(rec_body)
                body.append("</td></tr></table>")

    # Marks after the last recording, plus any position past the end.
    emit_marks(next_recording_index)
    for position in sorted(marks_by_pos):
        emit_marks(position)

    return (
        "<html><head><style>"
        f"body {{ font-family: '{body_font}', sans-serif; "
        f"font-size: {_BODY_FONT_SIZE_PT}pt; color: #000000; }}"
        f"h1, h2, .header {{ font-family: '{header_font}', sans-serif; }}"
        "</style></head>"
        f'<body style="margin:0; padding:0; '
        f'font-family:&quot;{_esc(body_font)}&quot;; '
        f'font-size:{_BODY_FONT_SIZE_PT}pt; color:#000000;">'
        f'{"".join(body)}'
        "</body></html>"
    )


# ---------------------------------------------------------------------------
# Document construction (shared by render and measurement)
# ---------------------------------------------------------------------------

def _break_sentinel_format():
    """Char format for the zero-width page-break sentinel (1pt text).

    The sentinel block must collapse to (almost) nothing, otherwise it
    can push a wrapper that fits onto the next page.  Qt derives a
    block's minimum line height from its run fonts, and macOS rounds
    that up aggressively, so the run is pinned to 1pt as well as the
    block's fixed line height.
    """
    from PySide6.QtGui import QTextCharFormat

    fmt = QTextCharFormat()
    fmt.setFontPointSize(1)
    return fmt


def _apply_native_formatting(doc, *, keep_markers: bool = False) -> None:
    """Turn marker sentinels into native ``QTextBlockFormat`` state.

    CSS block backgrounds and CSS page-break rules are unreliable in
    Qt 6 (padding/margins are ignored on full-width blocks and the
    page-break properties parse but are not enforced).  ``build_document_html``
    therefore emits invisible text markers, and this pass rewrites them
    after Qt has parsed the HTML:

    * ``[[BG_START:#RRGGBB]]`` … ``[[BG_END]]`` — every block in the
      range gets a background colour plus left/right padding margins
      (10 px) and top/bottom breathing room (4 px).
    * ``[[PAGE_BREAK]]`` — the block gets
      ``PageBreak_AlwaysBefore``, so Qt starts it on a fresh page.

    The marker text is deleted afterwards so it can never render.
    """
    from PySide6.QtGui import QColor, QTextBlockFormat, QTextCursor

    # --- Block backgrounds -------------------------------------------------
    while True:
        start = doc.find(_BG_START_PREFIX)
        if start.isNull():
            break
        block = start.block()
        text = block.text()
        offset = start.selectionStart() - block.position()
        close = text.find("]]", offset + len(_BG_START_PREFIX))
        if close == -1:
            # Malformed/split marker: drop it rather than loop forever.
            start.removeSelectedText()
            continue
        hex_color = text[offset + len(_BG_START_PREFIX):close]
        start.setPosition(block.position() + offset)
        start.setPosition(
            block.position() + close + 2,
            QTextCursor.MoveMode.KeepAnchor,
        )
        end = doc.find(_BG_END_MARKER, start.selectionEnd())
        if end.isNull():
            start.removeSelectedText()
            continue
        last_position = end.block().position()
        color = QColor(hex_color)
        walk = start.block()
        while walk.isValid():
            # Work from a COPY of the block's existing format: alignment,
            # indentation, list state and the page-break policy must all
            # survive.  Building a fresh QTextBlockFormat here would reset
            # centred/right-aligned text to left.
            fmt = walk.blockFormat()
            if color.isValid():
                fmt.setBackground(color)
            QTextCursor(walk).setBlockFormat(fmt)
            if walk.position() >= last_position:
                break
            following = walk.next()
            if not following.isValid() or following.position() <= walk.position():
                break
            walk = following
        # Remove the END marker first, then the START marker; both edits
        # only delete inline text, so the formats above stay applied.
        end = doc.find(_BG_END_MARKER)
        if not end.isNull():
            end.removeSelectedText()
        start_marker = doc.find(f"{_BG_START_PREFIX}{hex_color}]]")
        if not start_marker.isNull():
            start_marker.removeSelectedText()

    # --- Forced page breaks ------------------------------------------------
    while True:
        cursor = doc.find(_PAGE_BREAK_MARKER)
        if cursor.isNull():
            break
        block = cursor.block()
        fmt = block.blockFormat()
        fmt.setPageBreakPolicy(
            QTextBlockFormat.PageBreakFlag.PageBreak_AlwaysBefore
        )
        # Pin the sentinel's line height.  The placeholder paragraph is
        # supposed to be invisible (font-size 0.1pt), but the minimum
        # line height Qt derives from the block's own font is platform
        # dependent: macOS rounds it up to a full text line, which is
        # enough to push a near-page-height wrapper onto the next page
        # and split recordings that would otherwise fit.  Fixed height
        # and a 1pt run make the sentinel sub-pixel everywhere.
        fmt.setLineHeight(
            1, QTextBlockFormat.LineHeightTypes.FixedHeight.value,
        )
        cursor.setBlockFormat(fmt)
        cursor.removeSelectedText()
        # Zero-width space keeps the block alive; the 1pt run keeps its
        # line box sub-pixel on every platform.
        cursor.insertText("\u200b", _break_sentinel_format())
        if os.environ.get("BOOTLEG_PDF_DEBUG") == "1":
            print(f"[pdf] PAGE_BREAK applied on block: {block.text()[:30]!r}", flush=True)
            
    # Defensive sweep: no marker may survive into the rendered text.
    # Measurement keeps the zero-width divider sentinel so it can locate
    # divider blocks; the final render always strips it.
    markers = [_BG_END_MARKER, _PAGE_BREAK_MARKER]
    if not keep_markers:
        markers.append(_DIVIDER_SENTINEL)
    for marker in markers:
        while True:
            leftover = doc.find(marker)
            if leftover.isNull():
                break
            leftover.removeSelectedText()


def _chapter_toc_pages(
    html: str, page_config: PageConfig, usable_h: float,
) -> list[tuple[str, int]]:
    """Return ``[(chapter_text, page_1_based), ...]`` in document order.

    The document is laid out through the SAME pipeline the render uses
    (``_make_text_document`` keeps the zero-width divider sentinel so the
    mark blocks stay locatable), then every block carrying the sentinel is
    matched to the chapter text that follows it in the markup.  A block's
    page is ``int(top // usable_h) + 1`` — exactly the offset arithmetic
    the renderer uses (``translate(..., body_top - page_index * usable_h)``
    and ``drawContents(QRectF(0, page_index * usable_h, ...))``), so a
    chapter that straddles a boundary reports the page its top landed on.

    Returns an empty list on any layout failure (never raises).
    """
    chapters = _chapter_texts(html)
    if not chapters:
        return []
    try:
        doc = _make_text_document(html, page_config, usable_h, keep_markers=True)
        layout = doc.documentLayout()
    except Exception:  # pragma: no cover - defensive: no GUI/document
        return []
    chapter_set = set(chapters)
    positions: list[tuple[float, str]] = []
    block = doc.firstBlock()
    guard = 0
    while block.isValid() and guard < 1_000_000:
        text = block.text()
        if _DIVIDER_SENTINEL in text:
            body = text.replace(_DIVIDER_SENTINEL, "").strip()
            if body in chapter_set:
                rect = layout.blockBoundingRect(block)
                positions.append((float(rect.top()), body))
        following = block.next()
        if following.position() <= block.position():
            break
        block = following
        guard += 1
    # Normalise to document order, then keep only the first occurrence of
    # each chapter text so duplicate titles still get one bookmark each.
    positions.sort(key=lambda item: item[0])
    entries: list[tuple[str, int]] = []
    for top, text in positions:
        page = int(top // usable_h) + 1 if usable_h > 0 else 1
        entries.append((text, max(1, page)))
    return entries


def _chapter_texts(html: str) -> list[str]:
    """Chapter mark texts in markup order (``kind="chapter"`` only)."""
    return [
        unescape(match.group(1))
        for match in _CHAPTER_BLOCK_RE.finditer(html)
    ]


def _write_pdf_outline(path: Path, toc: list[list]) -> bool:
    """Attach *toc* as the PDF outline.  Returns True when written.

    PyMuPDF is an optional runtime capability for this feature: if it is
    missing, or the rewrite fails for any reason, the PDF simply keeps no
    outline — the chapter blocks are still rendered, so the export is
    never failed on the bookmark's account.
    """
    if not toc:
        return False
    try:
        import fitz  # PyMuPDF
    except Exception:
        logging.getLogger(__name__).warning(
            "PyMuPDF is not available; the PDF has no chapter bookmarks."
        )
        return False
    try:
        pdf = fitz.open(str(path))
        try:
            pdf.set_toc(toc)
            tmp_path = str(path) + ".toc.tmp"
            pdf.save(tmp_path, garbage=3, deflate=True)
        finally:
            pdf.close()
        Path(tmp_path).replace(path)
        return True
    except Exception as exc:  # pragma: no cover - defensive
        logging.getLogger(__name__).warning(
            "Could not write PDF chapter bookmarks: %s", exc,
        )
        try:
            Path(tmp_path).unlink(missing_ok=True)
        except (OSError, UnboundLocalError):
            pass
        return False


def _make_text_document(
    html: str,
    page_config: PageConfig,
    page_height: float | None = None,
    *,
    keep_markers: bool = False,
):
    """Build the QTextDocument used both to render and to measure.

    The avoid-break pass (below) must see byte-identical layout to the
    real render, so both go through here: same default font, same
    native block formatting, same ``setTextWidth`` column bound, same
    finite page size (which is what keeps ``QTextDocument.print()`` on
    its paginated path — see :func:`usable_height_px`).  *page_height*
    overrides that finite height (the continuous-layout probe uses a
    huge value; a body sharing a page with the header band uses a
    reduced one).
    """
    _ensure_gui_application()
    from PySide6.QtCore import QSizeF
    from PySide6.QtGui import QFont, QTextDocument

    doc = QTextDocument()
    doc.setDocumentMargin(0)
    # Rule 3: Qt needs the font loaded, not just named in CSS.  A
    # family name is honoured if installed; a font FILE path is
    # registered with the application font database first.  The
    # resolved body family becomes the document default so unstyled
    # text still renders in it.
    doc.setDefaultFont(QFont(_load_font(page_config.body_font)))
    doc.setHtml(html)
    # Native post-processing: markers become block formats, never text.
    _apply_native_formatting(doc, keep_markers=keep_markers)
    # Rule 1: constrain the text column to the usable pixel width —
    # this is what makes Qt wrap text and flow images inside the
    # page margins (CSS width is ignored).
    doc.setTextWidth(usable_width_px(page_config))
    # Fix 1: setTextWidth() stores pageSize.height = -1, which Qt
    # treats as "document not paginated".  QTextDocument.print()
    # then falls back to cloning the document with ITS OWN 2 cm
    # root-frame margins and a printed page number on every page —
    # on top of the PageConfig margins already set on the writer,
    # that is the huge white border.  A finite page size makes
    # print() paginate against this exact PageConfig box instead:
    # the writer carries the PageConfig margins (setPageLayout in
    # export_layout_pdf), the document margin is 0, so the only
    # margins in the PDF are the configured ones — on every page.
    height = (
        float(page_height)
        if page_height is not None
        else float(usable_height_px(page_config))
    )
    doc.setPageSize(QSizeF(usable_width_px(page_config), height))
    return doc


# ---------------------------------------------------------------------------
# Whole-recording page breaks (Fix 3)
# ---------------------------------------------------------------------------

# Markers emitted by build_document_html.  Each is unique in the
# document: the wrapper's full tag (its attribute order plus the
# avoid/margin style) only matches recording wrappers — screenshot
# tables carry the attrs in a different order and a margin-top style —
# and only Show Header divs start with the padding:0 prefix
# (_HEADER_MARKER).  The wrapper also carries border/cellspacing/
# cellpadding="0" so Qt's default 2 px cell spacing cannot inset the
# body against the chrome margins.
#
# The bottom margin is the configured inter-recording gap, so the marker
# is built per document instead of being a module constant.
_DEFAULT_RECORDING_GAP_PX = 12


def _avoid_marker(margin_bottom_px: int | None = None) -> str:
    """Return the recording-wrapper opening tag for a given gap.

    ``margin_bottom_px=None`` yields the default-gap tag, which is what
    callers that only *count* wrappers (pagination bookkeeping) need: a
    document built from a default ``PageConfig`` contains exactly this
    markup.
    """
    gap = (
        _DEFAULT_RECORDING_GAP_PX
        if margin_bottom_px is None
        else int(margin_bottom_px)
    )
    return (
        '<table width="100%" border="0" cellspacing="0" cellpadding="0" '
        f'style="page-break-inside: avoid; margin-bottom:{gap}px;">'
    )


_AVOID_MARKER = _avoid_marker()
# Same tag with the gap left open: wrapper markup carries whatever
# ``recording_gap_px`` the layout configures, so the measurement pass
# must not key on one literal margin.
_AVOID_MARKER_RE = re.compile(
    re.escape(_avoid_marker(0)).replace(r"0px", r"\d+px")
)
# The forced page break is not a CSS property: the pass inserts a
# [[PAGE_BREAK]] sentinel paragraph BEFORE the target's opening table,
# and _apply_native_formatting turns it into PageBreak_AlwaysBefore.  Qt 6's
# CSS parser knows only page-break-before/after and ignores even those
# on the paragraph/table combinations this exporter uses, so the native
# block format is the only reliable mechanism.
#
# Show-header div prefix.  Qt also ignores ``page-break-after: avoid``,
# so an orphaned header is moved by the same measure/insert pass: the
# native break goes on the header group's FIRST line, which carries the
# whole group onto the next page together with its recording.
_HEADER_MARKER = '<div style="margin:0; padding:0; '
# Divider mark block prefix.  Dividers are separate root-level tables
# (never merged with the Show Header); the measurement pass keeps each
# one with the recording wrapper that immediately follows it.
_DIVIDER_MARKER = (
    '<table width="100%" border="0" cellspacing="0" cellpadding="0" '
    'style="background-color:'
)
# Zero-width sentinel placed at the start of the divider text so the
# measurement layout can find the divider block without changing its
# geometry.  It is stripped from the final rendered document.
_DIVIDER_SENTINEL = "\u2060\u200b\u2060"
# Chapter blocks carry ``data-mark="chapter"`` on their opening table so
# the outline pass can read the chapter text back out of the markup.  The
# inner div is identical to a divider's; only this attribute differs.
_CHAPTER_BLOCK_RE = re.compile(
    r'data-mark="chapter" style="[^"]*">.*?<div style="[^"]*">'
    r"\u2060\u200b\u2060(.*?)</div>",
    re.DOTALL,
)
# The forced-break sentinel must live in a root-level paragraph of its
# own, placed immediately BEFORE the table (or header div) that has to
# start a fresh page.  A bare sentinel text node before a table is not a
# reliable sibling block: Qt can merge it into the following cell's
# first block, so the native PageBreak_AlwaysBefore then applies to the
# inner block and the wrapper still splits across pages.  An explicit
# zero-height paragraph keeps the break on a sibling, and Qt moves the
# whole wrapper as a unit.
_BREAK_PLACEHOLDER = (
    '<p style="margin:0; padding:0; font-size:0.1pt; line-height:0;">'
    f"{_PAGE_BREAK_MARKER}</p>"
)
# Page height used for the extra, deliberately unpaginated layout that
# yields each wrapper's intrinsic (unbroken) height.  On a paginated
# layout Qt moves an unbreakable row that lacks room to the next page,
# and the wrapper's frame rect then stretches across the gap — reading
# that inflated extent as "taller than a page" would let a fitting
# recording split.  100000 px is far beyond any real document, so the
# probe lays the HTML out continuously.
_MEASURE_CONTINUOUS_HEIGHT_PX = 100_000.0
# Measurement passes: each pass re-measures with the breaks found so
# far applied (every break shifts everything after it).  Realistic
# documents converge in 2-3 passes; the cap only guards a pathological
# cascade — on expiry the current best markup is rendered as-is.
_AVOID_MAX_PASSES = 64
# Extra add/prune passes after the main budget expires.  The post-loop
# prune removes breaks and shifts everything after them, so the layout
# must be re-measured; the tail re-adds any straddle that reappears.
_AVOID_POST_PRUNE_PASSES = 8
# A forced break starts the table ~2 px below the page top (measured:
# Qt's page-top margin), so a wrapper only fits a fresh page if it
# leaves that offset plus rounding to spare.  Anything taller would
# split anyway — never spend a page on it.
_AVOID_MIN_SLACK_PX = 3.0
# Float tolerance for page-boundary arithmetic (ceil() on exact
# multiples must still treat the boundary as "reached").
_BOUNDARY_EPS = 1e-9


class _LayoutMeasure(NamedTuple):
    """Measured geometry of one laid-out document.

    ``wrappers``: ``(top, bottom)`` per recording wrapper, in document
    order, from the wrapper's own frame geometry (so nested screenshot
    tables and block padding are included but the wrapper's bottom
    margin — the inter-recording gap — is not).  ``wrapper_heights``:
    each wrapper's intrinsic height measured on a continuous layout
    (the paginated height inflates when Qt moves an unbreakable row).
    ``header_lines``: ``(top, bottom, next_top)`` per Show Header line
    (13 pt block), in document order — ``next_top`` is the top of the
    first following block with non-empty text (empty spacer blocks have
    unreliable rects and are skipped), or ``None`` at the document end.
    ``header_groups``: ``(first, last)`` line index ranges; consecutive
    header lines with only empty blocks between them form one group
    (the section's header block).
    """
    wrappers: list[tuple[float, float]]
    wrapper_heights: list[float]
    header_lines: list[tuple[float, float, float | None]]
    header_groups: list[tuple[int, int]]
    # (top, bottom, following_wrapper_index_or_None) per divider block, in
    # document order.  ``following_wrapper_index`` is set only when the
    # divider is immediately followed by a recording wrapper in the HTML.
    mark_lines: list[tuple[float, float, int | None]] = []


def _marker_items(html: str) -> list[tuple[str, int, int]]:
    """All break markers in *html* as ``(kind, position, index)``.

    ``kind`` is ``"wrapper"``, ``"header"`` or ``"mark"``; ``index``
    counts markers of that kind in document order (the id the
    measurement pass keys breaks on).  *html* must be BASE markup —
    forced markers embed the base marker as a prefix and would
    double-count.

    Recording wrappers are matched by their fixed attributes plus the
    ``margin-bottom:<gap>px`` style, so any configured
    ``PageConfig.recording_gap_px`` is found without the caller having
    to pass the page config down.
    """
    items: list[tuple[str, int, int]] = []
    cursor = 0
    wrapper_i = header_i = mark_i = 0
    while True:
        match = _AVOID_MARKER_RE.search(html, cursor)
        wpos = -1 if match is None else match.start()
        hpos = html.find(_HEADER_MARKER, cursor)
        mpos = html.find(_DIVIDER_MARKER, cursor)
        candidates = [
            (pos, kind)
            for pos, kind in (
                (wpos, "wrapper"), (hpos, "header"), (mpos, "mark"),
            )
            if pos != -1
        ]
        if not candidates:
            break
        pos, kind = min(candidates)
        if kind == "wrapper":
            items.append(("wrapper", pos, wrapper_i))
            wrapper_i += 1
        elif kind == "mark":
            items.append(("mark", pos, mark_i))
            mark_i += 1
        else:
            items.append(("header", pos, header_i))
            header_i += 1
        cursor = pos + 1
    return items


def _break_insert_position(html: str, pos: int, kind: str) -> int:
    """Where to place the break sentinel for the marker at *pos*.

    The sentinel must be a SIBLING paragraph before the block that has
    to start a fresh page.  A recording wrapper is a root-level table,
    so the sentinel goes before the wrapper's own ``<table>``.

    A Show Header may be wrapped in a background ``<table>`` (when a
    header background colour is configured); in that case the break
    belongs before that table, not inside its cell, otherwise the
    policy applies to the cell's first block and Qt splits the row
    instead of moving it as a unit.  Without a background table the
    header is a plain ``<div>`` and the break goes before it.
    """
    if kind == "header":
        table = html.rfind("<table", 0, pos)
        if table != -1 and html.find("</table>", table, pos) == -1:
            return table
        return pos
    return pos


def _apply_pagination(
    html: str,
    wrapper_breaks: set[int],
    header_breaks: set[int],
    mark_breaks: set[int] | None = None,
) -> str:
    """Rebuild *html* with the forced breaks currently in the sets.

    Chain rule: a break only applies when the PREVIOUS marker's break
    did not apply, unless both are wrappers.  A header or divider mark
    forced to a fresh page must carry its first recording with it —
    breaking the wrapper as well would park the header/mark alone again
    (the orphan this pass exists to prevent) — while wrapper→wrapper
    breaks (Fix 3's whole-recording priority) stay independent.

    The breaks are zero-height sentinel paragraphs inserted as a
    SIBLING immediately before the target table/header div;
    :func:`_apply_native_formatting` converts each into
    ``PageBreak_AlwaysBefore`` when the measurement/render document is
    built.
    """
    if mark_breaks is None:
        mark_breaks = set()
    items = _marker_items(html)
    if not items:
        return html
    applied: list[bool] = []
    for i, (kind, _pos, index) in enumerate(items):
        if kind == "wrapper":
            in_set = index in wrapper_breaks
        elif kind == "mark":
            in_set = index in mark_breaks
        else:
            in_set = index in header_breaks
        if i == 0:
            ok = in_set
        else:
            prev_kind = items[i - 1][0]
            adjacent_pair = prev_kind == "wrapper" and kind == "wrapper"
            ok = in_set and not (applied[-1] and not adjacent_pair)
        applied.append(ok)
    insertions = sorted({
        _break_insert_position(html, pos, kind)
        for (kind, pos, _index), force in zip(items, applied)
        if force
    })
    if not insertions:
        return html
    out: list[str] = []
    cursor = 0
    for at in insertions:
        out.append(html[cursor:at])
        out.append(_BREAK_PLACEHOLDER)
        cursor = at
    out.append(html[cursor:])
    return "".join(out)


def _apply_breaks(
    html: str,
    wrapper_breaks: set[int],
    header_breaks: set[int],
    mark_breaks: set[int],
) -> str:
    """Call :func:`_apply_pagination`, keeping 3-arg test doubles working."""
    if mark_breaks:
        return _apply_pagination(
            html, wrapper_breaks, header_breaks, mark_breaks,
        )
    return _apply_pagination(html, wrapper_breaks, header_breaks)


def _wrapper_extents(doc, gap_px: int | None = None) -> list[tuple[float, float]]:
    """Extents of every root-level 1x1 recording wrapper in *doc*.

    Uses the wrapper's own frame geometry (``frameBoundingRect``) so
    nested screenshot tables and block padding/margins are included.
    The wrapper's bottom margin is the inter-recording gap, not content,
    so it is subtracted from the extent.

    Background ``<table>``s (header/body grey blocks) and divider mark
    tables are also 1x1 root-level tables, but their bottom margin is
    small and fixed (4 px / 10 px).  Recording wrappers carry exactly the
    configured ``margin-bottom:<gap>px``, so a table whose bottom margin
    is that value IS a wrapper.  ``gap_px=None`` means "whatever the
    document was built with" and falls back to any margin large enough
    not to be a background block — the gap can legitimately be 0, so the
    margin alone cannot distinguish wrappers in that case; callers that
    care pass the configured value.
    """
    from PySide6.QtGui import QTextTable

    layout = doc.documentLayout()
    extents: list[tuple[float, float]] = []
    for frame in doc.rootFrame().childFrames():
        if not isinstance(frame, QTextTable):
            continue
        if frame.rows() != 1 or frame.columns() != 1:
            continue
        margin = float(frame.frameFormat().bottomMargin())
        if gap_px is None:
            if margin < 20.0:
                continue  # background/divider table, not a recording wrapper
        elif not math.isclose(margin, float(gap_px), abs_tol=0.01):
            continue  # background/divider table, not a recording wrapper
        rect = layout.frameBoundingRect(frame)
        extents.append((float(rect.top()), float(rect.bottom()) - margin))
    return extents


def _measure_layout(
    html: str, page_config: PageConfig, page_height: float | None = None,
) -> _LayoutMeasure | None:
    """Lay *html* out and measure wrappers + Show Header lines.

    Coordinates are the document's own (continuous across page breaks:
    page *k* spans ``[k*ph, (k+1)*ph)``).  Only root-level 1x1 tables
    are recording wrappers (screenshot rows live nested inside a
    wrapper).  Header lines are the 13 pt blocks — the Show Header is
    the only 13 pt content in the document — found with a flat block
    walk that crosses into table cells.  ``None`` means the probe
    failed; callers then fall back to the unforced markup.

    Each wrapper also gets an intrinsic height measured on a second,
    deliberately unpaginated layout: on the real paginated layout Qt
    moves an unbreakable row that lacks room to the next page and the
    frame rect stretches across the gap, which would otherwise look
    "taller than a page" and defeat the whole-recording rule.
    """
    try:
        doc = _make_text_document(
            html, page_config, page_height, keep_markers=True,
        )
        gap = page_config.recording_gap_px
        wrappers = _wrapper_extents(doc, gap)

        continuous_html = html.replace(_PAGE_BREAK_MARKER, "")
        continuous_doc = _make_text_document(
            continuous_html, page_config, _MEASURE_CONTINUOUS_HEIGHT_PX,
        )
        continuous = _wrapper_extents(continuous_doc, gap)
        wrapper_heights: list[float] = []
        for index, (top, bottom) in enumerate(wrappers):
            if index < len(continuous):
                c_top, c_bottom = continuous[index]
                wrapper_heights.append(max(0.0, c_bottom - c_top))
            else:
                wrapper_heights.append(max(0.0, bottom - top))

        layout = doc.documentLayout()

        # Flat walk over every block (root + table cells) in document
        # order: (text, font size, top, bottom).
        blocks: list[tuple[str, float, float, float]] = []
        block = doc.firstBlock()
        guard = 0
        while block.isValid() and guard < 1_000_000:
            rect = layout.blockBoundingRect(block)
            blocks.append((
                block.text(),
                block.charFormat().fontPointSize(),
                float(rect.top()),
                float(rect.bottom()),
            ))
            following = block.next()
            if following.position() <= block.position():
                break
            block = following
            guard += 1

        # next_top per block: top of the first following block with
        # non-empty text (fs-0 spacer rects are unreliable — skipped).
        next_top: list[float | None] = [None] * len(blocks)
        seen: float | None = None
        for i in range(len(blocks) - 1, -1, -1):
            next_top[i] = seen
            if blocks[i][0].strip():
                seen = blocks[i][2]

        header_lines: list[tuple[float, float, float | None]] = []
        header_groups: list[tuple[int, int]] = []
        group_last_block = -1
        # The show-header blocks are the only content at the configured
        # header size; the chrome header band is drawn separately (not in
        # this HTML body), so matching the size still isolates them.
        header_size_match = _normalise_header_size_pt(
            getattr(page_config, "show_header_font_size_pt", None)
        )
        for i, (_text, fs, top, bottom) in enumerate(blocks):
            if abs(fs - header_size_match) > 0.5:
                continue
            line_idx = len(header_lines)
            header_lines.append((top, bottom, next_top[i]))
            # Extend the current group when only empty blocks separate
            # this header line from the group's last line.
            if header_groups and all(
                not blocks[j][0].strip()
                for j in range(group_last_block + 1, i)
            ):
                header_groups[-1] = (header_groups[-1][0], line_idx)
            else:
                header_groups.append((line_idx, line_idx))
            group_last_block = i

        # Divider mark blocks: found by the zero-width sentinel; the
        # following recording wrapper (if the HTML places one directly
        # after the mark) is resolved from the marker order.
        marker_items = _marker_items(html)
        mark_total = sum(1 for kind, _pos, _i in marker_items if kind == "mark")
        followers: list[int | None] = [None] * mark_total
        for item_idx, (kind, _pos, index) in enumerate(marker_items):
            if kind != "mark":
                continue
            if item_idx + 1 < len(marker_items):
                next_kind, _next_pos, next_index = marker_items[item_idx + 1]
                if next_kind == "wrapper":
                    followers[index] = next_index
        mark_blocks: list[tuple[float, float]] = []
        for text, _fs, top, bottom in blocks:
            if _DIVIDER_SENTINEL in text:
                mark_blocks.append((top, bottom))
        mark_lines: list[tuple[float, float, int | None]] = []
        for idx, (top, bottom) in enumerate(mark_blocks):
            follower = followers[idx] if idx < len(followers) else None
            mark_lines.append((top, bottom, follower))
        return _LayoutMeasure(
            wrappers=wrappers,
            wrapper_heights=wrapper_heights,
            header_lines=header_lines,
            header_groups=header_groups,
            mark_lines=mark_lines,
        )
    except Exception:
        return None


def _measure_wrappers(
    html: str, page_config: PageConfig, page_height: float | None = None,
) -> list[tuple[float, float]] | None:
    """Lay *html* out and return ``(top, bottom)`` of every recording.

    Thin wrapper over :func:`_measure_layout` kept for callers that
    only need the wrapper extents (see its docstring for coordinates
    and the ``None`` fallback contract).
    """
    measure = _measure_layout(html, page_config, page_height)
    return None if measure is None else measure.wrappers


def _orphaned_header_groups(
    measure: _LayoutMeasure, page_h: float,
) -> set[int]:
    """Header-group first-line indices stranded at a page bottom.

    A group is orphaned when a page boundary falls between its last
    line's bottom and the top of the next non-empty block — the header
    sits alone at the foot of a page while its recording starts on the
    next one.  Returns the marker index (the group's first line) to
    force onto a fresh page.
    """
    orphans: set[int] = set()
    for first, last in measure.header_groups:
        bottom = max(measure.header_lines[i][1] for i in range(first, last + 1))
        next_top = measure.header_lines[last][2]
        if next_top is None:
            continue  # header ends the document: nothing can strand it
        k = math.ceil(bottom / page_h - _BOUNDARY_EPS)
        boundary = k * page_h
        if boundary <= 0:
            boundary += page_h
        if (
            boundary >= bottom - _BOUNDARY_EPS
            and boundary <= next_top + _BOUNDARY_EPS
        ):
            orphans.add(first)
    return orphans


def _orphaned_mark_blocks(
    measure: _LayoutMeasure, page_h: float,
) -> set[int]:
    """Divider marks stranded at a page bottom before their recording.

    A mark is orphaned when a page boundary falls between the mark's
    bottom and the top of the recording wrapper that immediately
    follows it: the mark sits alone at the foot of a page while its
    recording starts on the next one.  Returns the mark indices to force
    onto a fresh page together with that wrapper.
    """
    orphans: set[int] = set()
    mark_lines = getattr(measure, "mark_lines", ())
    wrappers = measure.wrappers
    for index, (_top, bottom, follower) in enumerate(mark_lines):
        if follower is None or follower >= len(wrappers):
            continue
        next_top = wrappers[follower][0]
        k = math.ceil(bottom / page_h - _BOUNDARY_EPS)
        boundary = k * page_h
        if boundary <= 0:
            boundary += page_h
        if (
            boundary >= bottom - _BOUNDARY_EPS
            and boundary <= next_top + _BOUNDARY_EPS
        ):
            orphans.add(index)
    return orphans


def _prune_stale_breaks(
    html: str,
    page_config: PageConfig,
    page_height: float | None,
    wrapper_breaks: set[int],
    header_breaks: set[int],
    headers_usable: bool,
    wrapper_total: int,
    header_total: int,
    mark_breaks: set[int] | None = None,
) -> tuple[set[int], set[int]]:
    """Return the break sets with stale entries removed.

    A break is stale when re-measuring without it no longer shows a
    straddling wrapper / orphaned header.  An unverifiable probe keeps
    its break — never remove a break that cannot be re-validated.
    """
    marks = mark_breaks if mark_breaks is not None else set()
    page_h = (
        float(page_height)
        if page_height is not None
        else float(usable_height_px(page_config))
    )
    stale_wrappers: set[int] = set()
    for index in sorted(wrapper_breaks):
        probe = _measure_layout(
            _apply_breaks(
                html, wrapper_breaks - {index}, header_breaks, marks,
            ),
            page_config,
            page_height,
        )
        if probe is None or len(probe.wrappers) != wrapper_total:
            continue
        top, bottom = probe.wrappers[index]
        still_needed = (
            probe.wrapper_heights[index] < page_h - _AVOID_MIN_SLACK_PX
            and (top % page_h) + (bottom - top) > page_h
        )
        if not still_needed:
            stale_wrappers.add(index)
    stale_headers: set[int] = set()
    if headers_usable:
        for index in sorted(header_breaks):
            probe = _measure_layout(
                _apply_breaks(
                    html,
                    wrapper_breaks - stale_wrappers,
                    header_breaks - {index},
                    marks,
                ),
                page_config,
                page_height,
            )
            if probe is None or len(probe.header_lines) != header_total:
                continue
            if index not in _orphaned_header_groups(probe, page_h):
                stale_headers.add(index)
    return (
        wrapper_breaks - stale_wrappers,
        header_breaks - stale_headers,
    )


def _prune_stale_marks(
    html: str,
    page_config: PageConfig,
    page_height: float | None,
    wrapper_breaks: set[int],
    header_breaks: set[int],
    mark_breaks: set[int],
    mark_total: int,
) -> set[int]:
    """Return *mark_breaks* with stale mark breaks removed."""
    if not mark_breaks:
        return mark_breaks
    page_h = (
        float(page_height)
        if page_height is not None
        else float(usable_height_px(page_config))
    )
    stale: set[int] = set()
    for index in sorted(mark_breaks):
        probe = _measure_layout(
            _apply_breaks(
                html,
                wrapper_breaks,
                header_breaks,
                mark_breaks - {index},
            ),
            page_config,
            page_height,
        )
        mark_lines = getattr(probe, "mark_lines", ())
        if probe is None or len(mark_lines) != mark_total:
            continue
        still_needed = index in _orphaned_mark_blocks(probe, page_h)
        if not still_needed:
            # A mark immediately before a straddling wrapper is also
            # needed: removing its break would force a wrapper break,
            # which would strand the mark at the foot of the page.
            follower = mark_lines[index][2]
            if follower is not None and follower < len(probe.wrappers):
                top, bottom = probe.wrappers[follower]
                height = probe.wrapper_heights[follower]
                if (
                    height < page_h - _AVOID_MIN_SLACK_PX
                    and (top % page_h) + height > page_h
                ):
                    still_needed = True
        if not still_needed:
            stale.add(index)
    return mark_breaks - stale


def _forced_break_items(
    html: str,
    wrapper_breaks: set[int],
    header_breaks: set[int],
    mark_breaks: set[int] | None = None,
) -> list[tuple[str, int, int]]:
    """Applied break markers as ``(kind, index, insert_at)`` in doc order."""
    marks = mark_breaks if mark_breaks is not None else set()
    items = _marker_items(html)
    applied: list[bool] = []
    forced: list[tuple[str, int, int]] = []
    seen: set[int] = set()
    for i, (kind, pos, index) in enumerate(items):
        if kind == "wrapper":
            in_set = index in wrapper_breaks
        elif kind == "mark":
            in_set = index in marks
        else:
            in_set = index in header_breaks
        if i == 0:
            ok = in_set
        else:
            prev_kind = items[i - 1][0]
            adjacent_pair = prev_kind == "wrapper" and kind == "wrapper"
            ok = in_set and not (applied[-1] and not adjacent_pair)
        applied.append(ok)
        if ok:
            at = _break_insert_position(html, pos, kind)
            if at not in seen:
                seen.add(at)
                forced.append((kind, index, at))
    forced.sort(key=lambda item: item[2])
    return forced


def _blank_break_items(
    html: str,
    wrapper_breaks: set[int],
    header_breaks: set[int],
    page_config: PageConfig,
    page_height: float | None,
    mark_breaks: set[int] | None = None,
) -> set[tuple[str, int]]:
    """Break items whose placeholder is alone on its page."""
    marks = mark_breaks if mark_breaks is not None else set()
    forced = _forced_break_items(html, wrapper_breaks, header_breaks, marks)
    if not forced:
        return set()
    result = _apply_breaks(html, wrapper_breaks, header_breaks, marks)
    doc = _make_text_document(result, page_config, page_height)
    page_h = (
        float(page_height)
        if page_height is not None
        else float(usable_height_px(page_config))
    )
    from PySide6.QtGui import QTextFormat

    flag = QTextFormat.PageBreakFlag.PageBreak_AlwaysBefore.value
    layout = doc.documentLayout()
    breaks_by_page: dict[int, list[int]] = {}
    text_by_page: dict[int, int] = {}
    block = doc.begin()
    ordinal = 0
    while block.isValid():
        top = float(layout.blockBoundingRect(block).top())
        page = int(top // page_h)
        fmt = block.blockFormat()
        if fmt.pageBreakPolicy().value & flag:
            breaks_by_page.setdefault(page, []).append(ordinal)
            ordinal += 1
        elif block.text().strip():
            text_by_page[page] = text_by_page.get(page, 0) + 1
        block = block.next()

    blank: set[tuple[str, int]] = set()
    for page, ordinals in breaks_by_page.items():
        if text_by_page.get(page, 0):
            continue
        for ord_ in ordinals:
            if ord_ < len(forced):
                kind, index, _at = forced[ord_]
                blank.add((kind, index))
    return blank


def _prune_blank_break_pages(
    html: str,
    page_config: PageConfig,
    page_height: float | None,
    wrapper_breaks: set[int],
    header_breaks: set[int],
    blank_pruned: set[tuple[str, int]],
    mark_breaks: set[int] | None = None,
) -> bool:
    """Remove breaks whose placeholder is the only body block on a page.

    Removing a break lets the wrapper it held back start where the
    placeholder was; the break is recorded in *blank_pruned* so the
    greedy pass never re-adds it.  Returns True when anything changed.
    """
    marks = mark_breaks if mark_breaks is not None else set()
    removed = False
    while True:
        blank = _blank_break_items(
            html,
            wrapper_breaks,
            header_breaks,
            page_config,
            page_height,
            marks,
        )
        blank -= blank_pruned
        if not blank:
            return removed
        for kind, index in blank:
            blank_pruned.add((kind, index))
            if kind == "wrapper":
                wrapper_breaks.discard(index)
            elif kind == "mark":
                marks.discard(index)
            else:
                header_breaks.discard(index)
        removed = True


def _avoid_straddle_breaks(
    html: str, page_config: PageConfig, page_height: float | None = None,
) -> str:
    """Move recordings that would split, and orphaned headers, down a page.

    Qt 6 ignores ``page-break-inside: avoid`` AND
    ``page-break-after: avoid`` (both parse, neither is enforced — the
    property table in qcssparser.cpp has no page-break-inside at all),
    so "recordings stay whole" and "headers stay with their recording"
    are done by measurement: lay the HTML out, find every recording
    wrapper crossing a page boundary and every Show Header stranded at
    a page foot, and re-emit them with ``page-break-before: always`` —
    which Qt DOES honour on tables and divs.  A break shifts everything
    after it, so the measure/apply cycle repeats until nothing new
    appears; the chain rule in :func:`_apply_pagination` keeps a
    forced header from being split from its recording again.  Wrappers
    taller than a page are left alone: they must split regardless and
    forcing them to a fresh page would only waste the rest of the
    current one.

    When the cycle settles, every forced break is re-checked WITHOUT
    it: a break a later pass made redundant (its header no longer
    stranded at a foot, its wrapper no longer crossing a boundary) is
    retired.  A stale ``page-break-before`` still pushes everything
    after it down a whole page — a page ending in a huge blank while
    the recording it holds back clearly fits the leftover space.

    *page_height* overrides the paginated body height (the exporter
    passes the reduced height left below a header band); when ``None``
    the full usable height is used.
    """
    wrapper_total = len(_AVOID_MARKER_RE.findall(html))
    header_total = html.count(_HEADER_MARKER)
    mark_total = html.count(_DIVIDER_MARKER)
    if wrapper_total == 0 and header_total == 0 and mark_total == 0:
        return html
    page_h = (
        float(page_height)
        if page_height is not None
        else float(usable_height_px(page_config))
    )
    wrapper_breaks: set[int] = set()
    header_breaks: set[int] = set()
    mark_breaks: set[int] = set()
    blank_pruned: set[tuple[str, int]] = set()
    # A header/mark inventory that fails to measure (e.g. a whitespace-only
    # header line Qt drops from the layout) disables ONLY that fix —
    # wrapper breaks keep their strict drift check.
    headers_usable = True
    marks_usable = True
    result = html

    def _new_defects(measure) -> tuple[set[int], set[int], set[int]]:
        new_wrappers = {
            index
            for index, (top, bottom) in enumerate(measure.wrappers)
            if index not in wrapper_breaks
            and ("wrapper", index) not in blank_pruned
            and measure.wrapper_heights[index] < page_h - _AVOID_MIN_SLACK_PX
            and (top % page_h) + (bottom - top) > page_h
        }
        new_headers: set[int] = set()
        if headers_usable:
            new_headers = {
                index
                for index in _orphaned_header_groups(measure, page_h)
                if index not in header_breaks
                and ("header", index) not in blank_pruned
            }
        new_marks: set[int] = set()
        if marks_usable:
            new_marks = {
                index
                for index in _orphaned_mark_blocks(measure, page_h)
                if index not in mark_breaks
                and ("mark", index) not in blank_pruned
            }
        return new_wrappers, new_headers, new_marks

    def _add_earliest(measure, new_wrappers, new_headers, new_marks) -> None:
        # Greedy: add only ONE defect per pass.  Adding all straddles at
        # once lets the cascade accumulate many breaks before pruning can
        # run (observed with a large synthetic layout); adding one break
        # per pass re-measures the shifted layout first.
        if new_wrappers:
            wrapper_breaks.add(
                min(new_wrappers, key=lambda i: measure.wrappers[i][0])
            )
            return
        header_index = min(new_headers) if new_headers else None
        mark_index = min(new_marks) if new_marks else None
        if header_index is not None and mark_index is not None:
            header_top = measure.header_lines[header_index][0]
            mark_lines = getattr(measure, "mark_lines", ())
            mark_top = mark_lines[mark_index][0]
            if mark_top < header_top:
                mark_breaks.add(mark_index)
            else:
                header_breaks.add(header_index)
        elif header_index is not None:
            header_breaks.add(header_index)
        elif mark_index is not None:
            mark_breaks.add(mark_index)

    for _ in range(_AVOID_MAX_PASSES):
        result = _apply_breaks(
            html, wrapper_breaks, header_breaks, mark_breaks,
        )
        measure = _measure_layout(result, page_config, page_height)
        if measure is None or len(measure.wrappers) != wrapper_total:
            # Probe failed or the wrapper inventory drifted: fall back
            # to plain markup (Qt then paginates as it sees fit).
            return html
        if headers_usable and len(measure.header_lines) != header_total:
            headers_usable = False
            header_breaks.clear()
        if (
            marks_usable
            and len(getattr(measure, "mark_lines", ())) != mark_total
        ):
            marks_usable = False
            mark_breaks.clear()
        new_wrappers, new_headers, new_marks = _new_defects(measure)
        if not new_wrappers and not new_headers and not new_marks:
            # Nothing new to force — but a break forced in an EARLIER
            # pass can be redundant under the FINAL break set (a later
            # break shifted its header off the page foot / its wrapper
            # off the boundary).  Re-measure each forced break without
            # it and retire the stale ones; one more pass then runs on
            # the pruned set (if retiring re-straddles something else,
            # the normal rules above re-add that break).  An
            # unverifiable probe keeps its break — never remove a
            # break that cannot be re-validated.
            pruned_wrappers, pruned_headers = _prune_stale_breaks(
                html,
                page_config,
                page_height,
                wrapper_breaks,
                header_breaks,
                headers_usable,
                wrapper_total,
                header_total,
                mark_breaks,
            )
            pruned_marks = (
                _prune_stale_marks(
                    html,
                    page_config,
                    page_height,
                    pruned_wrappers,
                    pruned_headers,
                    mark_breaks,
                    mark_total,
                )
                if marks_usable
                else mark_breaks
            )
            if (
                pruned_wrappers == wrapper_breaks
                and pruned_headers == header_breaks
                and pruned_marks == mark_breaks
            ):
                if _prune_blank_break_pages(
                    html,
                    page_config,
                    page_height,
                    wrapper_breaks,
                    header_breaks,
                    blank_pruned,
                    mark_breaks,
                ):
                    continue
                return result
            wrapper_breaks = pruned_wrappers
            header_breaks = pruned_headers
            mark_breaks = pruned_marks
            continue
        _add_earliest(measure, new_wrappers, new_headers, new_marks)
    # The loop exhausted _AVOID_MAX_PASSES.  Prune stale breaks, then
    # re-measure: the prune removed breaks, so the layout used during
    # the loop is stale and a wrapper may straddle again.  The tail
    # repeats the greedy add/prune cycle for a bounded number of passes.
    for _ in range(_AVOID_POST_PRUNE_PASSES):
        wrapper_breaks, header_breaks = _prune_stale_breaks(
            html,
            page_config,
            page_height,
            wrapper_breaks,
            header_breaks,
            headers_usable,
            wrapper_total,
            header_total,
            mark_breaks,
        )
        if marks_usable:
            mark_breaks = _prune_stale_marks(
                html,
                page_config,
                page_height,
                wrapper_breaks,
                header_breaks,
                mark_breaks,
                mark_total,
            )
        result = _apply_breaks(
            html, wrapper_breaks, header_breaks, mark_breaks,
        )
        measure = _measure_layout(result, page_config, page_height)
        if measure is None or len(measure.wrappers) != wrapper_total:
            return html
        if headers_usable and len(measure.header_lines) != header_total:
            headers_usable = False
            header_breaks.clear()
        if (
            marks_usable
            and len(getattr(measure, "mark_lines", ())) != mark_total
        ):
            marks_usable = False
            mark_breaks.clear()
        new_wrappers, new_headers, new_marks = _new_defects(measure)
        if not new_wrappers and not new_headers and not new_marks:
            if _prune_blank_break_pages(
                html,
                page_config,
                page_height,
                wrapper_breaks,
                header_breaks,
                blank_pruned,
                mark_breaks,
            ):
                continue
            return result
        _add_earliest(measure, new_wrappers, new_headers, new_marks)
    _prune_blank_break_pages(
        html,
        page_config,
        page_height,
        wrapper_breaks,
        header_breaks,
        blank_pruned,
        mark_breaks,
    )
    result = _apply_breaks(html, wrapper_breaks, header_breaks, mark_breaks)
    # Final verification: the blank prune may have removed a break whose
    # removal shifted the layout and re-created a straddle.  Re-measure
    # and greedily repair any straddle that is not the exact blank-causing
    # break; a blank-pruned break that is still the only fix stays pruned
    # (a stray straddle is preferred over a blank page) and is logged.
    for _ in range(_AVOID_POST_PRUNE_PASSES):
        measure = _measure_layout(result, page_config, page_height)
        if measure is None or len(measure.wrappers) != wrapper_total:
            break
        if headers_usable and len(measure.header_lines) != header_total:
            headers_usable = False
            header_breaks.clear()
        if (
            marks_usable
            and len(getattr(measure, "mark_lines", ())) != mark_total
        ):
            marks_usable = False
            mark_breaks.clear()
        remaining = {
            index
            for index, (top, bottom) in enumerate(measure.wrappers)
            if index not in wrapper_breaks
            and measure.wrapper_heights[index] < page_h - _AVOID_MIN_SLACK_PX
            and (top % page_h) + (bottom - top) > page_h
        }
        if not remaining:
            break
        fixable = remaining - {
            index for kind, index in blank_pruned if kind == "wrapper"
        }
        if fixable:
            wrapper_breaks.add(
                min(fixable, key=lambda i: measure.wrappers[i][0])
            )
        else:
            for index in sorted(remaining):
                _LOG.warning(
                    "PDF pagination: wrapper %d still straddles a page "
                    "boundary; its break was pruned to avoid a blank page",
                    index,
                )
            break
        result = _apply_breaks(
            html, wrapper_breaks, header_breaks, mark_breaks,
        )
    return result


# ---------------------------------------------------------------------------
# Qt application bootstrap
# ---------------------------------------------------------------------------

# Strong reference so a locally-created QGuiApplication is not garbage
# collected while the exporter (or a later call) still needs it.
_GUI_APP = None


def _ensure_gui_application():
    """Return a live QGuiApplication, creating an offscreen one if needed.

    Qt's font and PDF backends require a QGuiApplication.  The desktop
    app already has one (so this is a no-op there); headless callers
    and the test suite get an offscreen instance.
    """
    global _GUI_APP
    from PySide6.QtGui import QGuiApplication

    existing = QGuiApplication.instance()
    if existing is not None:
        return existing
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    _GUI_APP = QGuiApplication([])
    return _GUI_APP


# ---------------------------------------------------------------------------
# Page chrome painting (header / footer bands)
# ---------------------------------------------------------------------------

class _ChromeOp(NamedTuple):
    """One paint step for a header/footer band, in page coordinates.

    ``kind`` is ``"rect"`` (band/page background fill), ``"text"``
    (one slot's text, anchored in ``rect``) or ``"image"`` (a logo,
    drawn to fill ``rect``).  Fields unused by a kind stay ``None``.
    Building the ops is a pure function of the resolved row and the
    PageConfig, so tests can assert chrome content and geometry
    without parsing PDF streams; :func:`_paint_chrome_ops` is the thin
    QPainter translation.
    """
    kind: str
    rect: tuple[float, float, float, float]  # x, y, w, h
    color: str | None = None    # fill colour ("rect") / text colour ("text")
    text: str | None = None     # "text"
    align: str | None = None    # "left" | "center" | "right" ("text")
    family: str | None = None   # "text"
    size_pt: float | None = None
    bold: bool = False
    path: str | None = None     # "image"


def _page_px(page_config: PageConfig) -> tuple[int, int]:
    """Full page size in device pixels at the exporter's 96 DPI.

    Matches QPdfWriter's own device pixels (probe: A4 -> 793x1122) —
    the painter works in these coordinates with zero writer margins.
    """
    return (
        int(page_config.width_mm * _DPI / _MM_PER_INCH),
        int(page_config.height_mm * _DPI / _MM_PER_INCH),
    )


def _margins_px(page_config: PageConfig) -> tuple[float, float, float, float]:
    """Page margins in pixels as ``(top, right, bottom, left)``."""
    mt, mr, mb, ml = page_config.effective_margins_mm()
    return (mt * _MM_TO_PX, mr * _MM_TO_PX, mb * _MM_TO_PX, ml * _MM_TO_PX)


# Chrome band geometry (mirrors the Preview widget's constants).
_CHROME_BAND_PADDING_PX = 6      # breathing room above/below band content
_CHROME_STANDARD_PT = 10.0       # a logo never shrinks the standard text line
_CHROME_HEADER_TOP_MARGIN_MM = 5.0  # fixed gap from page top to header band
_CHROME_CONTENT_GAP_PX = 4       # body text waits 4px past the band bottom
_MAX_BAND_H_MM = 15.0            # hard cap on any header/footer band height
_MAX_BAND_H_PX = int(_MAX_BAND_H_MM * _DPI / _MM_PER_INCH + 0.5)


def _chrome_ops(
    row: tuple[_ResolvedSlot, _ResolvedSlot, _ResolvedSlot] | None,
    page_config: PageConfig,
    *,
    at_top: bool,
    family: str,
    footer: bool = False,
) -> list[_ChromeOp]:
    """Paint plan for one header/footer band — preview geometry.

    The band spans the full page width.  A header sits at a fixed
    ``_CHROME_HEADER_TOP_MARGIN_MM`` from the page top; a footer is
    centred on the bottom-margin midline.  ``band_h`` is the tallest of
    the standard 10 pt text line, any larger text slot, and a logo at
    its configured width (capped at half the page and scaled down to
    fit ``_MAX_BAND_H_MM``), plus padding.  Slots anchor left at the
    left margin / centre on the page centre / right ending at the right
    margin, all vertically centred.

    The geometry op is always emitted as ``kind="band"`` (no paint); a
    ``kind="rect"`` fill follows when the PageConfig sets a band
    background.

    Text policy: header slots use the header family, their own size
    and weight; the FOOTER (``footer=True``) is pinned to the body
    family at 9 pt normal weight (Fix 4: it must never inherit bold).
    Colour is the slot's own "#RRGGBB", falling back to the Preview's
    chrome grey.  ``row is None`` (or a row with no drawable slot)
    yields no ops — nothing is painted.
    """
    if row is None:
        return []
    _ensure_gui_application()
    from PySide6.QtGui import QFont, QFontMetrics

    page_w, page_h = _page_px(page_config)
    _mt, mr, _mb, ml = _margins_px(page_config)

    # Measure every slot first: the band height is the tallest slot.
    items: list[tuple | None] = []
    text_heights: list[float] = []
    logo_heights: list[float] = []
    max_content_h = max(1, _MAX_BAND_H_PX - _CHROME_BAND_PADDING_PX)
    for slot in row:
        if slot is None:
            items.append(None)
            continue
        if isinstance(slot, _LogoDraw):
            target_w = min(
                max(1, round(slot.width_mm * _MM_TO_PX)),
                max(1, page_w // 2),
            )
            try:
                orig_w, orig_h = _image_dimensions(slot.path)
            except Exception:
                items.append(None)  # unreadable logo: never drawn
                continue
            if orig_w <= 0 or orig_h <= 0:
                items.append(None)
                continue
            scaled_h = max(1, round(orig_h * target_w / orig_w))
            if scaled_h > max_content_h:
                # Fit the capped band's content area without distorting.
                factor = max_content_h / scaled_h
                target_w = max(1, round(target_w * factor))
                scaled_h = max_content_h
            items.append(("image", str(slot.path), float(target_w),
                          float(scaled_h)))
            logo_heights.append(float(scaled_h))
            continue
        if footer:
            size_pt, bold = 9.0, False  # Fix 4: plain 9 pt body font
        else:
            size_pt, bold = float(slot.font_size), bool(slot.bold)
        font = QFont(family)
        font.setPointSizeF(size_pt)
        font.setBold(bold)
        items.append(("text", slot, size_pt, bold))
        text_heights.append(float(QFontMetrics(font).height()))
    if not items:
        return []  # an all-empty row draws no band at all

    standard_font = QFont(family)
    standard_font.setPointSizeF(_CHROME_STANDARD_PT)
    standard_h = float(QFontMetrics(standard_font).height())
    content_h = max([standard_h, *text_heights, *logo_heights])
    band_h = min(
        content_h + _CHROME_BAND_PADDING_PX,
        float(_MAX_BAND_H_PX),
    )

    if at_top:
        y = round(_CHROME_HEADER_TOP_MARGIN_MM * _MM_TO_PX)
    else:
        _mt, _mr, mb, _ml = _margins_px(page_config)
        y = min(
            float(page_h - band_h),
            round(page_h - mb / 2 - band_h / 2),
        )

    ops: list[_ChromeOp] = [_ChromeOp(
        kind="band", rect=(0.0, float(y), float(page_w), band_h),
    )]
    band_bg = (
        page_config.header_background_color
        if at_top else page_config.footer_background_color
    )
    bg_hex = _valid_hex(band_bg)
    if bg_hex:
        ops.append(_ChromeOp(
            kind="rect", rect=(0.0, float(y), float(page_w), band_h),
            color=bg_hex,
        ))

    # Slot anchors: left at the left margin, centre on the page centre,
    # right ending at the right margin — all v-centred in the band.
    anchors = (
        (ml, max(1.0, page_w - ml), "left"),
        (0.0, float(page_w), "center"),
        (0.0, max(1.0, page_w - mr), "right"),
    )
    for index, (item, (x, w, align)) in enumerate(zip(items, anchors)):
        if item is None:
            continue
        if item[0] == "image":
            _kind, path, pw, ph = item
            if index == 0:            # left: at the left margin
                logo_x = ml
            elif index == 1:          # centre: on the page centre
                logo_x = (page_w - pw) / 2
            else:                     # right: ends at the right margin
                logo_x = page_w - mr - pw
            ops.append(_ChromeOp(
                kind="image",
                rect=(logo_x, y + (band_h - ph) / 2, pw, ph),
                path=path,
            ))
            continue
        _kind, slot, size_pt, bold = item
        ops.append(_ChromeOp(
            kind="text",
            rect=(x, y, w, band_h),
            color=_valid_hex(slot.color) or _CHROME_TEXT_COLOR,
            text=slot.text,
            align=align,
            family=family,
            size_pt=size_pt,
            bold=bold,
        ))
    return ops


def _header_content_offset(
    header_ops: list[_ChromeOp],
    page_config: PageConfig,
) -> float:
    """Y where body text starts so it can never touch the header band.

    The body's own top margin is the floor, but a header band sits at a
    fixed 5 mm from the page top and is often taller than that margin.
    The body must begin exactly ``_CHROME_CONTENT_GAP_PX`` below the
    band's bottom edge instead of at the margin — otherwise the first
    body line is drawn over the band.  With no drawable header the
    margin is returned unchanged.
    """
    margin_t = _margins_px(page_config)[0]
    band = next((op for op in header_ops if op.kind == "band"), None)
    if band is None:
        return float(margin_t)
    band_bottom = float(band.rect[1]) + float(band.rect[3])
    return max(float(margin_t), band_bottom + _CHROME_CONTENT_GAP_PX)


_TEXT_ALIGN = {
    "left": 0x0001,    # Qt.AlignmentFlag.AlignLeft
    "center": 0x0004,  # Qt.AlignmentFlag.AlignHCenter
    "right": 0x0002,   # Qt.AlignmentFlag.AlignRight
}
# Horizontal-only flags: _paint_chrome_ops ORs AlignVCenter in when
# drawing, so "center" must be AlignHCenter (0x0004).  0x0080 is
# AlignVCenter — using it left-aligned centred text at the rect's x
# (x=0 for the full-page centre rect) instead of centring it.


def _paint_chrome_ops(painter, ops: list[_ChromeOp]) -> None:
    """Draw *ops* on *painter* (page coordinates, painter untouched).

    Text is drawn inside its anchor rect with vertical centring, so
    multi-line slot text (``\\n`` from marker resolution) stays inside
    the band like the Preview's labels do.
    """
    if not ops:
        return
    from PySide6.QtCore import QRectF, Qt
    from PySide6.QtGui import QColor, QFont, QPixmap

    for op in ops:
        rect = QRectF(*op.rect)
        if op.kind == "band":
            continue  # geometry only; the optional rect fill paints it
        if op.kind == "rect":
            painter.fillRect(rect, QColor(op.color))
            continue
        if op.kind == "image":
            pixmap = QPixmap(op.path)
            if not pixmap.isNull():
                painter.drawPixmap(rect, pixmap, QRectF(pixmap.rect()))
            continue
        font = QFont(op.family or "")
        font.setPointSizeF(op.size_pt or 9.0)
        font.setBold(op.bold)
        painter.setFont(font)
        painter.setPen(QColor(op.color or _CHROME_TEXT_COLOR))
        align = Qt.AlignmentFlag(_TEXT_ALIGN[op.align or "left"])
        painter.drawText(rect, align | Qt.AlignmentFlag.AlignVCenter, op.text or "")


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------

def export_layout_pdf(
    document: ResolvedExportDocument,
    output_path: str | Path,
    *,
    screenshot_paths_by_recording: dict[str, list[str]] | None = None,
) -> Path:
    """Generate a PDF from a fully-resolved export document.

    Parameters
    ----------
    document:
        The resolved document (already resolved by LayoutResolver).
    output_path:
        Destination for the PDF file.
    screenshot_paths_by_recording:
        Optional mapping of ``recording.source_path`` → list of
        screenshot file paths.  When ``None``, no screenshots are
        rendered and no filesystem access occurs.

    Returns
    -------
    Path
        Absolute path of the created PDF.

    Raises
    ------
    LayoutPDFExportError
        If validation fails or PDF generation errors.
    """
    output = Path(output_path)

    # --- Resolve header/footer ---
    header_cfg = document.layout.header
    footer_cfg = document.layout.footer
    context_recording: ExportRecording | None = None
    for section in document.show_sections:
        if section.recordings:
            context_recording = section.recordings[0].recording
            break
    header_texts = _resolve_slot_row(header_cfg, context_recording)
    footer_texts = _resolve_slot_row(footer_cfg, context_recording)

    # Latin-1 validation covers resolved TEXT only — logos are binary
    # and are not validated.
    extra_texts = [
        (slot.text, f"page {label}")
        for label, row in (("header", header_texts), ("footer", footer_texts))
        for slot in (row or ())
        if isinstance(slot, _SlotDraw)
    ]

    # --- Validate ---
    _validate_destination(output)
    _validate_text_encoding(document, extra_texts=extra_texts)
    if screenshot_paths_by_recording:
        _validate_screenshots(screenshot_paths_by_recording)

    page_config = document.layout.page_config

    # --- Build HTML (same markup the Preview renders) ---
    html = build_document_html(
        document,
        screenshot_paths_by_recording=screenshot_paths_by_recording,
    )

    # --- Render via Qt ---
    try:
        _ensure_gui_application()
        from PySide6.QtCore import QMarginsF, QRectF, QSizeF
        from PySide6.QtGui import (
            QColor,
            QPageLayout,
            QPageSize,
            QPdfWriter,
            QPainter,
        )

        # Page chrome: resolved slots -> pure per-band op plan, painted
        # once per page below (a QTextDocument can only emit a band
        # once, in the flow).
        body_font = page_config.body_font or "Helvetica"
        header_font = page_config.header_font or body_font
        header_ops = _chrome_ops(
            header_texts,
            page_config,
            at_top=True,
            family=_load_font(header_font),
        )
        footer_ops = _chrome_ops(
            footer_texts,
            page_config,
            at_top=False,
            family=_load_font(body_font),
            footer=True,
        )
        header_scope = header_cfg.scope if header_cfg is not None else None
        page_w, page_h = _page_px(page_config)
        margin_t, _margin_r, margin_b, margin_l = _margins_px(page_config)
        usable_w = usable_width_px(page_config)

        # Header overlap fix: the body starts exactly at
        # ``band_bottom + _CHROME_CONTENT_GAP_PX`` (or the top margin,
        # whichever is lower).  The paginated body height shrinks by the
        # same extra offset so the last body line still ends above the
        # bottom margin instead of running into the footer.
        body_top = _header_content_offset(header_ops, page_config)
        extra_top = max(0.0, body_top - margin_t)
        usable_h = float(max(1.0, usable_height_px(page_config) - extra_top))

        # Fix 3 + orphan fix: Qt 6's CSS enforces neither
        # page-break-inside nor page-break-after, so straddling
        # recordings and orphaned Show Headers are found by a
        # measurement pass and moved whole via native page breaks.
        html = _avoid_straddle_breaks(html, page_config, usable_h)

        # Chapter bookmarks: resolve each chapter block's page (1-based)
        # against the SAME pagination the render uses.  The final document
        # drops the sentinel, but page *tops* are unaffected by that edit,
        # so computing here (on the sentinel-bearing markup) is exact.
        chapter_pages = _chapter_toc_pages(html, page_config, usable_h) if (
            document.marks and any(
                getattr(m, "kind", "divider") == "chapter"
                for m in document.marks
            )
        ) else []

        doc = _make_text_document(html, page_config, usable_h)
        # Body-vs-chrome alignment: the body is translated by the
        # chrome margin floats below, so the document itself must add
        # no extra inset — a non-zero document margin would shift every
        # page's text right and down relative to header/footer.
        doc.setDocumentMargin(0)

        page_bg = _valid_hex(page_config.page_background_color)

        output.parent.mkdir(parents=True, exist_ok=True)
        tmp_fd, tmp_path = tempfile.mkstemp(
            suffix=".pdf", dir=str(output.parent),
        )
        try:
            os.close(tmp_fd)
            writer = QPdfWriter(tmp_path)
            # 96 DPI so the HTML's point sizes and the Preview's pixel
            # geometry map 1:1 onto the page.
            writer.setResolution(_DPI)
            page_size = QPageSize(
                QSizeF(page_config.width_mm, page_config.height_mm),
                QPageSize.Unit.Millimeter,
            )
            # ZERO page margins: the painter then works in plain page
            # coordinates (0,0 = page top-left), which is what lets the
            # chrome bands sit in the margin area.  The PageConfig
            # margins are applied by translating the body into the
            # content box in the loop below.  width_mm/height_mm are
            # already swapped for landscape by the model, so the
            # orientation stays Portrait to avoid a second swap.
            writer.setPageLayout(QPageLayout(
                page_size,
                QPageLayout.Orientation.Portrait,
                QMarginsF(0, 0, 0, 0),
                QPageLayout.Unit.Millimeter,
            ))
            painter = QPainter(writer)
            if not painter.isActive():
                raise LayoutPDFExportError(
                    "Could not start a painter on the PDF writer."
                )
            try:
                for page_index in range(max(1, doc.pageCount())):
                    if page_index:
                        writer.newPage()
                    # Chrome first (page fill, header, footer), then
                    # this page's body slice drawn on top.
                    if page_bg:
                        painter.fillRect(0, 0, page_w, page_h, QColor(page_bg))
                    if header_ops and (
                        header_scope == "all" or page_index == 0
                    ):
                        _paint_chrome_ops(painter, header_ops)
                    if footer_ops:
                        _paint_chrome_ops(painter, footer_ops)
                    painter.save()
                    painter.translate(
                        margin_l, body_top - page_index * usable_h,
                    )
                    doc.drawContents(
                        painter,
                        QRectF(0, page_index * usable_h, usable_w, usable_h),
                    )
                    painter.restore()
            finally:
                painter.end()
            del writer
            Path(tmp_path).replace(output)
        except Exception:
            try:
                Path(tmp_path).unlink(missing_ok=True)
            except OSError:
                pass
            raise
    except LayoutPDFExportError:
        raise
    except Exception as exc:
        raise LayoutPDFExportError(
            f"Failed to generate PDF: {exc}"
        ) from exc

    # Chapter outline: written after the file exists, so a missing or
    # failing PyMuPDF only costs the bookmarks, never the export.
    if chapter_pages:
        _write_pdf_outline(
            output,
            [[1, title, page] for title, page in chapter_pages],
        )

    return output.resolve()


# Per-side margin accessors in QPageLayout's (left, top, right, bottom)
# order; the model returns (top, right, bottom, left).  The writer now
# carries zero margins (the painter works in page coordinates), so
# these are informational — _margins_px is what the render uses.
def margin_left_for(page_config: PageConfig) -> float:
    return page_config.effective_margins_mm()[3]


def margin_top_for(page_config: PageConfig) -> float:
    return page_config.effective_margins_mm()[0]


def margin_right_for(page_config: PageConfig) -> float:
    return page_config.effective_margins_mm()[1]


def margin_bottom_for(page_config: PageConfig) -> float:
    return page_config.effective_margins_mm()[2]

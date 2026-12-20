"""Preview widget for the Export Preview window.

Renders a :class:`ResolvedExportDocument` as Qt widgets on a white
"page" frame sized from the configured physical page geometry
(:class:`PageConfig`), wrapped in a grey desk — a visual stand-in for
the exported PDF.  A zoom control offers Fit Width / 100% / Custom
scales, and content that would overflow a page is wrapped onto
additional stacked page frames with a visible page-break marker.

Configured page headers/footers are drawn as small text bands
inside each page frame's top/bottom margin area.  Inline
[Screenshot:N] elements render as pixmaps (or grey placeholder rows
when the files are missing).

Pagination here is a deliberate *visual approximation*: per-item
heights are estimated from font metrics, so the preview is NOT exact
WYSIWYG with the PDF/XLSX exporters, which paginate for real.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from html import escape
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QTimer, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QImageReader,
    QPixmap,
)
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QSizePolicy,
    QSpacerItem,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from bootleg_catalog.core.field_resolver import ResolvedElement, ResolvedLine
from bootleg_catalog.core.layout_pdf_exporter import (
    _is_heavy_font,
    _load_font,
    _normalise_header_size_pt,
    resolve_logo_slot,
    resolve_text_slot,
)
from bootleg_catalog.models.export_recording import ExportRecording
from bootleg_catalog.models.layout_model import (
    ElementStyle,
    FooterConfig,
    HeaderConfig,
    LogoSlot,
    PageConfig,
    ScreenshotConfig,
)
from bootleg_catalog.models.resolved_export import (
    ResolvedExportDocument,
    ResolvedRecording,
)
from bootleg_catalog.ui.theme import current_theme, theme_notifier


logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Physical-to-pixel mapping (96 DPI)
# ---------------------------------------------------------------------------

_DPI = 96
_MM_PER_INCH = 25.4

# Named page sizes in millimetres (width x height, portrait).
_PAGE_SIZES_MM: dict[str, tuple[float, float]] = {
    "A4": (210.0, 297.0),
    "Letter": (216.0, 279.0),
    "A3": (297.0, 420.0),
}


def page_size_px(page_size: str, orientation: str) -> tuple[int, int]:
    """Return ``(width, height)`` in px of *page_size* at 96 DPI.

    Recognised sizes are the keys of the millimetre table: ``"A4"``
    (794x1123 px), ``"Letter"`` (816x1054 px) and ``"A3"``
    (1123x1587 px).  *orientation* swaps the axes for ``"landscape"``;
    anything else renders portrait.  Values are rounded from the mm
    dimensions at 96 DPI (e.g. A4 210x297 mm).
    """
    width_mm, height_mm = _PAGE_SIZES_MM[page_size]
    width = round(width_mm / _MM_PER_INCH * _DPI)
    height = round(height_mm / _MM_PER_INCH * _DPI)
    if orientation.lower() == "landscape":
        return height, width
    return width, height


def _mm_to_px(mm: float) -> float:
    """Convert millimetres to px at 96 DPI."""
    return mm / _MM_PER_INCH * _DPI


def _estimate_height_px(text: str, font: QFont, content_width_px: int) -> int:
    """Rendered height of *text* in *font* wrapped to the content width.

    A ceil division of the text's advance width by the content width
    gives the wrapped row count.  No extra padding is added: a plain
    ``wordWrap`` QLabel at a fixed width reports exactly
    ``rows * QFontMetrics.height()``, and the rich-text block wrapper
    (``_block_bg_wrap``) adds nothing either because Qt ignores
    div/span padding.  Adding even a couple of pixels per line used to
    accumulate into a visible blank band at the bottom of every page.
    """
    metrics = QFontMetrics(font)
    advance = metrics.horizontalAdvance(text) or 1
    rows = max(1, (advance + content_width_px - 1) // max(1, content_width_px))
    return rows * metrics.height()


# ---------------------------------------------------------------------------
# Inline [Screenshot:N] blocks
# ---------------------------------------------------------------------------

_SCREENSHOT_PLACEHOLDER_COLOR = "#9CA3AF"
# Configs predating photos_per_row get the fixed three-column default.
_SCREENSHOT_GRID_COLUMNS = 3


def _split_screenshot_segments(line: ResolvedLine) -> list[tuple[str, object]]:
    """Split a resolved line into renderable segments.

    Returns ``("text", ResolvedLine)`` and ``("screenshot",
    ResolvedElement)`` items in order.  A line with no screenshot
    elements yields exactly one text segment, so the common case takes
    the unchanged single-label path.
    """
    segments: list[tuple[str, object]] = []
    text_elems: list[ResolvedElement] = []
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


def _fit_pixmap_dims(pix_w: int, pix_h: int, max_w: int, max_h: int) -> tuple[int, int]:
    """Dimensions of a *pix_w* x *pix_h* image fitted into max_w x max_h."""
    if pix_w <= 0 or pix_h <= 0:
        return max(1, max_w), max(1, max_h)
    ratio = min(max_w / pix_w, max_h / pix_h, 1.0)
    return max(1, round(pix_w * ratio)), max(1, round(pix_h * ratio))


# ---------------------------------------------------------------------------
# Visual constants (page metaphor)
# ---------------------------------------------------------------------------

_DESK_COLOR = "#F3F4F6"
_DESK_DARK_COLOR = "#1E1E1E"
_PAGE_BORDER_COLOR = "#E5E7EB"
_DESK_MARGIN_PX = 24          # grey desk padding around the page column
_FIT_WIDTH_INSET_PX = 8       # Fit Width leaves a sliver of desk at each side
_NARROW_WIDTH_PX = 900        # below this, show the "maximize" hint
_MIN_SCALE = 0.25
_MAX_SCALE = 4.0
_AUTO_ZOOM_MIN_SCALE = 0.5   # below this, Fit Width is unreadably small
_CUSTOM_MIN_PCT = 25
_CUSTOM_MAX_PCT = 200
_CUSTOM_STEP_PCT = 5
# Default spacer between recordings at 100%, used only when no page
# config is available; the live value is PageConfig.recording_gap_px.
_RECORDING_GAP_PX = 12
_ROW_GAP_PX = 4               # accounted below each flowed content item
_CHROME_MISSING_COLOR = "#9CA3AF"  # "missing logo" placeholder
_CHROME_MISSING_FONT_PT = 8.0      # placeholder size, scaled like other chrome
_CHROME_BAND_PADDING_PX = 6        # 3px breathing room above/below band content
_CHROME_TOP_MARGIN_PX = 20         # fixed 20px from page top to header band
_CHROME_CONTENT_GAP_PX = 4         # body text waits 4px past the band bottom
_CHROME_STANDARD_PT = 10.0         # standard chrome line: a logo never changes it

# Lazy rendering: only pages overlapping the scroll viewport get widgets.
_PAGE_MARKER_H_PX = 18             # approximate "— Page N —" row height
_SCROLL_DEBOUNCE_MS = 50           # coalesce rapid scrollbar moves
_ZOOM_DEBOUNCE_MS = 200            # coalesce combo + spin programme changes
_VISIBLE_OVERSCAN_PAGES = 1        # render one page above/below the viewport

ZOOM_FIT_WIDTH = "Fit Width"
ZOOM_100 = "100%"
ZOOM_CUSTOM = "Custom\u2026"  # "Custom…"


# ---------------------------------------------------------------------------
# Font/color helpers
# ---------------------------------------------------------------------------

def _make_qfont(
    style: ElementStyle | None,
    fallback_size: int = 10,
    scale: float = 1.0,
) -> QFont:
    """Convert an ElementStyle to a QFont, scaled for the preview zoom."""
    font = QFont()
    base_size = float(style.font_size) if style and style.font_size else float(fallback_size)
    font.setPointSizeF(base_size * scale)
    font.setBold(style.bold if style else False)
    font.setItalic(style.italic if style else False)
    return font


_HEX6_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")


def _valid_hex(value) -> str | None:
    """Return *value* when it is a "#RRGGBB" string, else None.

    Only the six-digit form is accepted — named colours and 3-digit
    hex are deliberately not parsed.
    """
    if isinstance(value, str) and _HEX6_RE.match(value) is not None:
        return value
    return None


def _block_bg_wrap(inner_html: str, hex_color: str | None) -> str:
    """Wrap *inner_html* in the full-width block background div.

    ``hex_color`` is the already-validated ``#RRGGBB``; ``None`` (or an
    empty string) returns *inner_html* unchanged.  Used for the global
    ``text_background_color`` / ``show_header_background_color``
    settings: every line of the matching kind rides in one padded
    full-width block, exactly like a fully-highlighted line.
    """
    if not hex_color:
        return inner_html
    return (
        f'<div style="background-color:{hex_color}; padding: 8px 12px;'
        f' margin: 4px 0; width: 100%; box-sizing: border-box;">'
        f"{inner_html}</div>"
    )


def _full_line_highlight(line: ResolvedLine) -> str | None:
    """Shared highlight colour when EVERY element on *line* carries it.

    Returns the common ``highlight_color`` only when the line is
    non-empty, every element has a highlight, and they are all identical.
    A line with mixed or absent highlights returns ``None`` and renders
    element-by-element instead of as one solid block.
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


def _make_qcolor(style: ElementStyle | None) -> QColor | None:
    """Extract a QColor from an ElementStyle, or None if no color."""
    if style is None:
        return None
    hex_color = _valid_hex(style.color)
    if hex_color is None:
        return None
    return QColor(hex_color)


def _line_font(line: ResolvedLine, fallback_size: int = 10, scale: float = 1.0) -> QFont:
    """The dominant (last styled) font used to render *line*."""
    last_style = None
    for elem in line.elements:
        if elem.style is not None:
            last_style = elem.style
    return _make_qfont(last_style, fallback_size=fallback_size, scale=scale)


def _render_line(
    parent: QWidget,
    line: ResolvedLine,
    *,
    font: QFont | None = None,
    scale: float = 1.0,
    bg_hex: str | None = None,
) -> QLabel:
    """Render a single ResolvedLine as a QLabel inside *parent*'s layout.

    When any element carries bold/italic, the line is drawn as
    rich text with ``<b>``/``<i>`` per element, so ``**bold** plain``
    bolds only the marked run.  Per-element foreground (``color``) and
    highlight (``highlight_color``) are drawn as spans that open and
    close around THAT element only.  When EVERY element shares the same
    ``highlight_color``, the whole line is instead wrapped in one
    full-width block-level ``<div>`` with the background.  A global
    *bg_hex* (the PageConfig text / show-header background) wraps the
    line the same way, nesting inside any explicit highlight so the
    explicit colour still wins per element.  Whenever any element is
    styled, the label-level font/stylesheet never carries colour or
    emphasis — the spans own it — so an unmarked run cannot inherit
    the styled run's colour.  Lines with no style at all keep the
    exact plain-text path (a global *bg_hex* still wraps them in the
    block div).
    """
    full_bg = _full_line_highlight(line)
    text = "".join(elem.text for elem in line.elements)

    # Determine dominant style (last element with a style)
    last_style = None
    for elem in line.elements:
        if elem.style is not None:
            last_style = elem.style

    styled = [
        e for e in line.elements
        if e.style is not None and (
            e.style.bold or e.style.italic
            or _valid_hex(getattr(e.style, "color", None))
            or _valid_hex(getattr(e.style, "highlight_color", None))
        )
    ]
    if styled and last_style is not None:
        # The tags/spans carry the emphasis and colour; the base font
        # and the label-level stylesheet must not also carry them, or
        # the unmarked runs would inherit them — the whole line would
        # bleed the last styled element's colour.  This holds whether
        # the font was passed in (the flow path always passes one) or
        # is derived from the dominant style below.
        last_style = ElementStyle(
            font_size=last_style.font_size,
            bold=False,
            italic=False,
            color=None,
            highlight_color=None,
        )

    label = QLabel()
    label.setWordWrap(True)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

    if font is not None:
        label.setFont(font)
    else:
        label.setFont(_make_qfont(last_style, scale=scale))

    if styled:
        parts: list[str] = []
        for elem in line.elements:
            frag = escape(elem.text)
            if elem.style is not None:
                # Nesting order, innermost → outermost: the
                # text, then <b>/<i>, then the foreground span, and the
                # highlight span is the OUTERMOST wrapper — block style:
                #   <span style="display:inline-block; background-color:#f3f4f6;
                #      padding: 4px 8px; margin: 2px 0;">
                #     <span style="color:#FF0000;"><b>text</b></span>
                #   </span>
                if elem.style.bold:
                    frag = f"<b>{frag}</b>"
                if elem.style.italic:
                    frag = f"<i>{frag}</i>"
                fg = _valid_hex(getattr(elem.style, "color", None))
                if fg:
                    frag = f'<span style="color:{fg};">{frag}</span>'
                bg = _valid_hex(getattr(elem.style, "highlight_color", None))
                if bg and full_bg is None:
                    # Block-style highlight with padding and margin so it
                    # looks like a box, not a tight inline highlight.
                    frag = (
                        f'<span style="display:inline-block; background-color:{bg};'
                        f' padding: 4px 8px; margin: 2px 0;">{frag}</span>'
                    )
            parts.append(frag)
        joined = "".join(parts)
        if full_bg is not None:
            # Fully highlighted line: one full-width block behind
            # everything.
            joined = _block_bg_wrap(joined, full_bg)
        if bg_hex:
            # Global line background: the same full-width block around
            # the whole line.  An explicit highlight nests inside, so
            # its colour still wins for the marked element.
            joined = _block_bg_wrap(joined, bg_hex)
        label.setTextFormat(Qt.TextFormat.RichText)
        label.setText(joined)
    elif bg_hex:
        # No styled element, but the global block background applies to
        # every line: wrap the escaped plain text in the same div.  Runs
        # of 2+ spaces are pinned like the PDF's plain path (RichText
        # collapses them otherwise).
        label.setTextFormat(Qt.TextFormat.RichText)
        label.setText(_block_bg_wrap(
            escape(text).replace("  ", " &nbsp;"), bg_hex,
        ))
    else:
        label.setText(text)

    # Page text is default black; a per-line colour still wins when
    # configured.  The explicit transparent background is essential:
    # Qt stylesheet polishing marks every label as styled, and a styled
    # QLabel without a background paints its palette Window colour as a
    # filled box (dark in the Dark theme) around the text.
    color = _make_qcolor(last_style)
    label.setStyleSheet(
        f"color: {color.name() if color else '#000000'};"
        " background-color: transparent;"
    )

    parent.layout().addWidget(label)  # type: ignore[union-attr]
    return label


# ---------------------------------------------------------------------------
# Header / footer band resolution
# ---------------------------------------------------------------------------

def _first_recording(doc: ResolvedExportDocument | None) -> ExportRecording | None:
    """The resolution context for header/footer slots.

    The first recording of the first non-empty show section; ``None``
    when the document has no recordings — header/footer are then
    skipped entirely, matching the PDF exporter.
    """
    if doc is None:
        return None
    for section in doc.show_sections:
        if section.recordings:
            return section.recordings[0].recording
    return None


# One resolved chrome slot, discriminated by the first
# element:
#   ("text", resolved_str, font_size, bold)  — TextSlot, markers resolved
#   ("logo", absolute_path | None, width_mm)  — LogoSlot (None = missing file)
_ChromeSlot = tuple
_ChromeRow = list[_ChromeSlot | None]


def _resolve_chrome_row(
    config: HeaderConfig | FooterConfig | None,
    recording: ExportRecording | None,
    prefix: str,
    pending_logos: dict[str, Path] | None = None,
) -> _ChromeRow | None:
    """Resolve a header/footer config's three slots against *recording*.

    Returns ``None`` when the config is absent, disabled, or there is
    no recording; empty text slots stay ``None``.  Mirrors the PDF
    exporter's rule, delegating marker resolution to its canonical
    :func:`resolve_text_slot` helper and logo resolution to
    :func:`resolve_logo_slot`.  A LogoSlot always resolves
    to a slot — ``("logo", None, width_mm)`` when its file is missing —
    so the band can show the "missing logo" placeholder.

    *prefix* (``"header"``/``"footer"``) plus the loop's deterministic
    side order give each slot its id.  When a LogoSlot's stored file is
    missing but its id is in *pending_logos* — a source image the
    designer chose but has not saved to the library yet —
    that pending path renders instead of the placeholder.  Disk always
    wins over pending.
    """
    if config is None or not config.enabled or recording is None:
        return None
    row: _ChromeRow = []
    for side, raw in zip(
        ("left", "center", "right"),
        (config.left, config.center, config.right),
    ):
        if raw is None:
            row.append(None)
            continue
        if isinstance(raw, LogoSlot):
            path = resolve_logo_slot(raw)
            if path is None and pending_logos:
                path = pending_logos.get(f"{prefix}.{side}")
            row.append(("logo", path, raw.width_mm))
            continue
        if not raw.text:
            row.append(None)
            continue
        text = resolve_text_slot(raw, recording)
        row.append(
            ("text", text, raw.font_size, raw.bold) if text else None
        )
    if not any(slot is not None for slot in row):
        return None
    return row


@dataclass
class _PageLayout:
    """Phase A result for one page: rendering ops plus chrome geometry.

    ``ops`` holds ``("line", ResolvedLine, QFont, bg_hex)``,
    ``("screenshot_row", pixmaps, cell_w, row_h)``,
    ``("text", str, QFont, color)``, ``("spacer", height_px)`` and
    ``("empty",)`` entries, replayed by :meth:`PreviewWidget._render_page`.
    """

    ops: list[tuple] = field(default_factory=list)
    content_top: int = 0
    content_h: int = 0
    has_header: bool = False
    has_footer: bool = False


@dataclass
class _ChromeMetrics:
    """Widget-free geometry for one header/footer band."""

    items: list[tuple | None]
    band_h: int
    y: int
    bg: str


class PreviewWidget(QWidget):
    """Renders a :class:`ResolvedExportDocument` on a PDF-like page.

    The document is wrapped in one or more white "page" frames sized
    from the configured :class:`PageConfig` (96 DPI, so A4 portrait is
    794x1123 px at 100%), stacked vertically on a grey desk inside a
    scroll area.  A zoom combo (Fit Width / 100% / Custom…) controls
    the on-screen scale; content that would overflow a page is wrapped
    onto a new page frame with a "— Page N —" break marker between
    frames.  It is a readable visual approximation — not WYSIWYG with
    the exporters.  Screenshots are shown as text hints only.

    With *auto_zoom_fallback* the widget may drop the initial
    "Fit Width" mode for "100%" on the first :meth:`set_document` when
    Fit Width would render the page below 0.5x (narrow embedded
    panels, e.g. the Layout Designer's preview column).  An explicit
    zoom pick by the user disables the fallback for that instance.
    """

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        page_config: PageConfig | None = None,
        auto_zoom_fallback: bool = False,
    ) -> None:
        super().__init__(parent)
        self._document: ResolvedExportDocument | None = None
        self._page_config = page_config if page_config is not None else PageConfig()
        # Set from the document's page config on every rebuild; the seed
        # keeps the attribute defined for a widget that never rebuilds.
        self._recording_gap_px = self._page_config.recording_gap_px
        self._auto_zoom_fallback = auto_zoom_fallback
        self._auto_zoom_applied = False
        self._user_chose_zoom = False
        self._pages: list[QFrame] = []
        self._page: QFrame | None = None
        # Global recording index -> set of measured page indices it touches.
        self._recording_pages: dict[int, set[int]] = {}
        # Phase A results: one measured layout per page (ops are replayed
        # by _render_page) and the subset currently materialised as widgets.
        self._layouts: list[_PageLayout] = []
        self._rendered_pages: set[int] = set()
        self._empty_document = True
        self._header_metrics: _ChromeMetrics | None = None
        self._footer_metrics: _ChromeMetrics | None = None
        # The current page's available content height while measuring.
        self._page_content_h: int = 0
        # Header/body source image sizes (path, mtime, size) -> px size,
        # read from the file header so measuring never decodes a pixmap.
        self._image_size_cache: dict[
            tuple[str, float, int], tuple[int, int] | None
        ] = {}
        self._header_row: _ChromeRow | None = None
        self._footer_row: _ChromeRow | None = None
        self._header_scope = "all"
        # Inline [Screenshot:N] rendering context: the layout's
        # screenshot sizing, and the recording the current body line
        # belongs to (None for header lines, which have no recording).
        self._screenshot_config = ScreenshotConfig()
        self._active_recording: ExportRecording | None = None
        # Optional background fills (None = no fill), re-read from the
        # document's page config on every rebuild: the page frame and
        # the header/footer bands.
        self._page_background: str | None = None
        self._header_background: str | None = None
        self._footer_background: str | None = None
        # Body family drives the standard chrome line height (the band
        # height a logo-only header must use).
        self._body_font_family: str = ""
        # Slot id -> source image path chosen but not yet copied to the
        # library by LayoutManager.save().
        self._pending_logos: dict[str, Path] = {}
        # Two-level image cache: full-resolution sources keyed by
        # (path, mtime, size) so a zoom change never re-decodes from
        # disk, and already-scaled pixmaps keyed by
        # (path, mtime, size, target_w, target_h) so revisiting a zoom
        # level is instant.  Byte budgets bound retained RGBA memory.
        self._source_cache: dict[tuple[str, float, int], QPixmap] = {}
        self._source_cache_bytes: int = 0
        self._source_cache_limit: int = 100 * 1024 * 1024  # 100 MB
        self._scaled_cache: dict[
            tuple[str, float, int, int, int], QPixmap
        ] = {}
        self._scaled_cache_bytes: int = 0
        self._scaled_cache_limit: int = 300 * 1024 * 1024  # 300 MB

        # The page metaphor: the page is always white with black text,
        # while the desk around it follows the active application theme.
        self._desk_color = (
            _DESK_DARK_COLOR
            if current_theme(QApplication.instance()) == "dark"
            else _DESK_COLOR
        )
        theme_notifier.theme_changed.connect(self.set_theme)

        # Coalesce rapid scrollbar moves (leading edge: the first move
        # renders immediately, the trailing timer catches the rest) and
        # rapid zoom changes (the first is applied at once, the rest are
        # folded into one rebuild when the user pauses).
        self._scroll_timer = QTimer(self)
        self._scroll_timer.setSingleShot(True)
        self._scroll_timer.setInterval(_SCROLL_DEBOUNCE_MS)
        self._scroll_timer.timeout.connect(self._apply_visible_pages)
        self._zoom_timer = QTimer(self)
        self._zoom_timer.setSingleShot(True)
        self._zoom_timer.setInterval(_ZOOM_DEBOUNCE_MS)
        self._zoom_timer.timeout.connect(self._rebuild)

        self._build_chrome()
        self._rebuild()

    def set_document(self, document: ResolvedExportDocument) -> None:
        """Replace the displayed document and rebuild the view."""
        self._document = document
        self._apply_auto_zoom_fallback()
        self._rebuild()

    def set_pending_logos(self, pending: dict[str, Path] | None) -> None:
        """Set or clear the mapping of slot_id -> source image path that
        the designer holds before LayoutManager.save() copies them.
        When a LogoSlot has logo_file=None but a matching slot_id exists
        in this mapping, render the source path instead of the 'missing
        logo' placeholder.  Passing None or {} clears the mapping."""
        self._pending_logos = dict(pending) if pending else {}
        self._rebuild()

    def set_page_config(self, page_config: PageConfig) -> None:
        """Replace the page geometry and re-lay-out the current document."""
        self._page_config = page_config
        self._rebuild()

    def set_theme(self, theme_name: str) -> None:
        """Adapt the desk around the page; the page itself never changes.

        White and Modern keep the original light-grey desk; Dark uses
        the app's dark window colour.  The page frame stays white with
        black text in every theme so the preview always matches the PDF.
        """
        self._desk_color = (
            _DESK_DARK_COLOR if theme_name == "dark" else _DESK_COLOR
        )
        self._apply_desk_style()

    # -- Chrome: toolbar, hint, scroll area, desk --------------------------

    def _build_chrome(self) -> None:
        """Build the fixed frame: zoom toolbar, hint, and scrolling desk."""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(
            _DESK_MARGIN_PX, _DESK_MARGIN_PX, _DESK_MARGIN_PX, _DESK_MARGIN_PX
        )
        layout.setSpacing(8)

        # --- Zoom toolbar ---
        toolbar = QHBoxLayout()
        self._zoom_combo = QComboBox(self)
        self._zoom_combo.setObjectName("zoomComboBox")
        self._zoom_combo.addItems([ZOOM_FIT_WIDTH, ZOOM_100, ZOOM_CUSTOM])
        self._zoom_combo.currentTextChanged.connect(self._on_zoom_changed)
        toolbar.addWidget(self._zoom_combo)

        self._zoom_spin = QSpinBox(self)
        self._zoom_spin.setObjectName("zoomSpin")
        self._zoom_spin.setRange(_CUSTOM_MIN_PCT, _CUSTOM_MAX_PCT)
        self._zoom_spin.setSingleStep(_CUSTOM_STEP_PCT)
        self._zoom_spin.setValue(100)
        self._zoom_spin.setSuffix("%")
        self._zoom_spin.valueChanged.connect(self._on_zoom_changed)
        self._zoom_spin.hide()  # only shown for "Custom…"
        toolbar.addWidget(self._zoom_spin)
        toolbar.addStretch()
        layout.addLayout(toolbar)

        # --- Narrow-window hint ---
        self._hint_label = QLabel(
            self.tr("Tip: maximize the window for a more accurate page preview."), self
        )
        self._hint_label.setObjectName("widthHint")
        self._hint_label.setStyleSheet("color: #6B7280; font-size: 11px;")
        layout.addWidget(self._hint_label)

        # --- Scrolling desk with the page column ---
        self._scroll = QScrollArea(self)
        self._scroll.setObjectName("pageScroll")
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QScrollArea.Shape.NoFrame)

        self._desk = QWidget(self._scroll)
        self._pages_box = QVBoxLayout(self._desk)
        self._pages_box.setContentsMargins(0, _DESK_MARGIN_PX, 0, _DESK_MARGIN_PX)
        self._pages_box.setSpacing(_DESK_MARGIN_PX)
        self._pages_box.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self._scroll.setWidget(self._desk)
        self._scroll.verticalScrollBar().valueChanged.connect(self._on_scroll)
        self._apply_desk_style()

        layout.addWidget(self._scroll, 1)
        self._hint_label.setVisible(self.width() < _NARROW_WIDTH_PX)

    def _apply_desk_style(self) -> None:
        """Paint the scroll area, its viewport and the desk with one colour."""
        self._scroll.setStyleSheet(
            f"QScrollArea {{ background-color: {self._desk_color}; border: none; }}"
        )
        self._scroll.viewport().setStyleSheet(
            f"background-color: {self._desk_color};"
        )
        self._desk.setStyleSheet(f"background-color: {self._desk_color};")

    # -- Page geometry ------------------------------------------------------

    def _base_page_size_px(self) -> tuple[int, int]:
        """The configured page's 96-DPI pixel size at 100% zoom."""
        return (
            max(1, round(_mm_to_px(self._page_config.width_mm))),
            max(1, round(_mm_to_px(self._page_config.height_mm))),
        )

    def _current_scale(self) -> float:
        """The on-screen scale factor for the current zoom mode."""
        mode = self._zoom_combo.currentText()
        if mode == ZOOM_100:
            return 1.0
        if mode == ZOOM_CUSTOM:
            return self._zoom_spin.value() / 100.0
        # Fit Width: fill the scroll viewport minus a small desk inset.
        available = self._scroll.viewport().width() - _FIT_WIDTH_INSET_PX
        if available <= 0:
            return 1.0  # not laid out yet (hidden / offscreen)
        base_width, _ = self._base_page_size_px()
        return max(_MIN_SCALE, min(_MAX_SCALE, available / base_width))

    # -- Zoom --------------------------------------------------------------

    def _on_zoom_changed(self, *_: object) -> None:
        """Re-apply the zoom: toggle the spin box and re-render pages.

        Leading-edge debounce: the first change rebuilds immediately so
        a single pick feels instant; further changes inside the
        :data:`_ZOOM_DEBOUNCE_MS` window are folded into one trailing
        rebuild, which is what spin-arrow stepping produces.
        """
        self._user_chose_zoom = True  # explicit pick disables auto-fallback
        self._zoom_spin.setVisible(self._zoom_combo.currentText() == ZOOM_CUSTOM)
        if not self._zoom_timer.isActive():
            self._rebuild()
        self._zoom_timer.start(_ZOOM_DEBOUNCE_MS)

    def _apply_auto_zoom_fallback(self) -> None:
        """On the first document, drop Fit Width if it would render tiny.

        Evaluated once, on the first :meth:`set_document` call: if the
        widget was constructed with *auto_zoom_fallback* and Fit Width
        would scale the page below 0.5x at its current width, silently
        switch the mode to "100%" instead.  Never applies after the
        user has picked a zoom mode explicitly.
        """
        if self._auto_zoom_applied:
            return
        self._auto_zoom_applied = True
        if (
            not self._auto_zoom_fallback
            or self._user_chose_zoom
            or self._zoom_combo.currentText() != ZOOM_FIT_WIDTH
            or self._current_scale() >= _AUTO_ZOOM_MIN_SCALE
        ):
            return
        # Block signals: the switch is ours, not a user pick.
        self._zoom_combo.blockSignals(True)
        self._zoom_combo.setCurrentText(ZOOM_100)
        self._zoom_combo.blockSignals(False)

    # -- Rebuild / pagination ----------------------------------------------

    def _rebuild(self) -> None:
        """Measure the document, then materialise only the visible pages.

        Phase A paginates without creating a single content widget:
        heights come from font metrics and image-header sizes, so a
        document with hundreds of screenshots decodes no pixmap and
        builds no QLabel until its page scrolls into view.  Phase B
        creates the fixed-size page frames (and their chrome) for every
        page, then renders just the pages overlapping the viewport.
        """
        # Blank the page column.  Scrollbar signals are blocked while the
        # range collapses: an asynchronous _on_scroll would otherwise see
        # a half-rebuilt page list and index past its end.
        scroll_bar = self._scroll.verticalScrollBar()
        scroll_bar.blockSignals(True)
        try:
            while self._pages_box.count():
                item = self._pages_box.takeAt(0)
                w = item.widget()
                if w is not None:
                    # Hide before scheduling deletion: setParent(None) would
                    # turn the page frame into a visible top-level window
                    # until deleteLater runs (white flash on every resize).
                    w.hide()
                    w.deleteLater()
                    # Flush just this widget's deferred delete so hidden
                    # stale pages do not linger as children of the desk.
                    QCoreApplication.sendPostedEvents(
                        w, QEvent.Type.DeferredDelete,
                    )
                del item
        finally:
            scroll_bar.blockSignals(False)
        self._pages = []
        self._layouts = []
        self._rendered_pages = set()
        self._recording_pages = {}
        self._cursor = 0

        # Page geometry for the current zoom.
        scale = self._current_scale()
        base_width, base_height = self._base_page_size_px()
        self._page_w = max(1, round(base_width * scale))
        self._page_h = max(1, round(base_height * scale))
        margin_top, margin_right, margin_bottom, margin_left = (
            self._page_config.effective_margins_mm()
        )
        self._margin_top_px = round(_mm_to_px(margin_top) * scale)
        self._margin_right_px = round(_mm_to_px(margin_right) * scale)
        self._margin_bottom_px = round(_mm_to_px(margin_bottom) * scale)
        self._margin_left_px = round(_mm_to_px(margin_left) * scale)
        self._content_w = max(
            1, self._page_w - self._margin_left_px - self._margin_right_px
        )
        self._content_h = max(
            1, self._page_h - self._margin_top_px - self._margin_bottom_px
        )
        self._scale = scale

        # Header/footer bands: resolved once per document
        # against the first recording, then drawn on every applicable page.
        doc = self._document
        header_cfg = doc.layout.header if doc is not None else None
        footer_cfg = doc.layout.footer if doc is not None else None
        first_rec = _first_recording(doc)
        self._header_row = _resolve_chrome_row(
            header_cfg, first_rec, "header", self._pending_logos,
        )
        self._footer_row = _resolve_chrome_row(
            footer_cfg, first_rec, "footer", self._pending_logos,
        )
        self._header_scope = (
            header_cfg.scope if header_cfg is not None else "all"
        )
        self._screenshot_config = (
            doc.layout.screenshot_config if doc is not None else ScreenshotConfig()
        )
        self._active_recording = None

        # Background colours: the document's page config wins when one
        # is loaded (it carries the layout being previewed); a bare
        # widget falls back to its own page config.
        bg_config = (
            doc.layout.page_config if doc is not None else self._page_config
        )
        self._page_background = _valid_hex(bg_config.page_background_color)
        self._header_background = _valid_hex(bg_config.header_background_color)
        self._footer_background = _valid_hex(bg_config.footer_background_color)
        self._text_background = _valid_hex(bg_config.text_background_color)
        self._show_header_background = _valid_hex(
            bg_config.show_header_background_color
        )
        # Inter-recording gap: the same PageConfig value the PDF uses as
        # the wrapper's bottom margin, so Preview and PDF agree.
        self._recording_gap_px = max(0, int(bg_config.recording_gap_px))
        self._body_font_family = bg_config.body_font or ""
        # Keep the effective page config for the flow helpers (they run
        # in _measure_content, outside this method's scope).
        self._flow_page_config = bg_config

        # Phase A: widget-free pagination.
        self._header_metrics = (
            self._measure_chrome_band(self._header_row, at_top=True)
            if self._header_row is not None
            else None
        )
        self._footer_metrics = (
            self._measure_chrome_band(self._footer_row, at_top=False)
            if self._footer_row is not None
            else None
        )
        self._empty_document = doc is None or not doc.show_sections
        self._layouts = [self._new_layout(1)]
        self._page_content_h = self._layouts[0].content_h
        if not self._empty_document:
            self._measure_content(scale)

        # Phase B: frames + chrome for every page, widgets for visible ones.
        self._build_pages()

    @property
    def _current_layout(self) -> _PageLayout:
        """The page layout phase A is currently appending ops to."""
        return self._layouts[-1]

    def _measure_content(self, scale: float) -> None:
        """Feed the document through the flow helpers in measure mode."""
        doc = self._document
        assert doc is not None
        sep = doc.separator

        marks_by_pos: dict[int, list] = {}
        for mark in doc.marks:
            marks_by_pos.setdefault(mark.before_recording, []).append(mark)

        def emit_marks(position: int) -> None:
            for mark in marks_by_pos.pop(position, []):
                self._flow_divider(mark, scale)

        next_recording_index = 0

        for section_idx, section in enumerate(doc.show_sections):
            # Separator between sections
            if section_idx > 0 and sep:
                self._flow_text(sep * 80, _make_qfont(None, scale=scale), color="#999999")

            # Marks before this show's first recording render before the header.
            emit_marks(next_recording_index)

            # Show header lines; the last one reads as the section title.
            # The show-header block uses the BODY font family (not the
            # chrome header face) at ``show_header_font_size_pt`` bold,
            # matching the PDF: the heavy ``header_font`` is reserved for
            # the page chrome band, so the title stays light even when
            # that face is very heavy.  Apply the SAME heavy-face rule the
            # PDF uses on the BODY family: a face Qt already reports as
            # bold must not get setBold(True), or it double-emboldens.
            header_family = _load_font(
                self._flow_page_config.body_font
                or self._flow_page_config.header_font
            )
            header_is_heavy = _is_heavy_font(header_family)
            header_size_pt = _normalise_header_size_pt(
                getattr(
                    self._flow_page_config, "show_header_font_size_pt", None
                )
            )
            for line_idx, line in enumerate(section.header_lines):
                font = _make_qfont(
                    None, fallback_size=header_size_pt, scale=scale
                )
                font.setFamily(header_family)
                if line_idx == len(section.header_lines) - 1 and not header_is_heavy:
                    font.setBold(True)
                self._flow_line(line, font, self._show_header_background)

            # Recordings
            for rec_idx, resolved_rec in enumerate(section.recordings):
                if rec_idx > 0:
                    self._flow_spacer(self._recording_gap_px)
                # Marks inside a show render between recordings.
                emit_marks(next_recording_index)
                global_rec_idx = next_recording_index
                page_before = len(self._layouts) - 1
                self._flow_recording(resolved_rec, scale)
                page_after = len(self._layouts) - 1
                self._recording_pages.setdefault(global_rec_idx, set()).update(
                    range(page_before, page_after + 1)
                )
                next_recording_index += 1

        emit_marks(next_recording_index)
        for position in sorted(marks_by_pos):
            emit_marks(position)

    # -- Phase B: frames, lazy page rendering ---------------------------------

    def _new_layout(self, page_no: int) -> _PageLayout:
        """Start a page layout with its chrome-reserved content geometry."""
        content_top = self._margin_top_px
        has_header = self._header_metrics is not None and (
            self._header_scope == "all" or page_no == 1
        )
        if has_header and self._header_metrics is not None:
            band = self._header_metrics
            wanted = band.y + band.band_h + _CHROME_CONTENT_GAP_PX
            if wanted > content_top:
                content_top = wanted
        return _PageLayout(
            content_top=content_top,
            content_h=max(1, self._page_h - content_top - self._margin_bottom_px),
            has_header=has_header,
            has_footer=self._footer_metrics is not None,
        )

    def _build_pages(self) -> None:
        """Create every page frame (and chrome), then render visible pages."""
        for index, layout in enumerate(self._layouts):
            if index:
                self._pages_box.addWidget(
                    self._make_page_break_marker(index + 1)
                )
            frame = self._create_page_frame(layout)
            self._pages_box.addWidget(frame)  # attach: reparents onto the desk
            self._pages.append(frame)
        self._page = self._pages[0] if self._pages else None
        self._render_visible_pages()

    def _create_page_frame(self, layout: _PageLayout) -> QFrame:
        """Create one fixed-size page frame with its header/footer bands."""
        page = QFrame()
        page.setObjectName("previewPage")
        page_bg = self._page_background or "#FFFFFF"
        page.setStyleSheet(
            "QFrame#previewPage {"
            f"  background-color: {page_bg};"
            f"  border: 1px solid {_PAGE_BORDER_COLOR};"
            "}"
        )
        page.setFixedSize(self._page_w, self._page_h)
        shadow = QGraphicsDropShadowEffect(page)
        shadow.setBlurRadius(30)
        shadow.setOffset(0, 2)
        shadow.setColor(QColor(0, 0, 0, 35))
        page.setGraphicsEffect(shadow)
        page_layout = QVBoxLayout(page)
        # Match the pagination cursor's inter-item gap.  _ROW_GAP_PX is
        # what the flow charges after every item and before a page break,
        # so the rendered spacing must be the same value or the preview
        # would silently draw more (or less) space than it measured.
        page_layout.setSpacing(_ROW_GAP_PX)
        # Qt order is left, top, right, bottom.  The top is the measured
        # content top, raised to clear an oversized header band.
        page_layout.setContentsMargins(
            self._margin_left_px,
            layout.content_top,
            self._margin_right_px,
            self._margin_bottom_px,
        )
        if layout.has_header and self._header_metrics is not None:
            self._draw_chrome_band(
                page, self._header_metrics, "previewChromeBand"
            )
        if layout.has_footer and self._footer_metrics is not None:
            self._draw_chrome_band(
                page, self._footer_metrics, "previewChromeFooter"
            )
        return page

    def _render_page(self, index: int) -> None:
        """Materialise the measured ops of one page as widgets."""
        if index in self._rendered_pages:
            return
        if index < 0 or index >= len(self._layouts):
            return
        page = self._pages[index]
        layout = self._layouts[index]
        if index == 0 and self._empty_document:
            self._add_empty_state(page)
            self._rendered_pages.add(index)
            return
        for op in layout.ops:
            kind = op[0]
            if kind == "line":
                _, line, font, bg_hex = op
                _render_line(page, line, font=font, bg_hex=bg_hex)
            elif kind == "text":
                _, text, font, color = op
                self._render_text(page, text, font, color)
            elif kind == "divider":
                _, text, font, bg_hex, color = op
                self._render_divider(page, text, font, bg_hex, color)
            elif kind == "spacer":
                self._render_spacer(page, op[1])
            elif kind == "screenshot_row":
                _, paths, cell_w, max_h = op
                self._render_screenshot_row(page, paths, cell_w, max_h)
        self._finish_page(page)
        self._rendered_pages.add(index)

    def _clear_page(self, index: int) -> None:
        """Drop one page's content widgets, keeping its frame, chrome and marker."""
        if index not in self._rendered_pages:
            return
        page = self._pages[index]
        layout = page.layout()
        if layout is not None:
            while layout.count():
                item = layout.takeAt(0)
                widget = item.widget()
                if widget is not None:
                    # Keep the child parented (setParent(None) makes it a
                    # top-level window) and hide it before deferred deletion.
                    widget.hide()
                    widget.deleteLater()
                    QCoreApplication.sendPostedEvents(
                        widget, QEvent.Type.DeferredDelete,
                    )
                del item
        self._rendered_pages.discard(index)

    def _page_offsets(self) -> list[int]:
        """Estimated y offset of each page frame inside the desk."""
        spacing = self._pages_box.spacing()
        y = self._pages_box.contentsMargins().top()
        offsets: list[int] = []
        for index in range(len(self._layouts)):
            if index:
                y += _PAGE_MARKER_H_PX + spacing
            offsets.append(y)
            y += self._page_h + spacing
        return offsets

    def _page_y_ranges(self) -> list[tuple[int, int]]:
        """Return ``(top, bottom)`` desk coordinates for each page."""
        ranges: list[tuple[int, int] | None] = []
        for page in self._pages:
            geom = page.geometry() if hasattr(page, "geometry") else None
            if geom is not None and geom.height() > 0:
                ranges.append((geom.y(), geom.y() + geom.height()))
            else:
                ranges.append(None)
        if any(r is None for r in ranges):
            offsets = self._page_offsets()
            page_h = getattr(self, "_page_h", 1) or 1
            for i, current in enumerate(ranges):
                if current is None:
                    y = offsets[i] if i < len(offsets) else 0
                    ranges[i] = (y, y + page_h)
        return [r for r in ranges if r is not None]

    def current_recording_index(self) -> int | None:
        """Global index of the first recording visible at the top of the
        scroll viewport.

        Returns ``None`` if the preview has no recordings or the visible
        pages have none.
        """
        if not self._recording_pages or not self._pages:
            return None
        desk_top = self._scroll.viewport().mapTo(self._desk, QPoint(0, 0)).y()
        ranges = self._page_y_ranges()
        if not ranges:
            return None
        page_index: int | None = None
        for idx, (top, bottom) in enumerate(ranges):
            if top <= desk_top < bottom:
                page_index = idx
                break
        if page_index is None:
            for idx, (top, _bottom) in enumerate(ranges):
                if top >= desk_top:
                    page_index = idx
                    break
        if page_index is None:
            return None
        for idx in range(page_index, len(ranges)):
            matching = [
                rec_idx
                for rec_idx, pages in self._recording_pages.items()
                if idx in pages
            ]
            if matching:
                return min(matching)
        return None

    def _visible_page_indices(self) -> set[int]:
        """Page indices inside the viewport, plus one page of overscan."""
        if not self._layouts:
            return set()
        viewport_h = self._scroll.viewport().height()
        if viewport_h <= 0:
            # Not laid out yet (hidden / offscreen): render the first
            # page and its neighbour so the top of the document is ready.
            return set(range(min(len(self._layouts), 2)))
        top = self._scroll.verticalScrollBar().value()
        bottom = top + viewport_h
        offsets = self._page_offsets()
        hit = {
            index for index, y in enumerate(offsets)
            if y < bottom and y + self._page_h > top
        }
        if not hit:
            hit = {0}
        low = max(0, min(hit) - _VISIBLE_OVERSCAN_PAGES)
        high = min(len(self._layouts) - 1, max(hit) + _VISIBLE_OVERSCAN_PAGES)
        return set(range(low, high + 1))

    def _apply_visible_pages(self) -> None:
        """Render entering pages and clear leaving ones."""
        if not self._layouts or len(self._pages) != len(self._layouts):
            return
        visible = self._visible_page_indices()
        for index in sorted(self._rendered_pages - visible):
            self._clear_page(index)
        for index in sorted(visible - self._rendered_pages):
            self._render_page(index)

    _render_visible_pages = _apply_visible_pages

    def _on_scroll(self, *_: object) -> None:
        """React to a scrollbar move, coalescing rapid repeats."""
        if not self._scroll_timer.isActive():
            self._apply_visible_pages()
        self._scroll_timer.start(_SCROLL_DEBOUNCE_MS)

    def _flow_line(
        self, line: ResolvedLine, font: QFont | None, bg_hex: str | None = None,
    ) -> None:
        """Add a resolved line to the current page, breaking if needed.

        A line carrying [Screenshot:N] elements is split into
        text runs and screenshot blocks, each rendered in turn.
        *bg_hex* is the global block background for the line's kind
        (show header vs body text) when the PageConfig sets one.
        """
        segments = _split_screenshot_segments(line)
        if len(segments) == 1 and segments[0][0] == "text":
            self._flow_text_line(segments[0][1], font, bg_hex)
            return
        for kind, payload in segments:
            if kind == "text":
                self._flow_text_line(payload, font, bg_hex)  # type: ignore[arg-type]
            else:
                self._flow_screenshot_element(payload)  # type: ignore[arg-type]

    def _flow_text_line(
        self, line: ResolvedLine, font: QFont | None, bg_hex: str | None = None,
    ) -> None:
        """Render a text-only resolved line as a single label."""
        text = "".join(elem.text for elem in line.elements)
        if font is None:
            font = _line_font(line, scale=self._scale)
        height = self._estimate_line_height(line, font)
        self._ensure_room(height)
        self._current_layout.ops.append(("line", line, font, bg_hex))
        self._cursor += height + _ROW_GAP_PX

    def _estimate_line_height(self, line: ResolvedLine, font: QFont) -> int:
        """Measured height of one text line, as the flow cursor charges it.

        No block-background padding is added.  The ``<div
        style="padding:8px 12px; margin:4px 0">`` wrapper (_block_bg_wrap)
        and the inline highlight ``<span>`` are both drawn INSIDE the label
        as rich text, and Qt's rich-text layout ignores div/span padding and
        margin, so they add NO height to the rendered label (verified with a
        fixed-width QLabel).  A previous version reserved a flat +24 px
        (block) / +12 px (inline highlight) per line, which over-charged
        every page by ~26 px per line: pagination believed a page was full
        after roughly half the lines it could really hold, leaving a huge
        blank band at the bottom of every page of a block-background
        document.
        """
        text = "".join(elem.text for elem in line.elements)
        return _estimate_height_px(text, font, self._content_w)

    def _evict_cache(
        self,
        cache: dict,
        bytes_attr: str,
        limit: int,
        keep_key: tuple,
    ) -> None:
        """FIFO-evict *cache* until its tracked bytes fit *limit*.

        The entry just inserted (*keep_key*) is never evicted, so a
        single image larger than the budget is still cached.
        """
        total = getattr(self, bytes_attr)
        while total > limit and len(cache) > 1:
            oldest_key = next(k for k in cache if k != keep_key)
            oldest = cache.pop(oldest_key)
            total -= oldest.width() * oldest.height() * 4
        setattr(self, bytes_attr, total)

    def _image_size(self, path: str) -> tuple[int, int] | None:
        """Read an image's pixel size from its header, cached per file state."""
        try:
            st = Path(path).stat()
        except OSError:
            return None
        key = (str(path), st.st_mtime, st.st_size)
        if key in self._image_size_cache:
            return self._image_size_cache[key]
        reader = QImageReader(str(path))
        size = reader.size()
        result = (
            (size.width(), size.height())
            if size.isValid() and size.width() > 0 and size.height() > 0
            else None
        )
        self._image_size_cache[key] = result
        return result

    def _scaled_image_size(
        self, path: str, max_w: int, max_h: int,
    ) -> tuple[int, int] | None:
        """Estimate the on-screen size of *path* fitted into a box."""
        size = self._image_size(path)
        if size is None:
            return None
        width, height = size
        factor = min(max_w / width, max_h / height)
        return max(1, round(width * factor)), max(1, round(height * factor))

    def _load_pixmap(self, path: str, max_w: int, max_h: int) -> QPixmap:
        """Load a pixmap scaled to fit ``max_w x max_h``, cached.

        Sources are cached by (path, mtime, size) and scaled pixmaps by
        (path, mtime, size, max_w, max_h).  A zoom change therefore
        re-scales from the in-memory source instead of re-decoding the
        file, and revisiting a zoom level is an instant cache hit.  A
        missing or unreadable file returns a null QPixmap.
        """
        try:
            st = Path(path).stat()
        except OSError:
            return QPixmap()
        path_key = (str(path), st.st_mtime, st.st_size)
        scaled_key = (path_key[0], path_key[1], path_key[2], max_w, max_h)
        cached = self._scaled_cache.get(scaled_key)
        if cached is not None:
            return cached

        source = self._source_cache.get(path_key)
        if source is None:
            source = QPixmap(str(path))
            if source.isNull():
                return source
            source_bytes = source.width() * source.height() * 4
            if source_bytes > self._source_cache_limit:
                logger.debug(
                    "Source pixmap '%s' needs %d bytes, above the %d-byte "
                    "source-cache limit; caching it anyway.",
                    path, source_bytes, self._source_cache_limit,
                )
            self._source_cache[path_key] = source
            self._source_cache_bytes += source_bytes
            self._evict_cache(
                self._source_cache, "_source_cache_bytes",
                self._source_cache_limit, path_key,
            )

        scaled = source.scaled(
            max(1, max_w), max(1, max_h),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        if scaled.isNull():
            scaled = source
        self._scaled_cache[scaled_key] = scaled
        self._scaled_cache_bytes += scaled.width() * scaled.height() * 4
        self._evict_cache(
            self._scaled_cache, "_scaled_cache_bytes",
            self._scaled_cache_limit, scaled_key,
        )
        return scaled

    def _flow_screenshot_element(self, elem: ResolvedElement) -> None:
        """Render one inline [Screenshot:N] block.

        Shows up to N of the active recording's screenshot paths sized
        from :class:`ScreenshotConfig`, padding with grey "no
        screenshot" placeholders when the recording has fewer (or none).
        Each row advances the pagination cursor like any other item.
        """
        n = int(elem.content)
        config = self._screenshot_config
        paths = (
            list(self._active_recording.screenshot_paths)
            if self._active_recording is not None
            else []
        )
        if n <= 0:
            return

        max_w = max(1, round(config.max_width_px * self._scale))
        max_h = max(1, round(config.max_height_px * self._scale))
        # Grid column count; configs predating photos_per_row
        # fall back to the documented default of 3.
        grid_cols = getattr(config, "photos_per_row", _SCREENSHOT_GRID_COLUMNS)
        cols = grid_cols if config.layout == "grid" else n
        cols = max(1, min(cols, n))
        # The configured gap (L15.9.3) is what the row layout uses, so
        # the cells are sized around it too.
        gap_px = config.spacing_px
        cell_w = max(
            1,
            min(
                max_w,
                (self._content_w - gap_px * (cols - 1)) // cols,
            ),
        )

        cells: list[str | None] = list(paths[:n])
        cells.extend([None] * (n - len(cells)))

        for row_start in range(0, len(cells), cols):
            chunk = cells[row_start:row_start + cols]
            heights: list[int] = []
            for path in chunk:
                if path is None:
                    heights.append(max_h)
                    continue
                size = self._scaled_image_size(path, cell_w, max_h)
                heights.append(size[1] if size is not None else max_h)
            row_h = max(1, max(heights))
            self._ensure_room(row_h + _ROW_GAP_PX)
            self._current_layout.ops.append(
                ("screenshot_row", chunk, cell_w, max_h)
            )
            self._cursor += row_h + _ROW_GAP_PX

    def _render_screenshot_row(
        self,
        page: QFrame,
        paths: list[str | None],
        cell_w: int,
        max_h: int,
    ) -> None:
        """Load and place one measured screenshot row (phase B)."""
        scaled: list[QPixmap | None] = []
        heights: list[int] = []
        for path in paths:
            if path is None:
                scaled.append(None)
                heights.append(max_h)
                continue
            pix = self._load_pixmap(path, cell_w, max_h)
            if pix.isNull():
                scaled.append(None)
                heights.append(max_h)
            else:
                scaled.append(pix)
                heights.append(pix.height())
        row_h = max(1, max(heights))
        self._add_screenshot_row(page, scaled, cell_w, row_h)

    def _add_screenshot_row(
        self,
        page: QFrame,
        scaled: list[QPixmap | None],
        cell_w: int,
        row_h: int,
    ) -> None:
        """Add one row of pixmap/placeholder labels to the current page.

        L15.9.3: ``spacing_px`` becomes the row layout's gap, a
        ``border_width_px > 0`` wraps every cell in a QFrame whose
        stylesheet draws the border (rounded when ``corner_radius_px >
        0``), and ``align`` positions the row inside the page column by
        moving the stretch to the opposite edge.  The radius is only
        ever applied together with a border: QSS cannot clip a QLabel's
        pixmap, so a borderless rounded frame would paint nothing.
        """
        config = self._screenshot_config
        # A cell is wrapped when it needs chrome: a stroked border, a
        # configured background fill, or both.
        wrap_cells = config.border_width_px > 0 or _valid_hex(
            getattr(config, "background_color", None)
        ) is not None
        row = QWidget()
        row.setObjectName("screenshotRow")
        row.setStyleSheet(
            "QWidget#screenshotRow { background-color: transparent; }"
        )
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.setSpacing(config.spacing_px)
        if config.align != "left":
            row_layout.addStretch()
        for pix in scaled:
            label = QLabel()
            label.setStyleSheet("background-color: transparent;")
            if pix is not None and not pix.isNull():
                label.setPixmap(pix)
                label.setFixedSize(pix.width(), pix.height())
            else:
                label.setObjectName("screenshotPlaceholder")
                label.setText(self.tr("no screenshot"))
                label.setAlignment(Qt.AlignmentFlag.AlignCenter)
                label.setWordWrap(True)
                label.setStyleSheet(
                    f"color: {_SCREENSHOT_PLACEHOLDER_COLOR};"
                    " background-color: transparent;"
                    f" border: 1px dashed {_SCREENSHOT_PLACEHOLDER_COLOR};"
                )
                label.setFixedSize(cell_w, row_h)
            if wrap_cells:
                row_layout.addWidget(self._wrap_screenshot_cell(label, config))
            else:
                row_layout.addWidget(label)
        if config.align != "right":
            row_layout.addStretch()
        page.layout().addWidget(row)  # type: ignore[union-attr]

    @staticmethod
    def _wrap_screenshot_cell(label: QLabel, config: ScreenshotConfig) -> QFrame:
        """Wrap *label* in a QFrame bordering/filling it per the config.

        The configured ``background_color`` (the fill behind the image)
        becomes the frame's background; without one the frame stays
        transparent, so a border-only cell looks unchanged.
        """
        frame = QFrame()
        frame.setObjectName("screenshotFrame")
        inner = QVBoxLayout(frame)
        inner.setContentsMargins(0, 0, 0, 0)
        inner.setSpacing(0)
        inner.addWidget(label)
        bg = (
            _valid_hex(getattr(config, "background_color", None))
            or "transparent"
        )
        style = (
            f"border: {config.border_width_px}px solid {config.border_color};"
            f" background-color: {bg};"
        )
        if config.corner_radius_px > 0:
            style += f" border-radius: {config.corner_radius_px}px;"
        frame.setStyleSheet(style)
        return frame

    def _flow_text(self, text: str, font: QFont, *, color: str | None = None) -> None:
        """Measure a plain label into the current page layout."""
        height = _estimate_height_px(text, font, self._content_w)
        self._ensure_room(height)
        self._current_layout.ops.append(("text", text, font, color))
        self._cursor += height + _ROW_GAP_PX

    def _render_text(
        self, page: QFrame, text: str, font: QFont, color: str | None,
    ) -> None:
        """Replay one measured plain label onto *page*."""
        label = QLabel(text)
        label.setWordWrap(True)
        label.setFont(font)
        label.setStyleSheet(
            f"color: {color or '#000000'}; background-color: transparent;"
        )
        page.layout().addWidget(label)  # type: ignore[union-attr]

    def _flow_divider(self, mark, scale: float) -> None:
        """Measure a divider/chapter mark as a full-width shaded label.

        Both kinds share the block+background look; a chapter uses
        ``chapter_header_style`` (default 16 pt bold) so it reads bigger
        than a divider (``divider_header_style``, default 14 pt bold).
        """
        is_chapter = getattr(mark, "kind", "divider") == "chapter"
        doc = self._document
        layout = doc.layout if doc is not None else None
        if is_chapter:
            style = getattr(layout, "chapter_header_style", None)
            fallback = 16
        else:
            style = getattr(layout, "divider_header_style", None)
            fallback = 14
        color: str | None = None
        if style is not None:
            color = _valid_hex(getattr(style, "color", None))
        # Same font resolution as the PDF exporter: body_font family via
        # _load_font, the kind's default size, bold unless a style
        # explicitly says otherwise, and the style's italic flag.
        font = _make_qfont(style, fallback_size=fallback, scale=scale)
        if style is None:
            font.setBold(True)
        page_config = (
            doc.layout.page_config if doc is not None else self._page_config
        )
        font.setFamily(_load_font(page_config.body_font))
        bg_hex = self._show_header_background or "#CCCCCC"
        # The divider renders with a QLabel STYLESHEET "padding: 8px 12px"
        # (unlike the block-bg div, which Qt ignores), so its rendered
        # height is the text plus 8px top + 8px bottom = 16px.
        height = _estimate_height_px(mark.text, font, self._content_w) + 16
        self._ensure_room(height)
        self._current_layout.ops.append(
            ("divider", mark.text, font, bg_hex, color)
        )
        self._cursor += height + _ROW_GAP_PX

    def _render_divider(
        self,
        page: QFrame,
        text: str,
        font: QFont,
        bg_hex: str,
        color: str | None,
    ) -> None:
        """Replay a divider mark onto *page* as a shaded text line."""
        label = QLabel(text)
        label.setWordWrap(True)
        label.setFont(font)
        label.setStyleSheet(
            f"color: {color or '#000000'}; background-color: {bg_hex};"
            " padding: 8px 12px;"
        )
        page.layout().addWidget(label)  # type: ignore[union-attr]

    def _flow_spacer(self, height_px: int) -> None:
        """Measure a fixed-height spacer into the current page layout."""
        height = max(1, round(height_px * self._scale))
        self._ensure_room(height)
        self._current_layout.ops.append(("spacer", height))
        self._cursor += height + _ROW_GAP_PX

    def _render_spacer(self, page: QFrame, height: int) -> None:
        """Replay one measured spacer onto *page*."""
        spacer = QLabel("")
        spacer.setFixedHeight(height)
        spacer.setStyleSheet("background-color: transparent;")
        page.layout().addWidget(spacer)  # type: ignore[union-attr]

    def _flow_recording(self, resolved_rec: ResolvedRecording, scale: float) -> None:
        """Render a single recording's body lines.

        Screenshots render inline wherever the layout
        places a [Screenshot:N] token; there is no trailing count hint.
        """
        self._active_recording = resolved_rec.recording
        for line in resolved_rec.lines:
            self._flow_line(line, None, self._text_background)
        self._active_recording = None

    def _ensure_room(self, item_height: int) -> None:
        """Start a new measured page when *item_height* would overflow the page."""
        if self._cursor == 0 or self._cursor + item_height + _ROW_GAP_PX <= self._page_content_h:
            return
        self._layouts.append(self._new_layout(len(self._layouts) + 1))
        self._page_content_h = self._layouts[-1].content_h
        self._cursor = 0

    def _finish_page(self, page: QFrame | None = None) -> None:
        """Pad out the completed page's leftover height.

        Content stacks from the top of the page's content area; with
        nothing to absorb the surplus, the layout hands the entire
        remaining height to the content widgets themselves, so the
        line label grows to the full content height — and any
        background painted on it (the propagated desk colour behind a
        highlighted run) stretches with it.  The spacer is
        horizontally Fixed so it takes none of the labels' width and
        keeps the text wrapping unchanged; vertically it is Expanding,
        so every flowed item stays at the height Qt computed for its
        own text.
        """
        target = page if page is not None else self._page
        layout = target.layout() if target is not None else None
        if layout is not None:
            layout.addSpacerItem(
                QSpacerItem(0, 0, QSizePolicy.Fixed, QSizePolicy.Expanding)
            )

    def _measure_chrome_band(
        self, slots: _ChromeRow, *, at_top: bool,
    ) -> _ChromeMetrics | None:
        """Measure one header/footer band without creating widgets.

        Returns ``None`` when the row has no drawable slot.  The metrics
        carry resolved items (text fonts / logo pixmaps), band height, y
        position and background so every frame can draw the same band.

        The band height is the tallest of the standard text line (body
        font at 10 pt), any larger text slot, and a logo at its
        configured width (capped at half the page), plus padding.  The
        logo keeps the user's `width_mm`; the band grows around it.
        """
        # item = ("text", label_text, font) | ("missing", label_text, font)
        #      | ("logo", pixmap)
        items: list[tuple | None] = []
        text_heights: list[int] = []
        logo_heights: list[int] = []
        for slot in slots:
            if slot is None:
                items.append(None)
                continue
            kind = slot[0]
            if kind == "text":
                _, text, font_size, bold = slot
                font = QFont()
                font.setPointSizeF(font_size * self._scale)
                font.setBold(bold)
                items.append(("text", text, font))
                text_heights.append(QFontMetrics(font).height())
                continue
            # ("logo", path | None, width_mm): scale to the target px
            # width (mm→px × zoom), aspect preserved.
            _, path, width_mm = slot
            # Width cap: half the page, so a panoramic logo can never run
            # across the page.
            target_w = min(
                max(1, round(_mm_to_px(width_mm) * self._scale)),
                max(1, self._page_w // 2),
            )
            pixmap = QPixmap()
            if path is not None:
                try:
                    loaded = self._load_pixmap(
                        str(path), target_w, 10**6,
                    )
                    if not loaded.isNull():
                        pixmap = loaded
                except Exception:
                    pixmap = QPixmap()      # unreadable → placeholder
            if not pixmap.isNull():
                items.append(("logo", pixmap))
                logo_heights.append(pixmap.height())
                continue
            font = QFont()
            font.setItalic(True)
            font.setPointSizeF(_CHROME_MISSING_FONT_PT * self._scale)
            items.append(("missing", "missing logo", font))
            text_heights.append(QFontMetrics(font).height())
        if not text_heights and not logo_heights:
            return None  # no band created — caller sees no overlap

        # The standard text line is the floor.  A logo keeps the user's
        # configured width (already capped at half the page when the
        # pixmap was loaded) and its height comes from the aspect ratio,
        # so the band grows around it rather than shrinking it to the
        # text line.
        standard_font = QFont(self._body_font_family)
        standard_font.setPointSizeF(_CHROME_STANDARD_PT * self._scale)
        standard_h = QFontMetrics(standard_font).height()
        text_h = max([standard_h, *text_heights])

        # Fixed band height: the tallest of the text line and the logos,
        # plus 3px padding above/below.  It never shrinks a logo below
        # its configured width.
        content_h = max([text_h, *logo_heights])
        band_h = content_h + _CHROME_BAND_PADDING_PX
        if at_top:
            # Fixed 20px top margin: breathing room between the page top
            # and the header band (instead of centering on margin midline).
            y = _CHROME_TOP_MARGIN_PX
        else:
            y = min(
                self._page_h - band_h,
                round(self._page_h - self._margin_bottom_px / 2 - band_h / 2),
            )

        band_bg = (
            self._header_background if at_top else self._footer_background
        )
        return _ChromeMetrics(
            items=items, band_h=band_h, y=y, bg=band_bg or "#FFFFFF",
        )

    def _draw_chrome_band(
        self, page: QFrame, metrics: _ChromeMetrics, object_name: str,
    ) -> None:
        """Draw a measured header/footer band inside *page*'s margin area.

        Absolutely positioned — not part of the page's content layout.
        The header sits at a fixed ``_CHROME_TOP_MARGIN_PX`` from the
        page top; the footer is centred on the bottom-margin midline.
        Slot anchors: left at the left margin,
        centre on the page centre, right ending at the right margin.

        Text slots become full-cell labels; logo slots
        become fixed-size pixmap labels placed with the same x/y math
        as the PDF, converted to pixels.  A logo whose file is missing
        or unreadable falls back to a small grey italic "missing logo"
        placeholder — rendering never raises and never blocks.
        """
        band = QWidget(page)
        band.setObjectName(object_name)
        # Plain QWidget ignores a stylesheet background unless it is told
        # to draw a styled background.  Without this the configured band
        # colour never reaches the screen.
        band.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        band.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        # The band is page chrome: it spans the full page width and owns
        # a fixed height so its fill cannot shrink to the text bounding
        # box or be stretched by the page layout.
        band.setFixedWidth(self._page_w)
        band.setFixedHeight(metrics.band_h)
        band.move(0, metrics.y)
        # The configured layout colour, falling back to page white when
        # the band has no background of its own.
        band.setStyleSheet(
            f"QWidget {{ background-color: {metrics.bg}; }}"
        )

        anchors = (
            (
                self._margin_left_px,
                max(1, self._page_w - self._margin_left_px),
                Qt.AlignmentFlag.AlignLeft,
            ),
            (0, self._page_w, Qt.AlignmentFlag.AlignHCenter),
            (
                0,
                max(1, self._page_w - self._margin_right_px),
                Qt.AlignmentFlag.AlignRight,
            ),
        )
        for index, (item, (x, w, alignment)) in enumerate(zip(metrics.items, anchors)):
            if item is None:
                continue
            kind = item[0]
            if kind == "logo":
                pixmap: QPixmap = item[1]
                pw, ph = pixmap.width(), pixmap.height()
                if index == 0:              # left: at the left margin
                    logo_x = self._margin_left_px
                elif index == 1:            # centre: on the page centre
                    logo_x = round((self._page_w - pw) / 2)
                else:                       # right: ends at the right margin
                    logo_x = self._page_w - self._margin_right_px - pw
                label = QLabel(band)
                label.setPixmap(pixmap)
                label.setScaledContents(True)
                label.setFixedSize(pw, ph)
                # The band is centred on the margin midline, so centring
                # the label inside it IS the PDF's y = y_center − h/2.
                label.move(logo_x, (metrics.band_h - ph) // 2)
                continue
            text, font = item[1], item[2]
            label = QLabel(text, band)
            label.setFont(font)
            label.setAlignment(alignment | Qt.AlignmentFlag.AlignVCenter)
            # The page is always white paper, so real band text is always
            # black.  A transparent background lets the band's own fill
            # show instead of the label painting a palette box.
            # Missing-logo placeholders keep their grey to stay visible
            # as a warning rather than as real content.
            color = (
                _CHROME_MISSING_COLOR
                if kind == "missing"
                else "#000000"
            )
            label.setStyleSheet(
                f"color: {color}; background-color: transparent;"
            )
            label.setGeometry(x, 0, w, metrics.band_h)

    @staticmethod
    def _make_page_break_marker(page_number: int) -> QWidget:
        """A horizontal rule interrupted by a centered '— Page N —' label."""
        row = QWidget()
        row.setObjectName("pageBreakMarker")
        row.setStyleSheet(
            "QWidget#pageBreakMarker { background-color: transparent; }"
        )
        layout = QHBoxLayout(row)
        layout.setContentsMargins(48, 0, 48, 0)
        left = QFrame()
        left.setFixedHeight(1)
        left.setStyleSheet("background-color: #D1D5DB;")
        right = QFrame()
        right.setFixedHeight(1)
        right.setStyleSheet("background-color: #D1D5DB;")
        label = QLabel(f"\u2014 Page {page_number} \u2014")
        label.setStyleSheet(
            "color: #9CA3AF; font-size: 9px; background-color: transparent;"
        )
        layout.addWidget(left, 1)
        layout.addWidget(label)
        layout.addWidget(right, 1)
        return row

    def _add_empty_state(self, parent: QWidget) -> None:
        """Show a centered empty-state message inside *parent*'s page."""
        spacer_top = QLabel("")
        spacer_top.setFixedHeight(max(1, round(40 * self._scale)))
        spacer_top.setStyleSheet("background-color: transparent;")
        parent.layout().addWidget(spacer_top)  # type: ignore[union-attr]

        msg = QLabel(self.tr("No recordings yet. Click + Add Recording to start."))
        msg.setObjectName("emptyState")
        msg.setAlignment(Qt.AlignmentFlag.AlignCenter)
        msg.setWordWrap(True)
        msg.setStyleSheet(
            "color: #000000; background-color: transparent;"
        )
        parent.layout().addWidget(msg)  # type: ignore[union-attr]

        spacer_bottom = QLabel("")
        spacer_bottom.setFixedHeight(max(1, round(40 * self._scale)))
        spacer_bottom.setStyleSheet("background-color: transparent;")
        parent.layout().addWidget(spacer_bottom)  # type: ignore[union-attr]

    # -- Resize -------------------------------------------------------------

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt API)
        """Toggle the narrow-window hint and re-apply Fit Width zoom."""
        super().resizeEvent(event)
        if not hasattr(self, "_hint_label"):
            return  # fired mid-__init__ before the chrome was built
        self._hint_label.setVisible(self.width() < _NARROW_WIDTH_PX)
        # Fit Width scales with the available width; 100%/Custom do not.
        if self._zoom_combo.currentText() == ZOOM_FIT_WIDTH:
            self._rebuild()

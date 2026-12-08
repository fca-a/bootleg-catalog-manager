"""Layout-based XLSX exporter.

Consumes a :class:`ResolvedExportDocument` and produces an XLSX file
with one row per recording and one column per archival field.

Public API
----------
- :func:`export_layout_xlsx` — the single entry point.

The XLSX is a data table, not a visual replica of the PDF. Each
recording contributes one row; screenshots are listed as file paths in
a dedicated column (not embedded as images), because Excel cells and
embedded pictures do not paginate, and the PDF is the format meant for
visual presentation.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from bootleg_catalog.models.resolved_export import ResolvedExportDocument


class LayoutXLSXExportError(Exception):
    """Raised when the layout XLSX export fails."""


# ---------------------------------------------------------------------------
# Page setup (best effort)
# ---------------------------------------------------------------------------

_EXCEL_PAPER_SIZE: dict[str, int] = {"A4": 9, "Letter": 1, "A3": 8}
_MM_PER_INCH = 25.4


def _apply_page_setup(ws, page_config) -> None:
    """Seed the worksheet's print setup from *page_config*.

    Excel has no concept of pages until printing, so this only sets
    orientation, paper size, and margins — the content itself is NOT
    paginated here.
    """
    ws.page_setup.orientation = page_config.orientation
    ws.page_setup.paperSize = _EXCEL_PAPER_SIZE.get(page_config.page_size, 9)

    from openpyxl.worksheet.page import PageMargins

    top, right, bottom, left = page_config.effective_margins_mm()
    ws.page_margins = PageMargins(
        left=left / _MM_PER_INCH,
        right=right / _MM_PER_INCH,
        top=top / _MM_PER_INCH,
        bottom=bottom / _MM_PER_INCH,
    )


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------

def _validate_screenshots(
    screenshot_paths_by_recording: dict[str, list[str]],
) -> None:
    """Raise LayoutXLSXExportError if any screenshot file is missing."""
    missing: list[str] = []
    for paths in screenshot_paths_by_recording.values():
        for p in paths:
            if not Path(p).is_file():
                missing.append(p)
    if missing:
        names = "\n".join(f"  {p}" for p in missing)
        raise LayoutXLSXExportError(
            f"Screenshot file(s) not found ({len(missing)}):\n{names}"
        )


def _validate_destination(path: Path) -> None:
    """Raise LayoutXLSXExportError if destination already exists."""
    if path.exists():
        raise LayoutXLSXExportError(
            f"File already exists: {path}\n"
            "Delete it first or choose a different name."
        )


# ---------------------------------------------------------------------------
# Column definition
# ---------------------------------------------------------------------------

# (attribute name on ExportRecording, column header)
_FIELDS: list[tuple[str, str]] = [
    ("show", "Show"),
    ("date", "Date"),
    ("year", "Year"),
    ("venue", "Venue"),
    ("location", "Location"),
    ("country", "Country"),
    ("tour", "Tour"),
    ("master", "Master"),
    ("quality", "Quality"),
    ("source", "Source"),
    ("generation", "Generation"),
    ("type", "Type"),
    ("audio_source", "Audio Source"),
    ("video_source", "Video Source"),
    ("trade_status", "Trade Status"),
    ("trade_status_date", "Trade Status Date"),
    ("trade_rule", "Trade Rule"),
    ("cast", "Cast"),
    ("notes", "Notes"),
    ("description", "Description"),
]

_SCREENSHOT_HEADER = "Screenshots (paths)"


# ---------------------------------------------------------------------------
# Style helpers
# ---------------------------------------------------------------------------

def _header_font():
    from openpyxl.styles import Font
    return Font(name="Segoe UI", size=10, bold=True, color="FFFFFF")


def _header_fill():
    from openpyxl.styles import PatternFill
    return PatternFill(
        start_color="1F4E78", end_color="1F4E78", fill_type="solid",
    )


def _body_font():
    from openpyxl.styles import Font
    return Font(name="Segoe UI", size=10)


def _header_alignment():
    from openpyxl.styles import Alignment
    return Alignment(horizontal="center", vertical="center", wrap_text=True)


def _body_alignment():
    from openpyxl.styles import Alignment
    return Alignment(horizontal="left", vertical="top", wrap_text=True)


def _thin_border():
    from openpyxl.styles import Border, Side
    side = Side(style="thin", color="D9D9D9")
    return Border(left=side, right=side, top=side, bottom=side)


def _thin_header_border():
    from openpyxl.styles import Border, Side
    side = Side(style="thin", color="B4C6E7")
    return Border(left=side, right=side, top=side, bottom=side)


# ---------------------------------------------------------------------------
# Row construction
# ---------------------------------------------------------------------------

def _format_value(value) -> str:
    """Convert an archival field value to a display string."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    return str(value)


def _lines_to_text(resolved_rec) -> str:
    """Join the recording's resolved body lines into a single string."""
    parts = []
    for line in resolved_rec.lines:
        text = "".join(elem.text for elem in line.elements)
        if text:
            parts.append(text)
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Column width heuristic
# ---------------------------------------------------------------------------

def _autosize_columns(ws, headers: list[str], rows: list[list[str]]) -> None:
    """Set each column width based on the longest cell content.

    Clamped between 12 and 50 characters so the sheet stays readable
    regardless of field content.
    """
    from openpyxl.utils import get_column_letter

    for col_idx, header in enumerate(headers, start=1):
        width = max(len(header), 12)
        for row in rows:
            value = row[col_idx - 1]
            longest_line = max(
                (len(line) for line in value.splitlines()), default=0,
            )
            if longest_line > width:
                width = longest_line
        ws.column_dimensions[get_column_letter(col_idx)].width = min(
            width + 2, 50,
        )


# ---------------------------------------------------------------------------
# Main export function
# ---------------------------------------------------------------------------

def export_layout_xlsx(
    document: ResolvedExportDocument,
    output_path: str | Path,
    *,
    screenshot_paths_by_recording: dict[str, list[str]] | None = None,
) -> Path:
    """Generate an XLSX from a fully-resolved export document.

    The output is a single flat table: one header row, one row per
    recording. Columns are the archival fields, a "Layout" column with
    the resolved body text, and a "Screenshots" column listing file
    paths. Shows with no recordings still get a row so the show name is
    not lost.

    Parameters
    ----------
    document:
        The resolved document (already resolved by LayoutResolver).
    output_path:
        Destination for the XLSX file.
    screenshot_paths_by_recording:
        Optional mapping of ``recording.source_path`` → list of
        screenshot file paths. When provided, each recording's
        screenshots are listed (one path per line) in the final
        column. Files are validated for existence but not embedded.

    Returns
    -------
    Path
        Absolute path of the created XLSX.

    Raises
    ------
    LayoutXLSXExportError
        If validation fails or generation errors.
    """
    from openpyxl import Workbook
    from openpyxl.utils import get_column_letter

    output = Path(output_path)

    # --- Validate ---
    _validate_destination(output)
    if screenshot_paths_by_recording:
        _validate_screenshots(screenshot_paths_by_recording)

    # --- Build the rows ---
    headers: list[str] = [header for _attr, header in _FIELDS]
    headers.append("Layout")
    headers.append(_SCREENSHOT_HEADER)

    rows: list[list[str]] = []
    for section in document.show_sections:
        show_name = section.show_name or ""
        if not section.recordings:
            # Empty show: single row with the show name, other cells blank.
            row = [""] * (len(_FIELDS) + 1)
            row[0] = show_name
            row.append("")
            rows.append(row)
            continue
        for resolved_rec in section.recordings:
            source_path = resolved_rec.recording.source_path
            screenshots = (screenshot_paths_by_recording or {}).get(
                source_path, [],
            )
            recording = resolved_rec.recording
            row: list[str] = []
            for attr, _header in _FIELDS:
                if attr == "show":
                    # Prefer the recording-level show, fall back to section name.
                    row.append(
                        _format_value(recording.show) or show_name
                    )
                else:
                    row.append(
                        _format_value(getattr(recording, attr, None))
                    )
            row.append(_lines_to_text(resolved_rec))
            row.append("\n".join(screenshots))
            rows.append(row)

    # --- Build workbook ---
    wb = Workbook()
    ws = wb.active
    ws.title = "Catalog"
    _apply_page_setup(ws, document.layout.page_config)

    # Header row
    header_font = _header_font()
    header_fill = _header_fill()
    header_alignment = _header_alignment()
    header_border = _thin_header_border()
    for col_idx, header in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=col_idx, value=header)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = header_alignment
        cell.border = header_border

    # Data rows
    body_font = _body_font()
    body_alignment = _body_alignment()
    body_border = _thin_border()
    for row_idx, row_values in enumerate(rows, start=2):
        for col_idx, value in enumerate(row_values, start=1):
            cell = ws.cell(row=row_idx, column=col_idx, value=value)
            cell.font = body_font
            cell.alignment = body_alignment
            cell.border = body_border

    # Column widths
    _autosize_columns(ws, headers, rows)

    # Freeze header row + auto-filter
    ws.freeze_panes = "A2"
    if rows:
        ws.auto_filter.ref = (
            f"A1:{get_column_letter(len(headers))}{len(rows) + 1}"
        )

    # --- Save via temp file (atomic) ---
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        tmp_fd, tmp_path = tempfile.mkstemp(
            suffix=".xlsx", dir=str(output.parent),
        )
        try:
            os.close(tmp_fd)
            wb.save(tmp_path)
            Path(tmp_path).replace(output)
        except Exception:
            try:
                Path(tmp_path).unlink(missing_ok=True)
            except OSError:
                pass
            raise
    except LayoutXLSXExportError:
        raise
    except Exception as exc:
        raise LayoutXLSXExportError(
            f"Failed to generate XLSX: {exc}"
        ) from exc

    return output.resolve()

"""Layout-based DOCX exporter.

Consumes a :class:`ResolvedExportDocument` and produces a Word ``.docx``
file with the document title, per-show headers, styled body paragraphs,
optional page header/footer text, and page breaks between shows.

This first version is intentionally a **simplified** rendition of the
PDF: it carries text and per-run styling only.  Screenshots and the grey
background bands are not included yet (P4b).  The UI warns the user
before invoking this exporter for that reason.

Public API
----------
- :func:`export_layout_docx` — the single entry point.
"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

from docx import Document
from docx.shared import Inches, Pt, RGBColor

from bootleg_catalog.models.resolved_export import ResolvedExportDocument


class LayoutDOCXExportError(Exception):
    """Raised when the layout DOCX export fails."""


_MM_PER_INCH = 25.4
_DEFAULT_FONT = "Segoe UI"
_BODY_FONT_SIZE_PT = 10
_SECTION_HEADER_SIZE_PT = 13
_FONT_FILE_SUFFIXES = {".ttf", ".otf", ".ttc"}
_HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")


# ---------------------------------------------------------------------------
# Helpers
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
        Accepted for signature parity with the PDF/XLSX exporters.  It is
        intentionally ignored in this phase (screenshots land in P4b).

    Returns
    -------
    Path
        Absolute path of the created DOCX.

    Raises
    ------
    LayoutDOCXExportError
        If validation fails or generation errors.
    """
    del screenshot_paths_by_recording  # reserved for P4b

    output = Path(output_path)
    _validate_destination(output)

    layout = document.layout
    page_config = layout.page_config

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

    # --- Page header / footer text ---
    header_text = _slot_text(getattr(layout, "header", None))
    footer_text = _slot_text(getattr(layout, "footer", None))
    for section in doc.sections:
        if header_text:
            section.header.paragraphs[0].text = header_text
        if footer_text:
            section.footer.paragraphs[0].text = footer_text

    # --- Show sections ---
    sections = document.show_sections
    for index, section in enumerate(sections):
        if index > 0 and document.separator:
            doc.add_paragraph(document.separator)

        # Show header (bold, 13 pt)
        header_run = doc.add_paragraph().add_run(_section_header_text(section))
        header_run.bold = True
        header_run.font.size = Pt(_SECTION_HEADER_SIZE_PT)

        # Recordings
        for resolved_rec in section.recordings:
            for line in resolved_rec.lines:
                paragraph = doc.add_paragraph()
                for elem in line.elements:
                    if elem.kind == "screenshot":
                        continue
                    run = paragraph.add_run(elem.text)
                    _apply_run_style(run, elem.style)
            # Visual gap between recordings.
            doc.add_paragraph()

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

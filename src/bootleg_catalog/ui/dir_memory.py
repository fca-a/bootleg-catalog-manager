"""Per-action memory for the last-used file-dialog directory.

Each picker uses a stable key so one action's directory never leaks into
another's.  The values live in :class:`AppSettings.last_dirs` and are
persisted with the rest of the settings.

A file picker passes the chosen file path: the remembered directory is
its parent.  A directory picker passes ``is_dir=True`` so the chosen
folder itself is remembered.  Empty or ``None`` paths are ignored.
"""

from __future__ import annotations

from pathlib import Path

from bootleg_catalog.core.settings_service import load_settings, save_settings

ADD_VIDEO = "add_video"
ADD_AUDIO = "add_audio"
ADD_SCREENSHOT = "add_screenshot"
SAVE_SESSION = "save_session"
OPEN_SESSION = "open_session"
EXPORT_PDF = "export_pdf"
EXPORT_XLSX = "export_xlsx"
EXPORT_DOCX = "export_docx"
DEBUG_REPORT = "debug_report"
LAYOUT_SAVE = "layout_save"
LAYOUT_OPEN = "layout_open"
LAYOUT_LOGO = "layout_logo"

KNOWN_KEYS = frozenset(
    {
        ADD_VIDEO,
        ADD_AUDIO,
        ADD_SCREENSHOT,
        SAVE_SESSION,
        OPEN_SESSION,
        EXPORT_PDF,
        EXPORT_XLSX,
        EXPORT_DOCX,
        DEBUG_REPORT,
        LAYOUT_SAVE,
        LAYOUT_OPEN,
        LAYOUT_LOGO,
    }
)


def last_dir(key: str) -> str:
    """Return the remembered directory for *key*, or ``""`` when unset."""
    if key not in KNOWN_KEYS:
        return ""
    return load_settings().last_dirs.get(key, "")


def remember_dir(
    key: str,
    path: str | None,
    *,
    is_dir: bool = False,
) -> None:
    """Remember the directory of *path* for *key*.

    A file path stores its parent directory; ``is_dir=True`` (or an
    existing directory path) stores the path itself.  Unknown keys and
    empty/``None`` paths are no-ops.
    """
    if key not in KNOWN_KEYS or not path:
        return
    candidate = Path(path)
    directory = candidate if is_dir or candidate.is_dir() else candidate.parent
    settings = load_settings()
    settings.last_dirs[key] = str(directory)
    save_settings(settings)

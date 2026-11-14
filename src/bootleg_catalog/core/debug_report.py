"""Pure builder for the Help -> Generate Debug Report JSON.

Collects the facts a bug report needs — app version, the global
settings, the active layout, every session recording's source path and
audio flag, and the two file locations (``settings.json`` and the
session ``.bootleg``) — into one indented JSON document.

Pure by design: nothing is read from or written to disk here; the
caller passes every value in and writes the returned text wherever the
user chooses.  That keeps the report logic testable without touching
the real ``app_data_dir()``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable


def build_debug_report(
    version: str,
    settings: Any,
    layout: Any,
    recordings: Iterable[Any],
    settings_path: str | Path,
    session_path: str | Path | None,
) -> str:
    """Serialize the debug facts as JSON text (``indent=2``).

    Parameters
    ----------
    version:
        App version string (``bootleg_catalog.__version__``).
    settings:
        ``AppSettings`` — embedded via its ``to_dict()``.
    layout:
        ``LayoutModel`` — embedded via its ``to_dict()``.
    recordings:
        The session's recordings; each contributes
        ``{"source_path", "is_audio"}``.
    settings_path:
        Location of ``settings.json``.
    session_path:
        Location of the open ``.bootleg`` file, or ``None`` when the
        session has never been saved (reported as ``"unsaved"``).

    Returns
    -------
    str
        The JSON text; writing it to disk is the caller's job.
    """
    return json.dumps(
        {
            "app_version": version,
            "settings": settings.to_dict(),
            "layout": layout.to_dict(),
            "recordings": [
                {
                    "source_path": rec.source_path,
                    "is_audio": bool(rec.is_audio),
                }
                for rec in recordings
            ],
            "settings_path": str(settings_path),
            "session_path": (
                str(session_path) if session_path is not None else "unsaved"
            ),
        },
        indent=2,
    )

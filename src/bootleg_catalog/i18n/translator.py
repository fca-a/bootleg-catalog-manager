"""Qt translation installer for the application UI.

English is the source language and is never shipped as a compiled
catalogue; the translator is a no-op for it and for any missing ``.qm``.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QTranslator
from PySide6.QtWidgets import QApplication


def install_translator(app: QApplication, language: str) -> None:
    """Install the compiled catalogue for *language* on *app*.

    No-op for English (the source language) and when the matching
    ``.qm`` file has not been built.  The translator is kept alive on
    the application instance so Python does not garbage-collect it.
    """
    if language in ("", "en") or language is None:
        return

    qm = Path(__file__).parent / f"bootleg_catalog_{language}.qm"
    if not qm.is_file():
        return

    translator = QTranslator(app)
    if not translator.load(str(qm)):
        return
    app.installTranslator(translator)
    app._bootleg_translator = translator  # keep a reference alive

from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QInputDialog, QMessageBox

from bootleg_catalog.app.application import BootlegCatalogApplication
from bootleg_catalog.core.export_session_service import (
    ExportSessionService,
    ExportSessionServiceError,
)
from bootleg_catalog.core.layout_manager import default_layout
from bootleg_catalog.core.recent_sessions import RecentSessions
from bootleg_catalog.core.session_store import SessionStoreError, evict_cache
from bootleg_catalog.core.settings_service import AppSettings, load_settings
from bootleg_catalog.ui.dialogs.ffmpeg_setup_dialog import FFmpegSetupDialog
from bootleg_catalog.ui.dialogs.layout_designer_dialog import LayoutDesignerDialog
from bootleg_catalog.ui.dialogs.session_chooser_dialog import SessionChooserDialog
from bootleg_catalog.ui.dialogs.startup_chooser_dialog import StartupChooserDialog
from bootleg_catalog.ui.export_preview_window import ExportPreviewWindow
from bootleg_catalog.ui.theme import apply_theme
from bootleg_catalog.utils.ffmpeg import (
    FFmpegError,
    FFprobeError,
    resolve_ffmpeg,
    resolve_ffprobe,
)
from bootleg_catalog.utils.logging import get_logger, setup_logging


def main(argv: list[str] | None = None) -> int:
    setup_logging()
    logger = get_logger()
    args = sys.argv if argv is None else argv
    app = BootlegCatalogApplication(args)
    # Non-Windows platforms use Fusion so dialog buttons follow the
    # cross-platform order.  Windows keeps its native style and order.
    if sys.platform != "win32":
        app.setStyle("Fusion")
    settings = load_settings()
    # Saved UI language — installed before any window is constructed.
    # The switch is restart-only: no dynamic retranslation.
    from bootleg_catalog.i18n.translator import install_translator
    install_translator(app, settings.language)
    # Saved theme — applied before any window (startup dialogs included).
    apply_theme(app, settings.theme)

    # First-run FFmpeg check.  Runs after the theme so the setup dialog
    # inherits it, and before the chooser/window that may need FFmpeg.
    _check_ffmpeg_setup(settings)

    # Drop screenshot-cache directories left behind by past
    # sessions.  No session is open yet, so keep_paths is None; this is
    # the only sanctioned call site — never evict while a session is
    # open, because loaded recordings resolve their embedded
    # screenshots from this cache.  evict_cache never raises.
    evicted = evict_cache()
    if evicted:
        logger.info("Evicted %d stale screenshot cache directories", evicted)

    result = _resolve_startup_session()
    if result is None:
        logger.info("Startup cancelled")
        return 0
    service, initial_path = result

    window = ExportPreviewWindow(service, initial_path=initial_path)
    window.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    window.show()
    logger.info("Application started")
    return app.exec()


def _check_ffmpeg_setup(settings: AppSettings) -> None:
    """Offer the first-run setup dialog only when a tool is missing.

    Resolution honours the explicit settings paths, ``FFMPEG_PATH`` /
    ``FFPROBE_PATH``, ``PATH`` and the OS fallback locations.  A
    configured-but-broken explicit path is a Settings problem, not a
    first-run setup problem: those errors surface when the feature is
    used, so the dialog is reserved for tools that are not configured
    at all.
    """
    missing = False
    try:
        resolve_ffmpeg(settings.ffmpeg_path or None)
    except FFmpegError:
        missing = not settings.ffmpeg_path
    try:
        resolve_ffprobe(settings.ffprobe_path or None)
    except FFprobeError:
        missing = missing or not settings.ffprobe_path
    if not missing:
        return
    FFmpegSetupDialog(settings).exec()


def _resolve_startup_session() -> tuple[ExportSessionService, Path | None] | None:
    """Run the chooser chain; ``None`` means the user cancelled startup.

    A failed NEW/CONTINUE attempt (designer or name cancelled, load
    error) loops back to the chooser instead of exiting.  Settings are
    read once before the loop; the configured ffprobe path (empty
    string treated as unset) is passed to both branches.
    """
    ffprobe_path = load_settings().ffprobe_path or None
    while True:
        chooser = StartupChooserDialog()
        if chooser.exec() != QDialog.DialogCode.Accepted or chooser.choice is None:
            return None
        if chooser.choice == StartupChooserDialog.NEW:
            result = _start_new_session(ffprobe_path)
        else:
            result = _continue_recent_session(ffprobe_path)
        if result is not None:
            return result


def _start_new_session(
    ffprobe_path: str | None,
) -> tuple[ExportSessionService, Path | None] | None:
    designer = LayoutDesignerDialog(default_layout(), library_mode=False)
    if designer.exec() != QDialog.DialogCode.Accepted or designer.result_layout is None:
        return None
    layout = designer.result_layout

    name, ok = QInputDialog.getText(
        None, "Session Name", "Display name:", text="Untitled",
    )
    if not ok or not name.strip():
        return None

    service = ExportSessionService(layout, ffprobe_path=ffprobe_path)
    service.set_display_name(name.strip())
    service.mark_clean()
    return service, None


def _continue_recent_session(
    ffprobe_path: str | None,
) -> tuple[ExportSessionService, Path | None] | None:
    recents = RecentSessions()
    chooser = SessionChooserDialog(recents)
    if chooser.exec() != QDialog.DialogCode.Accepted or chooser.selected_path is None:
        return None
    path = Path(chooser.selected_path)

    service = ExportSessionService(default_layout(), ffprobe_path=ffprobe_path)
    try:
        service.load(path)
    except (SessionStoreError, ExportSessionServiceError) as exc:
        QMessageBox.warning(None, "Open Error", str(exc))
        return None

    service.mark_clean()
    recents.add(service.display_name, path)
    return service, path


if __name__ == "__main__":
    raise SystemExit(main())

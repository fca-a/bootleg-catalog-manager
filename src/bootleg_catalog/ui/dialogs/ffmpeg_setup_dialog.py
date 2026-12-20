"""First-run FFmpeg/FFprobe setup dialog.

Shown at startup only when neither executable can be resolved from the
saved settings, environment variables, PATH or the OS-specific fallback
locations.  The user can open the download page, locate the executables
on disk (saved to :class:`AppSettings`), or continue without them —
FFmpeg-dependent features then report their own errors when used.
"""

from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from bootleg_catalog.core.settings_service import AppSettings, save_settings
from bootleg_catalog.ui.screen_fit import clamp_to_screen
from bootleg_catalog.utils.ffmpeg import (
    FFmpegError,
    FFprobeError,
    resolve_ffmpeg,
    resolve_ffprobe,
)

_WINDOWS_DOWNLOAD_URL = "https://www.gyan.dev/ffmpeg/builds/"
_MACOS_DOWNLOAD_URL = "https://evermeet.cx/ffmpeg/"
_LINUX_DOWNLOAD_URL = "https://ffmpeg.org/download.html#build-linux"


def download_url(platform: str | None = None) -> str:
    """The recommended FFmpeg build page for *platform* (or the host)."""
    platform = sys.platform if platform is None else platform
    if platform == "win32":
        return _WINDOWS_DOWNLOAD_URL
    if platform == "darwin":
        return _MACOS_DOWNLOAD_URL
    return _LINUX_DOWNLOAD_URL


class FFmpegSetupDialog(QDialog):
    """Help the user install or locate FFmpeg and FFprobe."""

    def __init__(
        self, settings: AppSettings, parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._settings = settings
        self._configured = False

        self.setWindowTitle(self.tr("FFmpeg not found"))
        self.setModal(True)
        self.setMinimumWidth(520)

        layout = QVBoxLayout(self)

        self._message = QLabel(self.tr(
            "FFmpeg and FFprobe are required to read media metadata and "
            "generate screenshots. They were not found on your system."
        ))
        self._message.setWordWrap(True)
        layout.addWidget(self._message)

        self._status = QLabel("")
        self._status.setWordWrap(True)
        self._status.setObjectName("ffmpegStatus")
        self._status.hide()
        layout.addWidget(self._status)

        button_row = QHBoxLayout()
        self._download_btn = QPushButton(self.tr("Download FFmpeg"))
        self._download_btn.clicked.connect(self._on_download)
        button_row.addWidget(self._download_btn)

        self._locate_btn = QPushButton(self.tr("Locate FFmpeg\u2026"))
        self._locate_btn.clicked.connect(self._on_locate)
        button_row.addWidget(self._locate_btn)
        layout.addLayout(button_row)

        footer = QHBoxLayout()
        footer.addStretch()
        self._continue_btn = QPushButton(self.tr("Continue without FFmpeg"))
        self._continue_btn.clicked.connect(self.accept)
        footer.addWidget(self._continue_btn)

        self._ok_btn = QPushButton(self.tr("OK"))
        self._ok_btn.setDefault(True)
        self._ok_btn.setEnabled(False)
        self._ok_btn.clicked.connect(self.accept)
        footer.addWidget(self._ok_btn)
        layout.addLayout(footer)

        clamp_to_screen(self)

    # -- Public state (used by tests and the startup check) ----------------

    @property
    def configured(self) -> bool:
        """True once both executables were located and verified."""
        return self._configured

    @property
    def settings(self) -> AppSettings:
        """The settings object, updated after a successful Locate."""
        return self._settings

    # -- Actions -----------------------------------------------------------

    def _on_download(self) -> None:
        """Open the platform's FFmpeg build page, then explain next steps."""
        QDesktopServices.openUrl(QUrl(download_url()))
        QMessageBox.information(
            self,
            self.tr("Download FFmpeg"),
            self.tr(
                "Download and extract the FFmpeg archive, then either add "
                "its bin folder to your system PATH or use \"Locate "
                "FFmpeg\u2026\" to select the ffmpeg and ffprobe executables."
            ),
        )

    def _on_locate(self) -> None:
        """Ask for the executables, persist them, then verify resolution."""
        selected, _ = QFileDialog.getOpenFileName(
            self, self.tr("Select the FFmpeg executable"), "",
        )
        if not selected:
            return

        picked = Path(selected)
        is_probe = picked.stem.lower().startswith("ffprobe")
        ffmpeg = picked if not is_probe else self._sibling(picked, "ffmpeg")
        ffprobe = picked if is_probe else self._sibling(picked, "ffprobe")

        if ffmpeg is None:
            ffmpeg = self._ask_for("ffmpeg")
        if ffprobe is None:
            ffprobe = self._ask_for("ffprobe")
        if ffmpeg is None and ffprobe is None:
            self._show_error(
                self.tr("No executable was selected. Please try again.")
            )
            self._locate_btn.setEnabled(True)
            return

        self._settings = replace(
            self._settings,
            ffmpeg_path=str(ffmpeg) if ffmpeg is not None
            else self._settings.ffmpeg_path,
            ffprobe_path=str(ffprobe) if ffprobe is not None
            else self._settings.ffprobe_path,
        )
        save_settings(self._settings)
        self._verify()

    def _ask_for(self, exe_name: str) -> Path | None:
        """Ask for the missing sibling executable; None when cancelled."""
        selected, _ = QFileDialog.getOpenFileName(
            self,
            self.tr("Select the {name} executable").format(name=exe_name),
            "",
        )
        return Path(selected) if selected else None

    @staticmethod
    def _sibling(picked: Path, exe_name: str) -> Path | None:
        """Find *exe_name* next to *picked* (same directory, same suffix)."""
        candidate = picked.with_name(exe_name + picked.suffix)
        return candidate if candidate.is_file() else None

    def _verify(self) -> None:
        """Re-run resolution; confirm success or show an inline error."""
        try:
            resolve_ffmpeg(self._settings.ffmpeg_path or None)
            resolve_ffprobe(self._settings.ffprobe_path or None)
        except (FFmpegError, FFprobeError) as exc:
            self._show_error(str(exc))
            self._locate_btn.setEnabled(True)
            return

        self._configured = True
        self._status.setStyleSheet("color: #15803D;")
        self._status.setText(self.tr("FFmpeg configured successfully."))
        self._status.show()
        self._locate_btn.setEnabled(False)
        self._ok_btn.setEnabled(True)

    def _show_error(self, message: str) -> None:
        """Show the failure inline in red so the dialog stays usable."""
        self._status.setStyleSheet("color: #B91C1C;")
        self._status.setText(message)
        self._status.show()

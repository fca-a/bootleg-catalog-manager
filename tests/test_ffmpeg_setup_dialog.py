"""Tests for the first-run FFmpeg setup dialog and startup check."""

from __future__ import annotations

import os
from unittest.mock import patch

import pytest

from PySide6.QtWidgets import QApplication

from bootleg_catalog.app.main import _check_ffmpeg_setup
from bootleg_catalog.core.settings_service import AppSettings
from bootleg_catalog.ui.dialogs.ffmpeg_setup_dialog import (
    FFmpegSetupDialog,
    download_url,
)
from bootleg_catalog.utils.ffmpeg import FFmpegError


@pytest.fixture
def qt_app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


class TestStartupCheck:
    def test_dialog_shown_when_ffmpeg_missing(self, qt_app) -> None:
        """A failed resolution with no explicit path opens the setup dialog."""
        with (
            patch(
                "bootleg_catalog.app.main.resolve_ffmpeg",
                side_effect=FFmpegError("missing"),
            ),
            patch(
                "bootleg_catalog.app.main.resolve_ffprobe",
                return_value="/usr/bin/ffprobe",
            ),
            patch("bootleg_catalog.app.main.FFmpegSetupDialog") as dialog_cls,
        ):
            _check_ffmpeg_setup(AppSettings())

        dialog_cls.assert_called_once()
        dialog_cls.return_value.exec.assert_called_once()

    def test_dialog_not_shown_when_both_resolve(self, qt_app) -> None:
        """Both executables resolving means no dialog at all."""
        with (
            patch(
                "bootleg_catalog.app.main.resolve_ffmpeg",
                return_value="/usr/bin/ffmpeg",
            ),
            patch(
                "bootleg_catalog.app.main.resolve_ffprobe",
                return_value="/usr/bin/ffprobe",
            ),
            patch("bootleg_catalog.app.main.FFmpegSetupDialog") as dialog_cls,
        ):
            _check_ffmpeg_setup(AppSettings())

        dialog_cls.assert_not_called()


class TestLocateExecutables:
    def test_locate_persists_paths(self, qt_app, tmp_path) -> None:
        """Picking ffmpeg saves it and auto-detects its ffprobe sibling."""
        ffmpeg = tmp_path / "ffmpeg.exe"
        ffprobe = tmp_path / "ffprobe.exe"
        ffmpeg.touch()
        ffprobe.touch()
        dialog = FFmpegSetupDialog(AppSettings())

        with (
            patch(
                "bootleg_catalog.ui.dialogs.ffmpeg_setup_dialog."
                "QFileDialog.getOpenFileName",
                return_value=(str(ffmpeg), ""),
            ),
            patch(
                "bootleg_catalog.ui.dialogs.ffmpeg_setup_dialog.save_settings"
            ) as save,
            patch(
                "bootleg_catalog.ui.dialogs.ffmpeg_setup_dialog."
                "resolve_ffmpeg",
                return_value=str(ffmpeg),
            ),
            patch(
                "bootleg_catalog.ui.dialogs.ffmpeg_setup_dialog."
                "resolve_ffprobe",
                return_value=str(ffprobe),
            ),
        ):
            dialog._on_locate()

        save.assert_called_once()
        saved = save.call_args.args[0]
        assert saved.ffmpeg_path == str(ffmpeg)
        assert saved.ffprobe_path == str(ffprobe)
        assert dialog.configured is True

    def test_download_url_per_os(self) -> None:
        """Each platform gets its recommended build page."""
        assert download_url("win32") == "https://www.gyan.dev/ffmpeg/builds/"
        assert download_url("darwin") == "https://evermeet.cx/ffmpeg/"
        assert (
            download_url("linux")
            == "https://ffmpeg.org/download.html#build-linux"
        )

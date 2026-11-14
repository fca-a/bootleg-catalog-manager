"""Tests for the pure Debug Report builder (Help -> Generate Debug Report)."""

from __future__ import annotations

import json
from pathlib import Path

from bootleg_catalog.core.debug_report import build_debug_report
from bootleg_catalog.core.layout_manager import default_layout
from bootleg_catalog.core.settings_service import AppSettings
from bootleg_catalog.models.export_recording import ExportRecording


def test_build_debug_report_contains_expected_keys(tmp_path: Path) -> None:
    """The report embeds version, settings, layout, recordings and paths."""
    settings = AppSettings(
        ffmpeg_path="C:/tools/ffmpeg.exe",
        ffprobe_path="C:/tools/ffprobe.exe",
    )
    layout = default_layout()
    recordings = [
        ExportRecording(source_path="C:/media/video.mkv", video_codec="h264"),
        ExportRecording(
            source_path="C:/media/album",
            is_audio=True,
            audio_codec="flac",
            tracks=("C:/media/album/01.flac",),
        ),
    ]
    settings_path = tmp_path / "settings.json"
    session_path = tmp_path / "show.bootleg"

    report = build_debug_report(
        version="1.1.2",
        settings=settings,
        layout=layout,
        recordings=recordings,
        settings_path=settings_path,
        session_path=session_path,
    )

    data = json.loads(report)
    assert data["app_version"] == "1.1.2"
    assert data["settings"] == settings.to_dict()
    assert data["layout"] == layout.to_dict()
    assert data["recordings"] == [
        {"source_path": "C:/media/video.mkv", "is_audio": False},
        {"source_path": "C:/media/album", "is_audio": True},
    ]
    assert data["settings_path"] == str(settings_path)
    assert data["session_path"] == str(session_path)
    # json.dumps(..., indent=2) — one key per line, two-space indent.
    assert '\n  "app_version"' in report

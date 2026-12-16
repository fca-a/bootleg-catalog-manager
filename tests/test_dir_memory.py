"""Tests for per-action last-used directory memory."""

from __future__ import annotations

from unittest.mock import patch

from bootleg_catalog.core import settings_service
from bootleg_catalog.ui import dir_memory


def _isolate_settings(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(settings_service, "app_data_dir", lambda: tmp_path)


def test_remember_file_stores_parent_directory(tmp_path, monkeypatch) -> None:
    _isolate_settings(tmp_path, monkeypatch)
    video = tmp_path / "rips" / "movie.mkv"
    video.parent.mkdir()

    dir_memory.remember_dir(dir_memory.ADD_VIDEO, str(video))

    assert dir_memory.last_dir(dir_memory.ADD_VIDEO) == str(video.parent)


def test_unknown_key_returns_empty_string(tmp_path, monkeypatch) -> None:
    _isolate_settings(tmp_path, monkeypatch)

    assert dir_memory.last_dir("unknown_key") == ""


def test_empty_and_none_paths_are_noops(tmp_path, monkeypatch) -> None:
    _isolate_settings(tmp_path, monkeypatch)
    with patch.object(dir_memory, "save_settings") as save:
        dir_memory.remember_dir(dir_memory.ADD_VIDEO, "")
        dir_memory.remember_dir(dir_memory.ADD_VIDEO, None)

    save.assert_not_called()
    assert dir_memory.last_dir(dir_memory.ADD_VIDEO) == ""


def test_keys_are_independent(tmp_path, monkeypatch) -> None:
    _isolate_settings(tmp_path, monkeypatch)
    audio = tmp_path / "audio" / "track.mp3"
    export = tmp_path / "exports" / "out.pdf"
    audio.parent.mkdir()
    export.parent.mkdir()

    dir_memory.remember_dir(dir_memory.ADD_AUDIO, str(audio))
    dir_memory.remember_dir(dir_memory.EXPORT_PDF, str(export))

    assert dir_memory.last_dir(dir_memory.ADD_AUDIO) == str(audio.parent)
    assert dir_memory.last_dir(dir_memory.EXPORT_PDF) == str(export.parent)
    assert dir_memory.last_dir(dir_memory.ADD_VIDEO) == ""

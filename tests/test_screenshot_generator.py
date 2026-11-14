"""Tests for the FFmpeg screenshot generator core (L15.9.2, bugs A/D)."""

from __future__ import annotations

import hashlib
import random
from pathlib import Path
from unittest.mock import patch

import pytest

from bootleg_catalog.core.screenshot_generator import (
    ScreenshotError,
    ScreenshotPlan,
    _screenshot_dir,
    cleanup_orphaned_screenshot_dirs,
    generate_screenshots,
    generate_screenshots_for_recording,
    random_timestamps,
)
from bootleg_catalog.models.export_recording import ExportRecording
from bootleg_catalog.utils.ffmpeg import ProbeResult


def _hash16(path: Path) -> str:
    """The 16-char directory name the generator derives from a source.

    Deliberately re-implements the spec formula (SHA-256 of the
    resolved path, first 16 hex chars) instead of trusting the private
    helper everywhere, so these tests pin the contract.
    """
    return hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()[:16]


@pytest.fixture()
def fake_app_data(tmp_path: Path) -> Path:
    """Redirect app_data_dir() into tmp_path.

    Generated stills now live under the per-user app-data directory;
    tests must never touch the real one.
    """
    root = tmp_path / "appdata"
    root.mkdir()
    with patch(
        "bootleg_catalog.core.screenshot_generator.app_data_dir",
        return_value=root,
    ):
        yield root


# ---------------------------------------------------------------------------
# random_timestamps
# ---------------------------------------------------------------------------


class TestRandomTimestamps:
    def test_five_picks_inside_the_5_95_percent_window(self) -> None:
        """Five random picks on an hour, inside 5–95% of the runtime."""
        timestamps = random_timestamps(3600, 5)

        assert len(timestamps) == 5
        assert all(isinstance(ts, float) for ts in timestamps)
        assert timestamps[0] >= 180.0    # 5% of 3600
        assert timestamps[-1] <= 3420.0  # 95% of 3600

    def test_zero_duration_raises_screenshot_error(self) -> None:
        """No duration means nothing to seek into."""
        with pytest.raises(ScreenshotError):
            random_timestamps(0, 5)

    def test_zero_count_raises_value_error(self) -> None:
        """A count below 1 is a caller bug, hence ValueError."""
        with pytest.raises(ValueError):
            random_timestamps(3600, 0)

    def test_one_random_timestamp_per_window_segment(self) -> None:
        """Bug D: one pick per 1/5 slice of the 5–95% window."""
        timestamps = random_timestamps(3600, 5)

        slice_width = 3240.0 / 5  # 95% - 5% of 3600
        for index, ts in enumerate(timestamps):
            low = 180.0 + index * slice_width
            assert low <= ts <= low + slice_width

    def test_two_runs_with_different_seeds_differ(self) -> None:
        """Bug D: each run draws fresh values (different seed, different
        output — same-input runs are random, so the seeds make this
        deterministic instead of flaky)."""
        random.seed(20261014)
        first = random_timestamps(3600, 5)
        random.seed(20261015)
        second = random_timestamps(3600, 5)

        assert first != second


# ---------------------------------------------------------------------------
# generate_screenshots
# ---------------------------------------------------------------------------


class TestGenerateScreenshots:
    def test_one_ffmpeg_call_per_timestamp(
        self, tmp_path: Path, fake_app_data: Path,
    ) -> None:
        """Three timestamps -> three subprocess calls, each -ss its own."""
        video = tmp_path / "concert.mkv"
        plan = ScreenshotPlan((10.0, 20.0, 30.0))

        with patch(
            "bootleg_catalog.core.screenshot_generator.subprocess.run",
        ) as mock_run:
            mock_run.return_value.returncode = 0
            mock_run.return_value.stderr = ""
            result = generate_screenshots(video, plan)

        assert mock_run.call_count == 3
        for call, timestamp in zip(
            mock_run.call_args_list, (10.0, 20.0, 30.0),
        ):
            cmd = call.args[0]
            ss_index = cmd.index("-ss")
            assert cmd[ss_index + 1] == str(timestamp)
        assert len(result) == 3

    def test_existing_output_refuses_before_running_ffmpeg(
        self, tmp_path: Path, fake_app_data: Path,
    ) -> None:
        """overwrite=False raises before any process is spawned."""
        video = tmp_path / "concert.mkv"
        plan = ScreenshotPlan((10.0,))
        existing = _screenshot_dir(video) / "01.jpg"
        existing.parent.mkdir(parents=True, exist_ok=True)
        existing.write_bytes(b"already here")

        with patch(
            "bootleg_catalog.core.screenshot_generator.subprocess.run",
        ) as mock_run:
            with pytest.raises(ScreenshotError):
                generate_screenshots(video, plan, overwrite=False)

        mock_run.assert_not_called()


# ---------------------------------------------------------------------------
# generate_screenshots_for_recording (Bug A: multi-part auto generation)
# ---------------------------------------------------------------------------


class TestGenerateScreenshotsForRecording:
    """Auto generation spans both parts of a multi-part recording."""

    @staticmethod
    def _two_part(tmp_path: Path) -> tuple[Path, Path, ExportRecording]:
        part1 = tmp_path / "concert.mkv"
        part2 = tmp_path / "concert2.mkv"
        recording = ExportRecording(
            source_path=str(part1),
            parts=(str(part1), str(part2)),
            duration=7200.0,  # aggregate: part1 3600 + part2 3600
        )
        return part1, part2, recording

    def test_single_part_recording_behaves_as_before(
        self, tmp_path: Path, fake_app_data: Path,
    ) -> None:
        """1 part: same file, same seeded plan, no probing (regression)."""
        video = tmp_path / "concert.mkv"
        recording = ExportRecording(source_path=str(video), duration=3600.0)

        random.seed(4242)
        expected = random_timestamps(3600, 3)
        random.seed(4242)
        with patch(
            "bootleg_catalog.core.screenshot_generator.subprocess.run",
        ) as mock_run, patch(
            "bootleg_catalog.core.screenshot_generator.probe",
        ) as mock_probe:
            mock_run.return_value.returncode = 0
            mock_run.return_value.stderr = ""
            written = generate_screenshots_for_recording(recording, 3)

        mock_probe.assert_not_called()
        assert mock_run.call_count == 3
        for call, timestamp in zip(mock_run.call_args_list, expected):
            cmd = call.args[0]
            assert cmd[cmd.index("-i") + 1] == str(video)
            assert cmd[cmd.index("-ss") + 1] == str(timestamp)
        assert all(Path(p).parent == _screenshot_dir(video) for p in written)

    def test_two_part_splits_counts_and_runs_part1_then_part2(
        self, tmp_path: Path, fake_app_data: Path,
    ) -> None:
        """5 frames -> 3 from part 1 then 2 from part 2; probe once each."""
        part1, part2, recording = self._two_part(tmp_path)

        with patch(
            "bootleg_catalog.core.screenshot_generator.subprocess.run",
        ) as mock_run, patch(
            "bootleg_catalog.core.screenshot_generator.probe",
        ) as mock_probe:
            mock_run.return_value.returncode = 0
            mock_run.return_value.stderr = ""
            mock_probe.return_value = ProbeResult(duration=3600.0)
            generate_screenshots_for_recording(recording, 5)

        assert mock_run.call_count == 5
        sources = [
            call.args[0][call.args[0].index("-i") + 1]
            for call in mock_run.call_args_list
        ]
        assert sources == [str(part1)] * 3 + [str(part2)] * 2
        # Each part is re-probed exactly once, with its own path.
        assert sorted(
            [call.args[0] for call in mock_probe.call_args_list]
        ) == sorted([str(part1), str(part2)])

    def test_two_part_outputs_split_across_the_two_hash_dirs(
        self, tmp_path: Path, fake_app_data: Path,
    ) -> None:
        """Part 1 frames under part 1's hash dir; part 2 restarts at 01
        under its own."""
        part1, part2, recording = self._two_part(tmp_path)

        with patch(
            "bootleg_catalog.core.screenshot_generator.subprocess.run",
        ) as mock_run, patch(
            "bootleg_catalog.core.screenshot_generator.probe",
        ) as mock_probe:
            mock_run.return_value.returncode = 0
            mock_run.return_value.stderr = ""
            mock_probe.return_value = ProbeResult(duration=3600.0)
            written = generate_screenshots_for_recording(recording, 5)

        assert [Path(p).name for p in written] == [
            "01.jpg",
            "02.jpg",
            "03.jpg",
            "01.jpg",
            "02.jpg",
        ]
        assert all(
            Path(p).parent == _screenshot_dir(part1) for p in written[:3]
        )
        assert all(
            Path(p).parent == _screenshot_dir(part2) for p in written[3:]
        )


# ---------------------------------------------------------------------------
# App-data storage location and cleanup
# ---------------------------------------------------------------------------


class TestAppDataScreenshotStorage:
    """Stills live under ``app_data_dir()/screenshots/<hash>/NN.jpg``."""

    def test_outputs_land_under_app_data_not_beside_the_media(
        self, tmp_path: Path, fake_app_data: Path,
    ) -> None:
        """<hash>/NN.jpg under app data; the media folder gains nothing."""
        media = tmp_path / "media"
        media.mkdir()
        video = media / "concert.mkv"
        video.write_bytes(b"fake video")
        plan = ScreenshotPlan((10.0, 20.0))

        with patch(
            "bootleg_catalog.core.screenshot_generator.subprocess.run",
        ) as mock_run:
            mock_run.return_value.returncode = 0
            mock_run.return_value.stderr = ""
            written = generate_screenshots(video, plan)

        assert [Path(p).name for p in written] == ["01.jpg", "02.jpg"]
        assert all(
            Path(p).parent == fake_app_data / "screenshots" / _hash16(video)
            for p in written
        )
        assert all(Path(p).is_absolute() for p in written)
        # The media folder still holds only the media file itself.
        assert [p.name for p in media.iterdir()] == ["concert.mkv"]

    def test_same_source_reuses_one_hash_dir_across_runs(
        self, tmp_path: Path, fake_app_data: Path,
    ) -> None:
        """Two generations for the same file return identical paths."""
        video = tmp_path / "concert.mkv"
        plan = ScreenshotPlan((10.0,))

        runs = []
        for _ in range(2):
            with patch(
                "bootleg_catalog.core.screenshot_generator.subprocess.run",
            ) as mock_run:
                mock_run.return_value.returncode = 0
                mock_run.return_value.stderr = ""
                runs.append(generate_screenshots(video, plan))

        assert runs[0] == runs[1]
        parent = Path(runs[0][0]).parent
        assert parent.parent == fake_app_data / "screenshots"
        assert len(parent.name) == 16

    def test_two_parts_use_two_different_hash_dirs(
        self, tmp_path: Path, fake_app_data: Path,
    ) -> None:
        """Each part's frames sit under that part's own source hash."""
        part1 = tmp_path / "concert.mkv"
        part2 = tmp_path / "concert2.mkv"
        recording = ExportRecording(
            source_path=str(part1),
            parts=(str(part1), str(part2)),
            duration=7200.0,
        )

        with patch(
            "bootleg_catalog.core.screenshot_generator.subprocess.run",
        ) as mock_run, patch(
            "bootleg_catalog.core.screenshot_generator.probe",
        ) as mock_probe:
            mock_run.return_value.returncode = 0
            mock_run.return_value.stderr = ""
            mock_probe.return_value = ProbeResult(duration=3600.0)
            written = generate_screenshots_for_recording(recording, 5)

        dir1 = Path(written[0]).parent
        dir2 = Path(written[3]).parent
        assert dir1 == fake_app_data / "screenshots" / _hash16(part1)
        assert dir2 == fake_app_data / "screenshots" / _hash16(part2)
        assert dir1 != dir2

    def test_cleanup_removes_orphan_dirs_and_keeps_claimed(
        self, tmp_path: Path, fake_app_data: Path,
    ) -> None:
        """Dirs outside keep_hashes go, claimed ones stay, count returns."""
        shots = fake_app_data / "screenshots"
        for name in ("aaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbb", "cccccccccccccccc"):
            (shots / name).mkdir(parents=True)
            (shots / name / "01.jpg").write_bytes(b"x")
        (shots / "stray.log").write_bytes(b"not a dir; leave me")

        deleted = cleanup_orphaned_screenshot_dirs({"bbbbbbbbbbbbbbbb"})

        assert deleted == 2
        assert not (shots / "aaaaaaaaaaaaaaaa").exists()
        assert not (shots / "cccccccccccccccc").exists()
        assert (shots / "bbbbbbbbbbbbbbbb" / "01.jpg").exists()
        assert (shots / "stray.log").exists()

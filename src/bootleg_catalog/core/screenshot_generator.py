"""FFmpeg screenshot generation — one still per timestamp, in app data.

Pure module: a :class:`ScreenshotPlan` is plain data and the only side
effect is the explicitly called ``subprocess.run`` per timestamp, which
callers can patch.  Generated stills never land beside the media file;
they go to the per-user app-data cache, keyed by a hash of the source
path::

    concert.mkv  ->  app_data_dir()/screenshots/<sha256[:16]>/01.jpg
                                     .../02.jpg

Old sidecars already written next to a video
(``concert.screenshot.01.jpg``) are still discovered read-only by
:func:`bootleg_catalog.core.layout_service.screenshots_for_recording`,
so existing sessions keep working; new generation simply stops adding
to the clutter.

Public API
----------
- :class:`ScreenshotError`
- :class:`ScreenshotPlan`
- :func:`random_timestamps`
- :func:`generate_screenshots`
- :func:`generate_screenshots_for_recording`
- :func:`cleanup_orphaned_screenshot_dirs`
"""

from __future__ import annotations

import hashlib
import random
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from bootleg_catalog.core.multi_part import distribute_screenshot_counts
from bootleg_catalog.models.export_recording import ExportRecording
from bootleg_catalog.utils.ffmpeg import FFprobeError, probe
from bootleg_catalog.utils.paths import app_data_dir

# One frame extraction gets this long before it is abandoned; the value
# mirrors the generous side of utils.ffmpeg's per-probe timeout (a
# seek into a large file on slow storage must not hang forever).
_FFMPEG_TIMEOUT_SECONDS = 300


class ScreenshotError(Exception):
    """Raised when screenshot generation cannot run or ffmpeg fails."""


@dataclass(frozen=True)
class ScreenshotPlan:
    """The timestamps, in seconds, at which to extract one frame each."""

    timestamps: tuple[float, ...]


def _screenshot_dir(video_path: str | Path) -> Path:
    """``app_data_dir()/screenshots/<hash16>`` for *video_path*.

    The 16-character name is the head of the SHA-256 of the RESOLVED
    source path, so the location is stable across runs, and two parts
    of a multi-part recording (or two videos with the same stem) can
    never overwrite each other's frames.
    """
    digest = hashlib.sha256(
        str(Path(video_path).resolve()).encode("utf-8"),
    ).hexdigest()[:16]
    return app_data_dir() / "screenshots" / digest


def _screenshot_name(index: int) -> str:
    """``01.jpg``, ``02.jpg``, ... (1-based, zero-padded)."""
    return f"{index:02d}.jpg"


def random_timestamps(duration_seconds: float, count: int) -> tuple[float, ...]:
    """Pick *count* random timestamps across *duration_seconds*.

    The first and last 5% of the runtime are skipped so no frame lands
    in a fade-in or fade-out.  That 90% window is divided into *count*
    equal segments, and each segment contributes exactly one timestamp
    drawn uniformly inside it.  The spread is therefore guaranteed —
    one pick per segment — while every run yields different values, so
    re-running generation can capture moments the previous run missed.
    Nothing is rounded; full precision gives ffmpeg any float for
    ``-ss``.

    Raises :class:`ScreenshotError` when *duration_seconds* is not
    positive, and ``ValueError`` when *count* is below 1.
    """
    if duration_seconds <= 0:
        raise ScreenshotError(
            f"Cannot plan screenshots for a duration of {duration_seconds}s"
        )
    if count < 1:
        raise ValueError("count must be at least 1")

    window_start = duration_seconds * 0.05
    segment = (duration_seconds * 0.90) / count
    return tuple(
        random.uniform(
            window_start + index * segment,
            window_start + (index + 1) * segment,
        )
        for index in range(count)
    )


def generate_screenshots(
    video_path: str | Path,
    plan: ScreenshotPlan,
    ffmpeg_path: str = "ffmpeg",
    *,
    overwrite: bool = False,
    progress_cb: Callable[[int, int], None] | None = None,
) -> list[str]:
    """Extract one JPEG per planned timestamp with ffmpeg.

    Outputs land in the per-user app-data cache —
    ``app_data_dir()/screenshots/<hash16>/<NN>.jpg`` with *NN* 1-based
    and zero-padded — never beside the media file; the returned
    absolute paths are in timestamp order.  Exactly one subprocess call
    per timestamp, and the destination directory is created if it is
    missing.

    With ``overwrite=False`` (the default) an already-existing output
    raises :class:`ScreenshotError` BEFORE any ffmpeg process runs.
    A failing ffmpeg run raises :class:`ScreenshotError` carrying the
    last 200 characters of its stderr; a missing executable raises the
    same with the offending path.  *progress_cb*, when given, is
    called as ``(completed, total)`` after each successful extraction.
    """
    source = Path(video_path)
    dest_dir = _screenshot_dir(source)
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ScreenshotError(
            f"Could not create the screenshot directory {dest_dir}: {exc}"
        ) from exc
    outputs = [
        dest_dir / _screenshot_name(index)
        for index in range(1, len(plan.timestamps) + 1)
    ]

    if not overwrite:
        # Checked up front so nothing is extracted and then refused.
        existing = [path for path in outputs if path.exists()]
        if existing:
            names = ", ".join(path.name for path in existing)
            raise ScreenshotError(
                f"Screenshot(s) already exist: {names}. "
                "Enable overwrite to replace them."
            )

    total = len(plan.timestamps)
    written: list[str] = []
    for index, (timestamp, output) in enumerate(zip(plan.timestamps, outputs)):
        cmd = [
            ffmpeg_path,
            "-ss", str(timestamp),
            "-i", str(source),
            "-frames:v", "1",
            "-q:v", "2",
            "-y",
            str(output),
        ]
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=_FFMPEG_TIMEOUT_SECONDS,
            )
        except FileNotFoundError:
            raise ScreenshotError(
                f"FFmpeg executable not found: {ffmpeg_path}"
            ) from None
        except subprocess.TimeoutExpired:
            raise ScreenshotError(
                f"FFmpeg timed out after {_FFMPEG_TIMEOUT_SECONDS}s "
                f"while extracting {timestamp}s"
            )
        except OSError as exc:
            raise ScreenshotError(f"Failed to run FFmpeg: {exc}") from exc

        if result.returncode != 0:
            stderr = (result.stderr or "").strip()
            tail = stderr[-200:]
            raise ScreenshotError(
                f"FFmpeg failed at {timestamp}s"
                + (f": {tail}" if tail else f" (exit {result.returncode})")
            )

        written.append(str(output.resolve()))
        if progress_cb is not None:
            progress_cb(index + 1, total)

    return written


def generate_screenshots_for_recording(
    recording: ExportRecording,
    total: int,
    ffmpeg_path: str = "ffmpeg",
    *,
    ffprobe_path: str | Path | None = None,
    overwrite: bool = False,
    progress_cb: Callable[[int, int], None] | None = None,
) -> list[str]:
    """Random-mode auto generation for one recording (1 or 2 parts).

    Single-part recordings behave exactly as before: *total* random
    timestamps across ``recording.duration``, every frame extracted
    from ``recording.parts[0]`` (equal to ``source_path``) into that
    file's app-data screenshot directory, and no probing.

    Two-part recordings split *total* with
    :func:`~bootleg_catalog.core.multi_part.distribute_screenshot_counts`
    (the first part gets the larger half), re-probe each part once —
    the durations are cached for the duration of this call — and plan
    each part's timestamps against that part's OWN duration instead of
    the aggregate, so no frame is placed by the wrong file's runtime.
    Each part writes into its OWN app-data directory (one hash per
    source path), numbering restarting at 01 per part, so the two parts
    can never collide.

    *progress_cb*, when given, reports one overall ``current`` of
    *total* across both parts.  Raises :class:`ScreenshotError` when a
    part cannot be probed or its duration is unavailable.
    """
    parts = recording.parts
    if len(parts) == 1:
        plan = ScreenshotPlan(
            random_timestamps(recording.duration or 0.0, total),
        )
        return generate_screenshots(
            parts[0], plan, ffmpeg_path,
            overwrite=overwrite, progress_cb=progress_cb,
        )

    counts = distribute_screenshot_counts(total, 2)
    durations: dict[str, float] = {}
    written: list[str] = []
    grand_total = sum(counts)
    completed = 0
    for part, count in zip(parts, counts):
        if part not in durations:
            try:
                probed = probe(part, ffprobe_path=ffprobe_path)
            except FFprobeError as exc:
                raise ScreenshotError(
                    f"Could not read the duration of {Path(part).name}: {exc}"
                ) from exc
            durations[part] = probed.duration or 0.0
        plan = ScreenshotPlan(random_timestamps(durations[part], count))
        done_before = completed

        def _part_progress(
            current: int, _part_total: int, done: int = done_before,
        ) -> None:
            if progress_cb is not None:
                progress_cb(done + current, grand_total)

        written.extend(
            generate_screenshots(
                part, plan, ffmpeg_path,
                overwrite=overwrite, progress_cb=_part_progress,
            )
        )
        completed += count
    return written


def cleanup_orphaned_screenshot_dirs(keep_hashes: set[str]) -> int:
    """Delete screenshot directories no source path claims any more.

    *keep_hashes* holds the 16-character directory names (see
    :func:`_screenshot_dir`) for every source still present in the
    user's sessions; every other direct subdirectory of
    ``app_data_dir()/screenshots/`` is removed.  Files directly under
    the root are left alone — only the hash directories are this
    module's business.  Returns the number of directories deleted.

    Manual for now: nothing calls it automatically; the UI hook (a
    Settings "Clean up" button) is a future phase.  It never raises —
    a locked or unreadable directory is skipped, because a cleanup pass
    must not take the app down.
    """
    root = app_data_dir() / "screenshots"
    deleted = 0
    try:
        children = list(root.iterdir())
    except OSError:
        return 0
    for child in children:
        try:
            if not child.is_dir() or child.name in keep_hashes:
                continue
            shutil.rmtree(child)
        except OSError:
            continue
        deleted += 1
    return deleted

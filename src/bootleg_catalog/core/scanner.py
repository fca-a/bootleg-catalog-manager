"""Video file support shared by the Add Recording flow.

FFmpeg/FFprobe accept a much wider range of containers than the old
picker listed, so the extension set is deliberately broad.  Probing is
still the authority: a path is never rejected *because of* its suffix
(the Add flow hands any chosen file to FFprobe and lets it fail only
when the stream really is unreadable).  The set and the dialog filter
exist for user convenience and cheap folder-side filtering.
"""

from __future__ import annotations

from pathlib import Path

#: Containers users routinely get from discs, cameras and downloads.
SUPPORTED_EXTENSIONS = {
    ".mp4",
    ".mkv",
    ".avi",
    ".mov",
    ".wmv",
    ".flv",
    ".webm",
    ".mpg",
    ".mpeg",
    ".m2ts",
    ".mts",
    ".ts",
    ".vob",
    ".m4v",
    ".3gp",
    ".ogv",
    ".divx",
}

#: ``QFileDialog`` filter for the Add Recording picker.
VIDEO_FILE_FILTER = (
    "Video Files (*.mp4 *.mkv *.avi *.mov *.wmv *.flv *.webm *.mpg "
    "*.mpeg *.m2ts *.mts *.ts *.vob *.m4v *.3gp *.ogv *.divx)"
    ";;All Files (*.*)"
)


def is_supported_video(path: str | Path) -> bool:
    """True when *path*'s suffix is in :data:`SUPPORTED_EXTENSIONS`.

    Case-insensitive (``.MKV`` == ``.mkv``).  This is a hint, not a
    gate — callers still let FFprobe decide whether the file plays.
    """
    return Path(path).suffix.lower() in SUPPORTED_EXTENSIONS

"""Export recording model.

An independent data model for recordings in an export session.  This is
NOT linked to the catalog, repository, or SQLite in any way.

Technical fields are populated by FFprobe.  Archival fields are
populated by the user.  Screenshots are discovered via sidecar
patterns.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field


@dataclass
class ExportRecording:
    """A recording in an export session.

    This model is intentionally independent of :class:`Recording` in the
    catalog.  It has no database ID, no folder reference, and no
    dependency on SQLite.
    """

    # --- Identity ---
    source_path: str

    # --- Technical (auto-populated by FFprobe) ---
    extension: str | None = None
    # True for recordings added via "+ Add from Folder…": extension
    # then carries a user-chosen format label ("VIDEO_TS", "DVD"…)
    # instead of a media-file extension, and the duration is
    # user-typed (or None) because probing the first VOB yields only a
    # partial chunk.
    is_rip: bool = False
    file_size: int | None = None
    duration: float | None = None
    container_format: str | None = None
    video_codec: str | None = None
    video_width: int | None = None
    video_height: int | None = None
    frame_rate: float | None = None
    pixel_format: str | None = None
    audio_codec: str | None = None
    audio_channels: int | None = None
    audio_sample_rate: int | None = None
    audio_bitrate: int | None = None

    # --- Audio (is_audio entries only) ---
    # True for entries added via "+ Add Audio Recording…": the source
    # is an audio file or a folder of tracks (an album), never video.
    is_audio: bool = False
    # Audio files backing this entry: (source_path,) for a single
    # file, every audio file inside the folder for an album.  Always
    # empty when is_audio is False (validated in __post_init__).
    tracks: tuple[str, ...] = ()

    # --- Archival (user-populated) ---
    title: str | None = None
    year: int | None = None
    date: str | None = None
    venue: str | None = None
    location: str | None = None
    country: str | None = None
    tour: str | None = None
    show: str | None = None
    source: str | None = None
    type: str | None = None
    generation: str | None = None
    quality: str | None = None
    # Free text; NFT (Not For Trade) / NFTF (Not For Trade Forever) are
    # the default suggestions (see settings_service).
    trade_status: str | None = None
    trade_status_date: str | None = None
    trade_rule: str | None = None
    audio_source: str | None = None
    video_source: str | None = None
    master: str | None = None
    notes: str | None = None
    description: str | None = None
    cast: str | None = None
    # User-defined field values, keyed by the custom field name declared
    # in AppSettings.custom_fields.  Only the names configured at the
    # time of editing are shown; removing a name from settings hides the
    # field but leaves any stored value here untouched.
    custom_fields: dict[str, str] = field(default_factory=dict)

    # --- Screenshots (auto-discovered from sidecars) ---
    screenshot_paths: list[str] = field(default_factory=list)
    # Subset of screenshot_paths the user attached manually.  These are
    # embedded into the .bootleg on save (see session_store); paths that
    # are absent here are auto sidecar screenshots and stay referenced.
    manual_paths: set[str] = field(default_factory=set)

    # --- Probe diagnostics ---
    probe_error: str | None = None

    # --- Multi-part (N video files treated as one entry) ---
    # Empty tuple is normalised to (source_path,) in __post_init__.
    parts: tuple[str, ...] = ()
    # Legacy two-part split: size of the part-1 block when splitting
    # screenshot_paths across two parts.  None = callers compute the
    # default.  When set on a single-part recording it must equal
    # len(screenshot_paths).
    screenshot_split: int | None = None
    # General N-part splits: boundaries between consecutive parts,
    # strictly increasing, length len(parts) - 1 for N > 1.  Mutually
    # exclusive with the legacy ``screenshot_split``.
    screenshot_splits: tuple[int, ...] | None = None

    def __post_init__(self) -> None:
        """Normalise ``parts``/``tracks`` and validate their invariants."""
        parts = tuple(self.parts)
        if len(parts) == 0:
            parts = (self.source_path,)
        elif parts[0] != self.source_path:
            raise ValueError(
                f"parts[0] must equal source_path: "
                f"{parts[0]!r} != {self.source_path!r}"
            )
        if len(set(parts)) != len(parts):
            raise ValueError(f"parts must not repeat a path: {parts!r}")
        self.parts = parts

        # Audio: tracks list the album's files and only make sense for
        # audio entries — a video recording must never carry them.
        self.tracks = tuple(self.tracks)
        if not self.is_audio and self.tracks:
            raise ValueError(
                "tracks can only be populated when is_audio is True"
            )

        if self.screenshot_splits is not None:
            self.screenshot_splits = tuple(self.screenshot_splits)
        if self.screenshot_split is not None and self.screenshot_splits is not None:
            raise ValueError(
                "screenshot_split and screenshot_splits are mutually "
                "exclusive"
            )

        count = len(self.screenshot_paths)
        if self.screenshot_split is not None:
            if len(parts) == 1:
                if self.screenshot_split != count:
                    raise ValueError(
                        "screenshot_split must equal len(screenshot_paths) "
                        f"for a single-part recording: "
                        f"{self.screenshot_split} != {count}"
                    )
            elif not 0 <= self.screenshot_split <= count:
                raise ValueError(
                    f"screenshot_split must be between 0 and {count}, "
                    f"got {self.screenshot_split}"
                )

        if self.screenshot_splits is not None:
            splits = self.screenshot_splits
            if len(parts) == 1:
                if splits:
                    raise ValueError(
                        "a single-part recording cannot set "
                        "screenshot_splits"
                    )
            else:
                if len(splits) != len(parts) - 1:
                    raise ValueError(
                        "screenshot_splits needs one boundary per "
                        f"transition: expected {len(parts) - 1}, "
                        f"got {len(splits)}"
                    )
                for previous, current in zip(splits, splits[1:]):
                    if current <= previous:
                        raise ValueError(
                            "screenshot_splits must be strictly "
                            f"increasing: {splits!r}"
                        )
                for split in splits:
                    if not 0 <= split <= count:
                        raise ValueError(
                            f"screenshot_splits entry {split} must be "
                            f"between 0 and {count}"
                        )

    @property
    def is_multi_part(self) -> bool:
        """True when this recording spans more than one video file."""
        return len(self.parts) > 1

    def to_dict(self) -> dict:
        """Serialise to a JSON-compatible dict.

        Delegates to :func:`dataclasses.asdict` so every field
        round-trips; ``custom_fields`` is copied so the returned dict
        never aliases the model's own mapping.
        """
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> ExportRecording:
        """Rebuild a recording from :meth:`to_dict` output.

        Older manifests predate ``custom_fields``; a missing or
        malformed value loads as an empty dict, and only string keys and
        values are kept.
        """
        fields = dict(data)
        raw_custom = fields.get("custom_fields")
        if not isinstance(raw_custom, dict):
            raw_custom = {}
        fields["custom_fields"] = {
            key: value
            for key, value in raw_custom.items()
            if isinstance(key, str) and isinstance(value, str)
        }
        return cls(**fields)

    def screenshot_part_index(self, split_default: int) -> tuple[int, ...]:
        """Return the part index of every screenshot, parallel to the list.

        ``screenshot_splits`` wins when set; the legacy two-part
        ``screenshot_split`` is next; a single part is always ``0``.
        With more than two parts and no explicit splits, screenshots are
        distributed evenly across the parts.
        """
        count = len(self.screenshot_paths)
        if self.screenshot_splits is not None:
            return tuple(
                sum(1 for split in self.screenshot_splits if index >= split)
                for index in range(count)
            )
        if self.screenshot_split is not None:
            return tuple(
                0 if index < self.screenshot_split else 1
                for index in range(count)
            )
        if len(self.parts) == 1:
            return (0,) * count
        if len(self.parts) == 2:
            # Legacy two-part callers pass their computed default split.
            return tuple(
                0 if index < split_default else 1
                for index in range(count)
            )
        if count == 0:
            return ()
        return tuple(
            index * len(self.parts) // count for index in range(count)
        )

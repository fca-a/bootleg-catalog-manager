"""Typed field registry for export layouts.

Separates fields into three categories:

- **TechnicalField**: resolved automatically from ExportRecording data
  (populated by FFprobe).
- **ArchivalField**: resolved from user-entered ExportRecording data.
- **SuggestionArchivalField**: archival field with a configurable
  suggestion list (e.g. Type, Source).

Usage::

    from bootleg_catalog.core.field_registry import (
        REGISTRY,
        get_field_spec,
        FieldCategory,
    )

    spec = get_field_spec("Duration")
    assert spec.category == FieldCategory.TECHNICAL

    spec = get_field_spec("Show")
    assert spec.category == FieldCategory.ARCHIVAL

The registry does NOT depend on Qt, SQLite, or the catalog.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable

from bootleg_catalog.core.settings_service import load_settings
from bootleg_catalog.models.export_recording import ExportRecording


# ---------------------------------------------------------------------------
# Field categories
# ---------------------------------------------------------------------------

class FieldCategory(Enum):
    """Semantic category of a layout field."""
    TECHNICAL = "technical"
    ARCHIVAL = "archival"
    SUGGESTION = "suggestion"


# ---------------------------------------------------------------------------
# Field spec base
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class FieldSpec:
    """Base specification for a registered field."""
    name: str
    display_name: str
    category: FieldCategory
    resolver: Callable[[ExportRecording], str | None]


@dataclass(frozen=True)
class TechnicalFieldSpec(FieldSpec):
    """A field resolved automatically from technical metadata."""
    category: FieldCategory = field(default=FieldCategory.TECHNICAL, init=False)


@dataclass(frozen=True)
class ArchivalFieldSpec(FieldSpec):
    """A field resolved from user-entered metadata."""
    category: FieldCategory = field(default=FieldCategory.ARCHIVAL, init=False)


@dataclass(frozen=True)
class SuggestionFieldSpec(FieldSpec):
    """An archival field backed by a configurable suggestion list."""
    category: FieldCategory = field(default=FieldCategory.SUGGESTION, init=False)
    suggestions_key: str = ""


# ---------------------------------------------------------------------------
# Formatting helpers (centralised)
# ---------------------------------------------------------------------------

def _fmt_size(rec: ExportRecording) -> str | None:
    """Format file size as human-readable string."""
    if rec.file_size is None:
        return None
    units = ("B", "KB", "MB", "GB", "TB")
    value = float(rec.file_size)
    for unit in units:
        if value < 1024 or unit == units[-1]:
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{rec.file_size} B"


def _fmt_duration(rec: ExportRecording) -> str | None:
    """Format duration as H:MM:SS or M:SS."""
    if rec.duration is None:
        return None
    total = max(0, int(round(rec.duration)))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _fmt_resolution(rec: ExportRecording) -> str | None:
    """Format resolution as WxH."""
    if rec.video_width and rec.video_height:
        return f"{rec.video_width}\u00d7{rec.video_height}"
    return None


def _fmt_frame_rate(rec: ExportRecording) -> str | None:
    """Format frame rate with two decimal places."""
    if rec.frame_rate is None:
        return None
    return f"{rec.frame_rate:.2f} fps"


def _fmt_sample_rate(rec: ExportRecording) -> str | None:
    """Format audio sample rate."""
    if rec.audio_sample_rate is None:
        return None
    return f"{rec.audio_sample_rate} Hz"


def _fmt_bitrate(rec: ExportRecording) -> str | None:
    """Format audio bitrate."""
    if rec.audio_bitrate is None:
        return None
    if rec.audio_bitrate >= 1_000_000:
        return f"{rec.audio_bitrate / 1_000_000:.1f} Mbps"
    if rec.audio_bitrate >= 1_000:
        return f"{rec.audio_bitrate / 1_000:.0f} kbps"
    return f"{rec.audio_bitrate} bps"


def _resolve_trade_status(rec: ExportRecording) -> str | None:
    """Resolve Trade Status, appending an NFT expiry date when set.

    Only ``NFT`` uses the date; ``NFTF`` (Not For Trade Forever) and
    every other status render unchanged, and an ``NFT`` without a date
    also keeps rendering as ``NFT``.
    """
    status = rec.trade_status
    if (
        status is not None
        and status.strip().upper() == "NFT"
        and rec.trade_status_date
    ):
        until_text = load_settings().nft_until_text.strip() or "until"
        return f"Not For Trade {until_text} {rec.trade_status_date}"
    return status


def _resolve_parts(rec: ExportRecording) -> str:
    """Resolve Parts to the basenames of every part, in order."""
    return ", ".join(Path(path).name for path in rec.parts) if rec.parts else ""


def _resolve_parts_count(rec: ExportRecording) -> str:
    """Resolve Parts Count to the number of parts as a string."""
    return str(len(rec.parts)) if rec.parts else "0"


# ---------------------------------------------------------------------------
# Field definitions
# ---------------------------------------------------------------------------

# Technical fields — resolved from ExportRecording automatically.
TECHNICAL_FIELDS: dict[str, TechnicalFieldSpec] = {
    "Extension": TechnicalFieldSpec(
        name="Extension", display_name="Extension",
        resolver=lambda r: r.extension,
    ),
    "Size": TechnicalFieldSpec(
        name="Size", display_name="Size",
        resolver=_fmt_size,
    ),
    "Duration": TechnicalFieldSpec(
        name="Duration", display_name="Duration",
        resolver=_fmt_duration,
    ),
    "Container": TechnicalFieldSpec(
        name="Container", display_name="Container",
        resolver=lambda r: r.container_format,
    ),
    "Video Codec": TechnicalFieldSpec(
        name="Video Codec", display_name="Video Codec",
        resolver=lambda r: r.video_codec,
    ),
    "Resolution": TechnicalFieldSpec(
        name="Resolution", display_name="Resolution",
        resolver=_fmt_resolution,
    ),
    "Frame Rate": TechnicalFieldSpec(
        name="Frame Rate", display_name="Frame Rate",
        resolver=_fmt_frame_rate,
    ),
    "Audio Codec": TechnicalFieldSpec(
        name="Audio Codec", display_name="Audio Codec",
        resolver=lambda r: r.audio_codec,
    ),
    "Audio Channels": TechnicalFieldSpec(
        name="Audio Channels", display_name="Audio Channels",
        # A channel count of 0 is impossible — ffmpeg reports it for a
        # broken/silent stream — so treat 0 like "unknown" and render
        # nothing rather than a stray bare "0".
        resolver=lambda r: str(r.audio_channels) if r.audio_channels else None,
    ),
    "Sample Rate": TechnicalFieldSpec(
        name="Sample Rate", display_name="Sample Rate",
        resolver=_fmt_sample_rate,
    ),
    "Audio Bitrate": TechnicalFieldSpec(
        name="Audio Bitrate", display_name="Audio Bitrate",
        resolver=_fmt_bitrate,
    ),
}

# Archival fields — free-text, resolved from ExportRecording.
ARCHIVAL_FIELDS: dict[str, ArchivalFieldSpec] = {
    "Date": ArchivalFieldSpec(
        name="Date", display_name="Date",
        resolver=lambda r: r.date,
    ),
    "Venue": ArchivalFieldSpec(
        name="Venue", display_name="Venue",
        resolver=lambda r: r.venue,
    ),
    "Location": ArchivalFieldSpec(
        name="Location", display_name="Location",
        resolver=lambda r: r.location,
    ),
    "Country": ArchivalFieldSpec(
        name="Country", display_name="Country",
        resolver=lambda r: r.country,
    ),
    "Tour": ArchivalFieldSpec(
        name="Tour", display_name="Tour",
        resolver=lambda r: r.tour,
    ),
    "Show": ArchivalFieldSpec(
        name="Show", display_name="Show",
        resolver=lambda r: r.show,
    ),
    "Cast": ArchivalFieldSpec(
        name="Cast", display_name="Cast",
        resolver=lambda r: r.cast,
    ),
    "Audio Source": ArchivalFieldSpec(
        name="Audio Source", display_name="Audio Source",
        resolver=lambda r: r.audio_source,
    ),
    "Video Source": ArchivalFieldSpec(
        name="Video Source", display_name="Video Source",
        resolver=lambda r: r.video_source,
    ),
    "Master": ArchivalFieldSpec(
        name="Master", display_name="Master",
        resolver=lambda r: r.master,
    ),
    "Notes": ArchivalFieldSpec(
        name="Notes", display_name="Notes",
        resolver=lambda r: r.notes,
    ),
    "Description": ArchivalFieldSpec(
        name="Description", display_name="Description",
        resolver=lambda r: r.description,
    ),
    "Trade Status": ArchivalFieldSpec(
        name="Trade Status", display_name="Trade Status",
        resolver=_resolve_trade_status,
    ),
    "NFT Date": ArchivalFieldSpec(
        name="NFT Date", display_name="NFT Date",
        resolver=lambda r: r.trade_status_date,
    ),
    "Trade Rule": ArchivalFieldSpec(
        name="Trade Rule", display_name="Trade Rule",
        resolver=lambda r: r.trade_rule,
    ),
    "Parts": ArchivalFieldSpec(
        name="Parts", display_name="Parts",
        resolver=_resolve_parts,
    ),
    "Parts Count": ArchivalFieldSpec(
        name="Parts Count", display_name="Parts Count",
        resolver=_resolve_parts_count,
    ),
}

# Suggestion fields — archival + configurable suggestion list.
SUGGESTION_FIELDS: dict[str, SuggestionFieldSpec] = {
    "Type": SuggestionFieldSpec(
        name="Type", display_name="Type",
        resolver=lambda r: r.type,
        suggestions_key="type",
    ),
    "Source": SuggestionFieldSpec(
        name="Source", display_name="Source",
        resolver=lambda r: r.source,
        suggestions_key="source",
    ),
    "Quality": SuggestionFieldSpec(
        name="Quality", display_name="Quality",
        resolver=lambda r: r.quality,
        suggestions_key="quality",
    ),
}


# ---------------------------------------------------------------------------
# Unified lookup
# ---------------------------------------------------------------------------

# Merge all fields into one dict for fast lookup.
ALL_FIELDS: dict[str, FieldSpec] = {}
ALL_FIELDS.update(TECHNICAL_FIELDS)
ALL_FIELDS.update(ARCHIVAL_FIELDS)
ALL_FIELDS.update(SUGGESTION_FIELDS)


def get_field_spec(name: str) -> FieldSpec | None:
    """Return the FieldSpec for *name*, or ``None`` if not registered."""
    return ALL_FIELDS.get(name)


def is_technical(name: str) -> bool:
    """Return True if *name* is registered as a technical field."""
    spec = ALL_FIELDS.get(name)
    return spec is not None and spec.category == FieldCategory.TECHNICAL


def is_archival(name: str) -> bool:
    """Return True if *name* is registered as an archival or suggestion field."""
    spec = ALL_FIELDS.get(name)
    return spec is not None and spec.category in (
        FieldCategory.ARCHIVAL, FieldCategory.SUGGESTION,
    )


def is_suggestion(name: str) -> bool:
    """Return True if *name* is registered as a suggestion field."""
    spec = ALL_FIELDS.get(name)
    return spec is not None and spec.category == FieldCategory.SUGGESTION


def all_field_names() -> list[str]:
    """Return all registered field names in definition order."""
    return list(ALL_FIELDS.keys())


# ---------------------------------------------------------------------------
# User-defined (custom) archival fields
# ---------------------------------------------------------------------------

def custom_field_specs(
    names: list[str] | None = None,
) -> dict[str, ArchivalFieldSpec]:
    """Return an archival spec per user-defined field name.

    The names come from :attr:`AppSettings.custom_fields`; pass them in
    explicitly (tests, callers with settings in hand) or let this read
    the current settings.  Names already taken by a built-in field are
    skipped so a custom "Show" can never shadow the real one, and blank
    or repeated names are ignored.

    The returned specs resolve from
    :attr:`ExportRecording.custom_fields`, so ``[Rating]`` picks up
    ``recording.custom_fields["Rating"]``.
    """
    if names is None:
        # Imported lazily: settings_service imports nothing from here,
        # but keeping the dependency one-way avoids an import cycle at
        # module load time.
        from bootleg_catalog.core.settings_service import load_settings

        try:
            names = list(load_settings().custom_fields)
        except Exception:  # pragma: no cover - defensive: unreadable settings
            names = []

    specs: dict[str, ArchivalFieldSpec] = {}
    for raw_name in names:
        if not isinstance(raw_name, str):
            continue
        name = raw_name.strip()
        if not name or name in ALL_FIELDS or name in specs:
            continue
        specs[name] = ArchivalFieldSpec(
            name=name,
            display_name=name,
            resolver=lambda r, name=name: r.custom_fields.get(name),
        )
    return specs


def all_field_specs(
    custom_names: list[str] | None = None,
) -> dict[str, FieldSpec]:
    """Return the static registry merged with the user-defined fields.

    Custom entries come last so the static fields keep their
    definition order in the palette.  Pass *custom_names* to avoid a
    settings read; omit it to use the current settings.
    """
    merged: dict[str, FieldSpec] = dict(ALL_FIELDS)
    merged.update(custom_field_specs(custom_names))
    return merged


def get_field_spec_with_custom(
    name: str,
    custom_names: list[str] | None = None,
) -> FieldSpec | None:
    """Look up *name* in the static registry, then in the custom fields."""
    spec = ALL_FIELDS.get(name)
    if spec is not None:
        return spec
    return custom_field_specs(custom_names).get(name)

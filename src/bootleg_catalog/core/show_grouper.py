"""Show grouper for export sessions.

Groups a collection of :class:`ExportRecording` by their ``show``
field, producing :class:`ShowGroup` instances for downstream
consumption (Preview, PDF, XLSX).

Rules:

- ``None``, empty string, or whitespace-only → ``"Ungrouped"``
- Comparison is case-insensitive
- Whitespace is normalised (leading/trailing stripped, internal collapsed)
- The first normalised form encountered determines the group name
- Groups are sorted alphabetically (case-insensitive); ``Ungrouped``
  always appears last
- Recordings within a group preserve insertion order
"""

from __future__ import annotations

from dataclasses import dataclass

from bootleg_catalog.core.export_session import SessionMark
from bootleg_catalog.models.export_recording import ExportRecording


UNGROUPED = "Ungrouped"


@dataclass
class ShowGroup:
    """A group of recordings sharing the same ``[Show]`` value."""
    show_name: str
    recordings: list[ExportRecording]


def _normalise_show(value: str | None) -> str:
    """Normalise a show value for grouping.

    - ``None`` → ``"Ungrouped"``
    - Empty/whitespace-only → ``"Ungrouped"``
    - Otherwise: strip + collapse internal whitespace
    """
    if value is None:
        return UNGROUPED
    normalised = " ".join(value.split())
    if not normalised:
        return UNGROUPED
    return normalised


def group_by_show(
    recordings: list[ExportRecording],
    *,
    marks: list[SessionMark] | None = None,
    separate_audio_video: bool = False,
) -> list[ShowGroup]:
    """Group recordings by their ``show`` field.

    Parameters
    ----------
    recordings:
        Recordings to group.  The list is not modified.
    marks:
        Session marks (dividers).  Each mark's ``before_recording`` is a
        hard block boundary: recordings after a divider start a new
        block and are grouped separately, so a show name appearing
        before and after a divider yields two groups.
    separate_audio_video:
        When True, the grouping key also includes ``is_audio``, so a
        transition between audio and video recordings of the same show
        starts a new group.

    Returns
    -------
    list[ShowGroup]
        Groups in block order, then alphabetically by ``show_name``
        (case-insensitive) within each block, with ``"Ungrouped"``
        always last.  Recordings within each group preserve insertion
        order.
    """
    groups: list[ShowGroup] = []
    for block in _blocks(recordings, marks):
        groups.extend(_group_block(block, separate_audio_video))
    return groups


def _blocks(
    recordings: list[ExportRecording],
    marks: list[SessionMark] | None,
) -> list[list[ExportRecording]]:
    """Split *recordings* at every mark's ``before_recording`` position.

    A mark at position ``i`` starts a new block at recording ``i``;
    marks at the same position collapse into one boundary.  Blocks are
    ``[0, m1), [m1, m2), ..., [mk, len)``; with no marks the whole list
    is one block (unchanged behaviour).
    """
    boundaries = sorted({
        mark.before_recording for mark in (marks or ())
    })
    blocks: list[list[ExportRecording]] = []
    start = 0
    for boundary in boundaries:
        cut = min(max(boundary, 0), len(recordings))
        if cut > start:
            blocks.append(recordings[start:cut])
            start = cut
    if start < len(recordings) or not blocks:
        blocks.append(recordings[start:])
    return blocks


def _group_block(
    recordings: list[ExportRecording],
    separate_audio_video: bool,
) -> list[ShowGroup]:
    """Group ONE block into consecutive runs, in recordings order.

    A new group starts whenever the grouping key changes as the block is
    walked in order (``consecutive grouping``), so the header repeats
    each time the show changes and the group order matches the
    recordings-list order.  No sorting is performed.
    """
    groups: list[ShowGroup] = []
    last_key: tuple[str, bool | None] | None = None
    current_name = UNGROUPED
    current_recs: list[ExportRecording] = []

    for rec in recordings:
        normalised = _normalise_show(rec.show)
        key = (normalised.lower(), rec.is_audio if separate_audio_video else None)
        if key != last_key and current_recs:
            groups.append(
                ShowGroup(show_name=current_name, recordings=current_recs)
            )
            current_recs = []
        if not current_recs:
            current_name = normalised
        current_recs.append(rec)
        last_key = key

    if current_recs:
        groups.append(
            ShowGroup(show_name=current_name, recordings=current_recs)
        )
    return groups



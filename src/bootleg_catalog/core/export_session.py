"""Export session model.

A temporary, in-memory workspace for building an export.  The session
holds a layout and a list of recordings.  It is intentionally isolated
from the catalog, repository, SQLite, and FFprobe.

LayoutModel → ExportSession → ShowGrouper → ResolvedExportDocument → Export
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from bootleg_catalog.models.export_recording import ExportRecording
from bootleg_catalog.models.layout_model import LayoutModel


class ExportSessionError(Exception):
    """Raised when an export session operation fails."""


_MARK_KINDS = ("divider", "chapter")


@dataclass
class SessionMark:
    """A free-position mark in the recording flow.

    ``before_recording`` is a global index into the session's recording
    list: ``0`` is before the first recording and ``len(recordings)`` is
    after the last one.  A mark therefore sits before a show header when
    it points at that show's first recording, and between recordings when
    it points inside a show.

    ``kind`` is ``"divider"`` today.  ``"chapter"`` is reserved for a
    future feature and renders exactly like a divider when present, so
    sessions written now will keep working without a format migration.
    """
    kind: str
    text: str
    before_recording: int

    def __post_init__(self) -> None:
        if self.kind not in _MARK_KINDS:
            raise ValueError(
                f"Unknown session mark kind {self.kind!r}.  "
                f"Valid values: {list(_MARK_KINDS)}"
            )
        if not isinstance(self.text, str):
            raise ValueError("Session mark text must be a string.")
        if (
            not isinstance(self.before_recording, int)
            or isinstance(self.before_recording, bool)
            or self.before_recording < 0
        ):
            raise ValueError(
                "Session mark before_recording must be a non-negative integer."
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "text": self.text,
            "before_recording": self.before_recording,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SessionMark:
        return cls(
            kind=data.get("kind", "divider"),
            text=data.get("text", ""),
            before_recording=data.get("before_recording", 0),
        )


class ExportSession:
    """A temporary workspace for building an export.

    The session is purely in-memory.  It does not touch the filesystem,
    database, or catalog in any way.

    Parameters
    ----------
    layout:
        The layout to use for this export session.
    """

    def __init__(self, layout: LayoutModel) -> None:
        self._layout = layout
        self._recordings: list[ExportRecording] = []
        self._marks: list[SessionMark] = []

    # -- Properties ------------------------------------------------------

    @property
    def layout(self) -> LayoutModel:
        """The layout used by this session."""
        return self._layout

    @layout.setter
    def layout(self, value: LayoutModel) -> None:
        self._layout = value

    @property
    def recordings(self) -> list[ExportRecording]:
        """A shallow copy of the current recordings list.

        The list is a copy so callers cannot mutate internal state
        directly, but the ``ExportRecording`` objects themselves are
        shared.
        """
        return list(self._recordings)

    @property
    def recording_count(self) -> int:
        """Number of recordings in the session."""
        return len(self._recordings)

    @property
    def marks(self) -> list[SessionMark]:
        """A shallow copy of the marks in flow order."""
        return list(self._marks)

    @property
    def mark_count(self) -> int:
        """Number of marks in the session."""
        return len(self._marks)

    def insert_mark(self, mark: SessionMark) -> None:
        """Insert *mark* at its ``before_recording`` position.

        Marks sharing a position keep insertion order (the new mark is
        appended after any existing marks at that position).
        """
        if mark.before_recording > len(self._recordings):
            raise ExportSessionError(
                f"Mark position {mark.before_recording} is past the end of "
                f"the recording list ({len(self._recordings)})."
            )
        self._marks.append(mark)
        self._sort_marks()

    def remove_mark(self, index: int) -> SessionMark:
        """Remove and return the mark at *index*."""
        if not 0 <= index < len(self._marks):
            raise ExportSessionError(f"No mark at index {index}.")
        return self._marks.pop(index)

    def update_mark(
        self,
        index: int,
        *,
        text: str | None = None,
        kind: str | None = None,
    ) -> SessionMark:
        """Update a mark's text and/or kind in place."""
        mark = self._mark_at(index)
        if text is not None:
            mark.text = text
        if kind is not None:
            if kind not in _MARK_KINDS:
                raise ExportSessionError(f"Unknown mark kind {kind!r}.")
            mark.kind = kind
        return mark

    def move_mark(self, index: int, new_index: int) -> SessionMark:
        """Move the mark at *index* to *new_index* in the mark list."""
        if not 0 <= index < len(self._marks):
            raise ExportSessionError(f"No mark at index {index}.")
        if not 0 <= new_index < len(self._marks):
            raise ExportSessionError(f"No mark position {new_index}.")
        mark = self._marks.pop(index)
        self._marks.insert(new_index, mark)
        return mark

    def move_mark_to_position(self, index: int, position: int) -> SessionMark:
        """Move a mark to a new ``before_recording`` flow position."""
        mark = self._mark_at(index)
        position = max(0, min(position, len(self._recordings)))
        mark.before_recording = position
        self._sort_marks()
        return mark

    def reorder_mark(
        self,
        mark: SessionMark,
        before_recording: int,
        *,
        before_mark: SessionMark | None = None,
        after_mark: SessionMark | None = None,
    ) -> SessionMark:
        """Move *mark* to a new flow position and relative mark order.

        Used by drag-and-drop: the mark is removed by identity, its
        ``before_recording`` is updated, and it is inserted immediately
        before *before_mark* or after *after_mark* when supplied.  With
        neither anchor it is placed after the last mark sharing the new
        position (or in sorted position order when none matches).
        """
        position = max(0, min(before_recording, len(self._recordings)))
        self._marks = [m for m in self._marks if m is not mark]
        mark.before_recording = position

        def _identity_index(target: SessionMark | None) -> int | None:
            if target is None:
                return None
            for idx, existing in enumerate(self._marks):
                if existing is target:
                    return idx
            return None

        insert_at: int | None = None
        if before_mark is not None:
            found = _identity_index(before_mark)
            if found is not None:
                insert_at = found
        if insert_at is None and after_mark is not None:
            found = _identity_index(after_mark)
            if found is not None:
                insert_at = found + 1
        if insert_at is None:
            same = [
                idx
                for idx, existing in enumerate(self._marks)
                if existing.before_recording == position
            ]
            if same:
                insert_at = same[-1] + 1
            else:
                insert_at = next(
                    (
                        idx
                        for idx, existing in enumerate(self._marks)
                        if existing.before_recording > position
                    ),
                    len(self._marks),
                )
        self._marks.insert(insert_at, mark)
        return mark

    # -- Mutation --------------------------------------------------------

    def add_recording(self, recording: ExportRecording) -> None:
        """Append a recording to the session.

        Parameters
        ----------
        recording:
            The recording to add.

        Raises
        ------
        ExportSessionError
            If a recording with the same ``source_path`` already exists.
        """
        if self._find_index(recording.source_path) is not None:
            raise ExportSessionError(
                f"A recording with path '{recording.source_path}' "
                f"already exists in the session."
            )
        self._recordings.append(recording)

    def remove_recording(self, source_path: str) -> ExportRecording:
        """Remove a recording by its source path.

        Parameters
        ----------
        source_path:
            The ``source_path`` of the recording to remove.

        Returns
        -------
        ExportRecording
            The removed recording.

        Raises
        ------
        ExportSessionError
            If no recording with the given path exists.
        """
        idx = self._find_index(source_path)
        if idx is None:
            raise ExportSessionError(
                f"No recording with path '{source_path}' in the session."
            )
        removed = self._recordings.pop(idx)
        # A mark before the removed recording stays at that boundary (it
        # now precedes the next recording); marks after it shift back.
        for mark in self._marks:
            if mark.before_recording > idx:
                mark.before_recording -= 1
        return removed

    def update_recording(
        self,
        source_path: str,
        recording: ExportRecording,
    ) -> None:
        """Replace a recording identified by *source_path*.

        The new recording's ``source_path`` must match the existing
        recording's path (identity is not transferable).

        Parameters
        ----------
        source_path:
            The path of the recording to replace.
        recording:
            The replacement recording.

        Raises
        ------
        ExportSessionError
            If no recording with the given path exists, or if the new
            recording's ``source_path`` does not match.
        """
        idx = self._find_index(source_path)
        if idx is None:
            raise ExportSessionError(
                f"No recording with path '{source_path}' in the session."
            )
        if recording.source_path != source_path:
            raise ExportSessionError(
                f"Replacement recording path '{recording.source_path}' "
                f"does not match target path '{source_path}'."
            )
        self._recordings[idx] = recording

    def move_recording(self, index: int, delta: int) -> ExportRecording:
        """Swap the recording at *index* with its neighbour at ``index+delta``.

        ``delta`` is ``-1`` (up) or ``+1`` (down).  Marks keep their
        ``before_recording`` indices: a mark that sat between the two
        swapped recordings stays between them, now relative to the new
        order.  Returns the moved recording (now at ``index+delta``).
        """
        if not 0 <= index < len(self._recordings):
            raise ExportSessionError(f"No recording at index {index}.")
        target = index + delta
        if not 0 <= target < len(self._recordings):
            raise ExportSessionError(
                f"Cannot move recording at index {index} by {delta}."
            )
        self._recordings[index], self._recordings[target] = (
            self._recordings[target],
            self._recordings[index],
        )
        return self._recordings[target]

    def clear_recordings(self) -> None:
        """Remove all recordings and marks from the session."""
        self._recordings.clear()
        self._marks.clear()

    def get_recording(self, source_path: str) -> ExportRecording:
        """Return the recording with the given *source_path*.

        Raises
        ------
        ExportSessionError
            If no recording with the given path exists.
        """
        idx = self._find_index(source_path)
        if idx is None:
            raise ExportSessionError(
                f"No recording with path '{source_path}' in the session."
            )
        return self._recordings[idx]

    # -- Internal --------------------------------------------------------

    def _mark_at(self, index: int) -> SessionMark:
        if not 0 <= index < len(self._marks):
            raise ExportSessionError(f"No mark at index {index}.")
        return self._marks[index]

    def _sort_marks(self) -> None:
        """Stable-sort marks by flow position, preserving ties."""
        self._marks.sort(key=lambda mark: mark.before_recording)

    def _find_index(self, source_path: str) -> int | None:
        """Return the index of the recording with *source_path*, or None."""
        for i, rec in enumerate(self._recordings):
            if rec.source_path == source_path:
                return i
        return None

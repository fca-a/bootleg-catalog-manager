"""Read-only table model over export-session recordings and marks."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QObject, Qt

from bootleg_catalog.core.export_session import SessionMark
from bootleg_catalog.models.export_recording import ExportRecording


class RecordingTableModel(QAbstractTableModel):
    """Read-only table model over recordings and free-position marks.

    Rows interleave recordings and marks in export flow order: marks
    pointing at position ``i`` appear just before the recording at index
    ``i`` (and marks at ``len(recordings)`` appear after the last row).
    Every row's payload is exposed through ``Qt.ItemDataRole.UserRole``:
    an :class:`ExportRecording` for recording rows and a
    :class:`SessionMark` for mark rows.  Rows are selectable but not
    editable.
    """

    COLUMNS: tuple[str, ...] = ("File", "Show", "Title", "Status")

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._recordings: list[ExportRecording] = []
        self._marks: list[SessionMark] = []
        # Each entry is ("recording", rec, rec_index) or
        # ("mark", mark, session_mark_index).
        self._rows: list[tuple[str, object, int]] = []

    def set_recordings(self, recordings: list[ExportRecording]) -> None:
        """Replace recording rows (keeps the reference, not a copy)."""
        self.set_content(recordings, [])

    def set_content(
        self,
        recordings: list[ExportRecording],
        marks: list[SessionMark],
    ) -> None:
        """Replace the interleaved recording/mark rows and reset the model."""
        self.beginResetModel()
        self._recordings = recordings
        self._marks = list(marks)
        self._rebuild_rows()
        self.endResetModel()

    def _rebuild_rows(self) -> None:
        marks_by_pos: dict[int, list[tuple[int, SessionMark]]] = {}
        count = len(self._recordings)
        for mark_index, mark in enumerate(self._marks):
            pos = max(0, min(mark.before_recording, count))
            marks_by_pos.setdefault(pos, []).append((mark_index, mark))
        rows: list[tuple[str, object, int]] = []
        for pos in range(count + 1):
            for mark_index, mark in marks_by_pos.get(pos, []):
                rows.append(("mark", mark, mark_index))
            if pos < count:
                rows.append(("recording", self._recordings[pos], pos))
        self._rows = rows

    def row_kind(self, row: int) -> str | None:
        """Return ``"recording"``, ``"mark"`` or ``None``."""
        if 0 <= row < len(self._rows):
            return self._rows[row][0]
        return None

    def recording_at(self, row: int) -> ExportRecording | None:
        """Return the recording at *row*, or ``None`` when out of range."""
        if 0 <= row < len(self._rows):
            kind, payload, _ = self._rows[row]
            if kind == "recording":
                return payload  # type: ignore[return-value]
        return None

    def mark_at(self, row: int) -> SessionMark | None:
        """Return the mark at *row*, or ``None`` when out of range."""
        if 0 <= row < len(self._rows):
            kind, payload, _ = self._rows[row]
            if kind == "mark":
                return payload  # type: ignore[return-value]
        return None

    def mark_index_at(self, row: int) -> int | None:
        """Return the session mark index for a mark row, else ``None``."""
        if 0 <= row < len(self._rows):
            kind, _payload, index = self._rows[row]
            if kind == "mark":
                return index
        return None

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self.COLUMNS)

    def data(  # noqa: N802
        self,
        index: QModelIndex,
        role: Qt.ItemDataRole = Qt.ItemDataRole.DisplayRole,
    ) -> object:
        if not index.isValid() or not 0 <= index.row() < len(self._rows):
            return None
        kind, payload, _ = self._rows[index.row()]
        if role == Qt.ItemDataRole.UserRole:
            return payload
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        column = index.column()
        if kind == "mark":
            mark: SessionMark = payload  # type: ignore[assignment]
            if column == 0:
                return mark.text or "Divider"
            if column == 1:
                return "Divider"
            return ""
        rec: ExportRecording = payload  # type: ignore[assignment]
        if column == 0:
            return Path(rec.source_path).name
        if column == 1:
            return rec.show or "\u2014"
        if column == 2:
            return rec.title or "\u2014"
        if column == 3:
            return "Error" if rec.probe_error else "OK"
        return None

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:  # noqa: N802
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        return Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable

    def headerData(  # noqa: N802
        self,
        section: int,
        orientation: Qt.Orientation,
        role: Qt.ItemDataRole = Qt.ItemDataRole.DisplayRole,
    ) -> object:
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if orientation == Qt.Orientation.Horizontal and 0 <= section < len(
            self.COLUMNS,
        ):
            return self.COLUMNS[section]
        return None

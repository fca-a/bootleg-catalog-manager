"""Read-only table model over export-session recordings and marks."""

from __future__ import annotations

import struct
from pathlib import Path

from PySide6.QtCore import (
    QAbstractTableModel,
    QByteArray,
    QMimeData,
    QModelIndex,
    QObject,
    Qt,
    Signal,
)
from PySide6.QtGui import QFont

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

    COLUMNS: tuple[str, ...] = ("File", "Show", "Date", "Status")
    MARK_ROW_MIME = "application/x-bootleg-mark-row"

    drop_completed = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._recordings: list[ExportRecording] = []
        self._marks: list[SessionMark] = []
        # Each entry is ("recording", rec, rec_index) or
        # ("mark", mark, session_mark_index).
        self._rows: list[tuple[str, object, int]] = []
        self._session = None
        self._mark_reorder_handler = None

    def set_session(self, session) -> None:
        """Attach the owning session so drops mutate its mark list."""
        self._session = session

    def set_mark_reorder_handler(self, handler) -> None:
        """Register a callback ``(mark, before, before_mark, after_mark)``."""
        self._mark_reorder_handler = handler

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

    def row_item(self, row: int) -> tuple[str, object] | None:
        """Return ``("recording"|"mark", payload)`` for *row*."""
        if 0 <= row < len(self._rows):
            kind, payload, _ = self._rows[row]
            return kind, payload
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
        if role == Qt.ItemDataRole.FontRole:
            # Chapter marks stand out: render their row bold so they are
            # distinguishable from dividers at a glance.
            if kind == "mark" and getattr(payload, "kind", "divider") == "chapter":
                font = QFont()
                font.setBold(True)
                return font
            return None
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        column = index.column()
        if kind == "mark":
            mark: SessionMark = payload  # type: ignore[assignment]
            is_chapter = getattr(mark, "kind", "divider") == "chapter"
            label = "Chapter" if is_chapter else "Divider"
            if column == 0:
                return mark.text or label
            if column == 1:
                return label
            return ""
        rec: ExportRecording = payload  # type: ignore[assignment]
        if column == 0:
            return Path(rec.source_path).name
        if column == 1:
            return rec.show or "\u2014"
        if column == 2:
            return rec.date or ""
        if column == 3:
            return "Error" if rec.probe_error else "OK"
        return None

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:  # noqa: N802
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        result = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        result |= Qt.ItemFlag.ItemIsDropEnabled
        if self.row_kind(index.row()) == "mark":
            result |= Qt.ItemFlag.ItemIsDragEnabled
        return result

    def supportedDropActions(self) -> Qt.DropAction:  # noqa: N802
        return Qt.DropAction.MoveAction

    def mimeTypes(self) -> list[str]:  # noqa: N802
        return [self.MARK_ROW_MIME]

    def mimeData(self, indexes: list[QModelIndex]) -> QMimeData | None:  # noqa: N802
        if not indexes:
            return None
        index = indexes[0]
        if not index.isValid() or self.row_kind(index.row()) != "mark":
            return None
        mime = QMimeData()
        mime.setData(
            self.MARK_ROW_MIME,
            QByteArray(struct.pack("<i", index.row())),
        )
        return mime

    def canDropMimeData(  # noqa: N802
        self,
        data: QMimeData | None,
        action: Qt.DropAction,
        row: int,
        column: int,
        parent: QModelIndex,
    ) -> bool:
        if (
            action == Qt.DropAction.MoveAction
            and data is not None
            and data.hasFormat(self.MARK_ROW_MIME)
        ):
            return True
        return super().canDropMimeData(data, action, row, column, parent)

    def dropMimeData(  # noqa: N802
        self,
        data: QMimeData | None,
        action: Qt.DropAction,
        row: int,
        column: int,
        parent: QModelIndex,
    ) -> bool:
        if action != Qt.DropAction.MoveAction:
            return False
        if data is None or not data.hasFormat(self.MARK_ROW_MIME):
            return False
        raw = bytes(data.data(self.MARK_ROW_MIME))
        if len(raw) < 4:
            return False
        try:
            source_row = struct.unpack("<i", raw[:4])[0]
        except struct.error:
            return False
        if not 0 <= source_row < len(self._rows):
            return False
        kind, payload, _ = self._rows[source_row]
        if kind != "mark":
            return False
        dragged: SessionMark = payload  # type: ignore[assignment]

        if row >= 0:
            target_row = row
        elif parent.isValid():
            target_row = parent.row()
        else:
            target_row = len(self._rows)
        target_row = max(0, min(target_row, len(self._rows)))

        new_before = sum(
            1 for row_kind, _payload, _idx in self._rows[:target_row]
            if row_kind == "recording"
        )

        before_mark: SessionMark | None = None
        after_mark: SessionMark | None = None
        if target_row < len(self._rows):
            target_kind, target_payload, _ = self._rows[target_row]
            if target_kind == "mark":
                before_mark = target_payload  # type: ignore[assignment]
            elif row >= 0 and target_row > 0:
                prev_kind, prev_payload, _ = self._rows[target_row - 1]
                if prev_kind == "mark":
                    after_mark = prev_payload  # type: ignore[assignment]

        # Dropping a mark on itself is a no-op.
        if before_mark is dragged or after_mark is dragged:
            return True

        if self._mark_reorder_handler is not None:
            result = self._mark_reorder_handler(
                dragged, new_before, before_mark, after_mark,
            )
            if result is False:
                return False
        elif self._session is not None:
            self._session.reorder_mark(
                dragged, new_before,
                before_mark=before_mark, after_mark=after_mark,
            )
        else:
            self._reorder_local(
                dragged, new_before,
                before_mark=before_mark, after_mark=after_mark,
            )

        self.beginResetModel()
        if self._session is not None:
            self._recordings = self._session.recordings
            self._marks = self._session.marks
        self._rebuild_rows()
        self.endResetModel()
        self.drop_completed.emit()
        return True

    def _reorder_local(
        self,
        mark: SessionMark,
        position: int,
        *,
        before_mark: SessionMark | None = None,
        after_mark: SessionMark | None = None,
    ) -> None:
        """Standalone-model fallback when no session is attached."""
        position = max(0, min(position, len(self._recordings)))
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
                idx for idx, existing in enumerate(self._marks)
                if existing.before_recording == position
            ]
            if same:
                insert_at = same[-1] + 1
            else:
                insert_at = next(
                    (
                        idx for idx, existing in enumerate(self._marks)
                        if existing.before_recording > position
                    ),
                    len(self._marks),
                )
        self._marks.insert(insert_at, mark)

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

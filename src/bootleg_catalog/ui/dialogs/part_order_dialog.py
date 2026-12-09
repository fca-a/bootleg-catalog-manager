"""Part order dialog — reorder the files of a multi-part recording.

Shows the selected files as a list of basenames (the full path lives in
each item's tooltip) with Move Up / Move Down buttons; drag-and-drop row
reordering is also supported.  The first item is part 1.  The caller
reads :attr:`ordered_paths` after ``exec()``: the reordered list on
Accept, ``None`` on Cancel/close.

Pure UI: no probing, no session, no Catalog/SQLite.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

_PATH_ROLE = int(Qt.ItemDataRole.UserRole)


class PartOrderDialog(QDialog):
    """Ask the user to order N files; the first item is part 1."""

    def __init__(
        self,
        paths: list[str] | tuple[str, ...],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._cancelled = False

        self.setWindowTitle(self.tr("Choose the Part Order"))
        self.setMinimumSize(460, 320)

        layout = QVBoxLayout(self)
        layout.addWidget(
            QLabel(
                self.tr("Drag the rows or use the buttons to order the parts. "
                "The first item is part 1."),
                self,
            )
        )

        self._list = QListWidget(self)
        self._list.setObjectName("partList")
        self._list.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        # Bonus: let the user drag rows into order.  The paths travel in
        # each item's UserRole data, so internal moves keep them intact.
        self._list.setDragDropMode(
            QAbstractItemView.DragDropMode.InternalMove
        )
        for path in paths:
            item = QListWidgetItem(Path(path).name, self._list)
            item.setData(_PATH_ROLE, path)
            item.setToolTip(path)
        if self._list.count():
            self._list.setCurrentRow(0)
        layout.addWidget(self._list, stretch=1)

        move_row = QHBoxLayout()
        self._up_btn = QPushButton(self.tr("Move Up"), self)
        self._up_btn.setObjectName("moveUpButton")
        self._up_btn.clicked.connect(lambda: self._move_current(-1))
        self._down_btn = QPushButton(self.tr("Move Down"), self)
        self._down_btn.setObjectName("moveDownButton")
        self._down_btn.clicked.connect(lambda: self._move_current(1))
        move_row.addWidget(self._up_btn)
        move_row.addWidget(self._down_btn)
        move_row.addStretch()
        layout.addLayout(move_row)

        self._buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        self._buttons.accepted.connect(self.accept)
        self._buttons.rejected.connect(self.reject)
        layout.addWidget(self._buttons)

        self._list.currentRowChanged.connect(self._sync_buttons)
        self._sync_buttons()

    # -- Result accessors ----------------------------------------------------

    @property
    def ordered_paths(self) -> list[str] | None:
        """The reordered paths after Accept; ``None`` when cancelled."""
        if self._cancelled:
            return None
        return [
            self._list.item(row).data(_PATH_ROLE)
            for row in range(self._list.count())
        ]

    # -- Reordering ----------------------------------------------------------

    def _move_current(self, offset: int) -> None:
        """Move the selected row by *offset* (-1 up, +1 down)."""
        row = self._list.currentRow()
        target = row + offset
        if row < 0 or target < 0 or target >= self._list.count():
            return
        item = self._list.takeItem(row)
        self._list.insertItem(target, item)
        self._list.setCurrentRow(target)

    def _sync_buttons(self, *_args) -> None:
        """Keep OK/Move states in step with the list and selection.

        OK stays disabled below two items (defensive: the Add Media flow
        only opens this dialog with two or more files).
        """
        count = self._list.count()
        ok = self._buttons.button(QDialogButtonBox.StandardButton.Ok)
        if ok is not None:
            ok.setEnabled(count >= 2)
        row = self._list.currentRow()
        self._up_btn.setEnabled(row > 0)
        self._down_btn.setEnabled(0 <= row < count - 1)

    # -- Cancellation tracking -----------------------------------------------

    def reject(self) -> None:
        self._cancelled = True
        super().reject()

    def done(self, code: int) -> None:
        if code == int(QDialog.DialogCode.Rejected):
            self._cancelled = True
        super().done(code)

"""A flow layout that wraps items onto additional rows.

Implemented on top of :class:`QGridLayout` so item ownership stays on the
C++ side.  A pure-Python ``QLayout`` subclass that stores ``QWidgetItem``
wrappers in a list makes every window part of a Python GC cycle, and
collecting such a cycle while Qt is alive crashed the process on Windows.

Items are added with the normal ``addWidget()`` / ``addItem()`` API; the
geometry is recomputed left-to-right, starting a new row whenever the
next item does not fit in the available width.
"""

from __future__ import annotations

from PySide6.QtCore import QPoint, QRect, QSize, Qt
from PySide6.QtWidgets import QGridLayout, QWidget


class FlowLayout(QGridLayout):
    """Lay items out left-to-right, wrapping to new rows as needed."""

    def __init__(
        self,
        parent: QWidget | None = None,
        margin: int = 0,
        h_spacing: int = -1,
        v_spacing: int = -1,
    ) -> None:
        super().__init__(parent)
        self._h_spacing = h_spacing
        self._v_spacing = v_spacing
        if parent is not None:
            self.setContentsMargins(margin, margin, margin, margin)

    # -- QLayout API ------------------------------------------------------

    def expandingDirections(self):  # noqa: N802 (Qt API)
        return Qt.Orientations(0)

    def hasHeightForWidth(self) -> bool:  # noqa: N802 (Qt API)
        return True

    def heightForWidth(self, width: int) -> int:  # noqa: N802 (Qt API)
        return self._do_layout(QRect(0, 0, width, 0), True)

    def setGeometry(self, rect: QRect) -> None:  # noqa: N802 (Qt API)
        super().setGeometry(rect)
        self._do_layout(rect, False)

    def sizeHint(self) -> QSize:  # noqa: N802 (Qt API)
        return self.minimumSize()

    def minimumSize(self) -> QSize:  # noqa: N802 (Qt API)
        size = QSize()
        for index in range(self.count()):
            item = self.itemAt(index)
            if item is not None:
                size = size.expandedTo(item.minimumSize())
        margins = self.contentsMargins()
        size += QSize(
            margins.left() + margins.right(),
            margins.top() + margins.bottom(),
        )
        return size

    # -- Geometry ---------------------------------------------------------

    def _do_layout(self, rect: QRect, test_only: bool) -> int:
        margins = self.contentsMargins()
        effective = rect.adjusted(
            margins.left(),
            margins.top(),
            -margins.right(),
            -margins.bottom(),
        )
        x = effective.x()
        y = effective.y()
        line_height = 0

        space_x = self._h_spacing
        if space_x < 0:
            space_x = self.horizontalSpacing()
            if space_x < 0:
                space_x = 6
        space_y = self._v_spacing
        if space_y < 0:
            space_y = self.verticalSpacing()
            if space_y < 0:
                space_y = 6

        for index in range(self.count()):
            item = self.itemAt(index)
            if item is None:
                continue
            hint = item.sizeHint()
            next_x = x + hint.width() + space_x
            if next_x - space_x > effective.right() and line_height > 0:
                x = effective.x()
                y = y + line_height + space_y
                next_x = x + hint.width() + space_x
                line_height = 0
            if not test_only:
                item.setGeometry(QRect(QPoint(x, y), hint))
            x = next_x
            line_height = max(line_height, hint.height())

        return y + line_height - rect.y() + margins.bottom()

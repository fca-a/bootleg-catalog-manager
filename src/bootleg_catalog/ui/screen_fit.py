"""Helpers for fitting dialogs onto small screens."""

from __future__ import annotations

from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QDialog


def clamp_to_screen(
    dialog: QDialog,
    *,
    max_w_frac: float = 0.90,
    max_h_frac: float = 0.85,
    min_w: int = 400,
    min_h: int = 300,
) -> None:
    """Clamp a dialog's size to the primary screen's available geometry.

    Call after all widgets/layouts are added and before exec()/show().
    First caps the minimum size (so setMinimumSize doesn't fight the
    clamp), then shrinks the current size if it exceeds the caps.
    """
    screen = QGuiApplication.primaryScreen()
    if screen is None:
        return
    avail = screen.availableGeometry()
    max_w = max(min_w, int(avail.width() * max_w_frac))
    max_h = max(min_h, int(avail.height() * max_h_frac))
    dialog.setMinimumSize(
        min(dialog.minimumWidth(), max_w),
        min(dialog.minimumHeight(), max_h),
    )
    dialog.resize(
        min(dialog.width(), max_w),
        min(dialog.height(), max_h),
    )

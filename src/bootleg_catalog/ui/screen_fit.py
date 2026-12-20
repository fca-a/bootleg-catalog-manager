"""Helpers for fitting dialogs onto small screens."""

from __future__ import annotations

from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QDialog

# A dialog below this is unreadable even when it technically fits.
FLOOR_W = 520
FLOOR_H = 420


def clamp_to_screen(
    dialog: QDialog,
    *,
    max_w_frac: float = 0.90,
    max_h_frac: float = 0.85,
    min_w: int = FLOOR_W,
    min_h: int = FLOOR_H,
) -> None:
    """Size *dialog* so it opens fully visible and readable.

    Call after all widgets/layouts are added and before exec()/show().

    Earlier versions clamped ``dialog.width()``/``height()``, which
    before the first show are unpolished values — often far smaller than
    the layout needs, so dialogs opened as a tiny box with clipped
    content.  The desired size now comes from the layout itself:

    * start from ``sizeHint()`` expanded to ``minimumSizeHint()`` (and
      to the dialog's current size, so an explicit resize is kept);
    * lift it to a readable floor (520 x 420), itself capped by the
      screen so a small display never forces an oversized minimum;
    * cap it to the available geometry: width <= 90%, height <= 85%
      (a tall form then scrolls instead of overflowing);
    * centre the dialog in the available area so its title bar can
      never open off-screen.
    """
    screen = QGuiApplication.primaryScreen()
    if screen is None:
        return
    avail = screen.availableGeometry()
    max_w = max(1, int(avail.width() * max_w_frac))
    max_h = max(1, int(avail.height() * max_h_frac))
    floor_w = min(min_w, max_w)
    floor_h = min(min_h, max_h)
    # Cap the dialog's own minimum first: an oversized minimum (a form
    # that demands 900 px of height) would otherwise win inside resize().
    dialog.setMinimumSize(
        min(dialog.minimumWidth(), max_w),
        min(dialog.minimumHeight(), max_h),
    )
    hint = dialog.sizeHint()
    min_hint = dialog.minimumSizeHint()
    want_w = max(
        dialog.width(), hint.width(), min_hint.width(), floor_w,
        dialog.minimumWidth(),
    )
    want_h = max(
        dialog.height(), hint.height(), min_hint.height(), floor_h,
        dialog.minimumHeight(),
    )
    dialog.resize(min(want_w, max_w), min(want_h, max_h))
    # Centre on the available geometry, clamped inside it.
    frame = dialog.frameGeometry()
    dialog.move(
        avail.x() + max(0, (avail.width() - frame.width()) // 2),
        avail.y() + max(0, (avail.height() - frame.height()) // 2),
    )

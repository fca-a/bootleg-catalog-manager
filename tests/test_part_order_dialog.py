"""Tests for PartOrderDialog (L15.6.2a multi-part add flow)."""

from __future__ import annotations

import gc
import os

import pytest

from bootleg_catalog.ui.dialogs.part_order_dialog import PartOrderDialog

from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtWidgets import (
    QApplication,
    QDialogButtonBox,
    QListWidget,
    QPushButton,
)


# ---------------------------------------------------------------------------
# Fixtures (copied per test-file isolation rule — no cross-imports)
# ---------------------------------------------------------------------------

@pytest.fixture
def qt_app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


@pytest.fixture(autouse=True)
def _drain_deferred_deletes(qt_app):
    """Flush queued Qt deferred deletes while live widgets are held.

    See test_export_preview_window for the full rationale (deferred-delete
    re-entrancy crash) and the gc.collect() standing fix for shutdown
    heap corruption.
    """
    yield
    live_widgets = list(qt_app.topLevelWidgets())
    if live_widgets:
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        live_widgets.clear()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    gc.collect()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_PATH_A = "C:/rips/show/VIDEO_TS/VTS_01_1.VOB"
_PATH_B = "C:/rips/show/VIDEO_TS/VTS_01_2.VOB"
_PATH_C = "C:/rips/show/VIDEO_TS/VTS_01_3.VOB"


def _list_widget(dialog: PartOrderDialog) -> QListWidget:
    widget = dialog.findChild(QListWidget)
    assert widget is not None
    return widget


def _list_texts(dialog: PartOrderDialog) -> list[str]:
    lst = _list_widget(dialog)
    return [lst.item(row).text() for row in range(lst.count())]


def _click(dialog: PartOrderDialog, button: QDialogButtonBox.StandardButton) -> None:
    box = dialog.findChild(QDialogButtonBox)
    assert box is not None
    box.button(button).click()


def _move_button(dialog: PartOrderDialog, name: str) -> QPushButton:
    button = dialog.findChild(QPushButton, name)
    assert button is not None
    return button


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_constructor_shows_all_basenames(qt_app) -> None:
    dialog = PartOrderDialog([_PATH_A, _PATH_B, _PATH_C])

    assert _list_texts(dialog) == [
        "VTS_01_1.VOB",
        "VTS_01_2.VOB",
        "VTS_01_3.VOB",
    ]
    # Full paths live in the item data (and the tooltip) rather than in
    # a second label per row.
    lst = _list_widget(dialog)
    assert lst.item(0).data(Qt.ItemDataRole.UserRole) == _PATH_A
    assert lst.item(2).toolTip() == _PATH_C
    assert dialog.windowTitle() == "Choose the Part Order"


def test_default_order_is_input_order(qt_app) -> None:
    dialog = PartOrderDialog([_PATH_A, _PATH_B, _PATH_C])

    assert dialog.ordered_paths == [_PATH_A, _PATH_B, _PATH_C]

    _click(dialog, QDialogButtonBox.StandardButton.Ok)
    assert dialog.ordered_paths == [_PATH_A, _PATH_B, _PATH_C]


def test_move_down_reorders(qt_app) -> None:
    dialog = PartOrderDialog([_PATH_A, _PATH_B, _PATH_C])
    _list_widget(dialog).setCurrentRow(0)

    _move_button(dialog, "moveDownButton").click()

    assert dialog.ordered_paths == [_PATH_B, _PATH_A, _PATH_C]


def test_move_up_restores_previous_order(qt_app) -> None:
    dialog = PartOrderDialog([_PATH_A, _PATH_B, _PATH_C])
    lst = _list_widget(dialog)
    lst.setCurrentRow(0)
    _move_button(dialog, "moveDownButton").click()

    _move_button(dialog, "moveUpButton").click()

    assert dialog.ordered_paths == [_PATH_A, _PATH_B, _PATH_C]


def test_moves_stop_at_the_edges(qt_app) -> None:
    dialog = PartOrderDialog([_PATH_A, _PATH_B, _PATH_C])
    lst = _list_widget(dialog)

    lst.setCurrentRow(0)
    assert not _move_button(dialog, "moveUpButton").isEnabled()
    assert _move_button(dialog, "moveDownButton").isEnabled()

    lst.setCurrentRow(lst.count() - 1)
    assert _move_button(dialog, "moveUpButton").isEnabled()
    assert not _move_button(dialog, "moveDownButton").isEnabled()


def test_cancel_gives_none(qt_app) -> None:
    dialog = PartOrderDialog([_PATH_A, _PATH_B, _PATH_C])

    _click(dialog, QDialogButtonBox.StandardButton.Cancel)

    assert dialog.ordered_paths is None


def test_ok_disabled_below_two_items(qt_app) -> None:
    """Defensive: an empty or one-item list can never be accepted."""
    for paths in ([], [_PATH_A]):
        dialog = PartOrderDialog(paths)
        box = dialog.findChild(QDialogButtonBox)
        assert box is not None
        assert not box.button(QDialogButtonBox.StandardButton.Ok).isEnabled()


def test_ok_enabled_for_two_or_more(qt_app) -> None:
    dialog = PartOrderDialog([_PATH_A, _PATH_B])
    box = dialog.findChild(QDialogButtonBox)
    assert box is not None
    assert box.button(QDialogButtonBox.StandardButton.Ok).isEnabled()

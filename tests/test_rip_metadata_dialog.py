"""Tests for RipMetadataDialog's format-label choices."""

from __future__ import annotations

import gc
import os

import pytest
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication, QComboBox

from bootleg_catalog.ui.dialogs.rip_metadata_dialog import (
    FORMAT_SUGGESTIONS,
    RipMetadataDialog,
)


@pytest.fixture
def qt_app():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


@pytest.fixture(autouse=True)
def _drain_deferred_deletes(qt_app):
    yield
    live_widgets = list(qt_app.topLevelWidgets())
    if live_widgets:
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        live_widgets.clear()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
    gc.collect()


EXPECTED_FORMATS = [
    "DVD",
    "VIDEO_TS",
    "VOB + Small files",
    "VOB with Smalls",
    "Blu-ray",
    "BDMV",
    "BD",
    "BDMV + Smalls",
]


def test_format_combo_offers_dvd_and_bluray_labels(qt_app) -> None:
    """All eight DVD and Blu-ray label conventions are selectable."""
    dialog = RipMetadataDialog()

    combo = dialog.findChild(QComboBox, "formatCombo")
    assert combo is not None
    texts = [combo.itemText(i) for i in range(combo.count())]

    assert texts == EXPECTED_FORMATS
    assert set(FORMAT_SUGGESTIONS) == set(EXPECTED_FORMATS)
    assert len(texts) == 8

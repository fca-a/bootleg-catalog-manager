"""Tests for the i18n foundation (translator installation)."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from bootleg_catalog.i18n.translator import install_translator


def test_english_is_a_noop() -> None:
    """English is the source language: nothing to install."""
    app = Mock()

    install_translator(app, "en")

    app.installTranslator.assert_not_called()
    assert "_bootleg_translator" not in app.__dict__


def test_empty_language_is_a_noop() -> None:
    app = Mock()

    install_translator(app, "")

    app.installTranslator.assert_not_called()


def test_missing_qm_is_a_noop() -> None:
    """A language without a compiled catalogue is a no-op, not a crash."""
    app = Mock()

    install_translator(app, "fr")

    app.installTranslator.assert_not_called()
    assert "_bootleg_translator" not in app.__dict__


@pytest.mark.skip(
    reason="No compiled .qm in the repo; run i18n/build.py to exercise "
    "real translator loading.",
)
def test_real_qm_translates_sample_string() -> None:
    from PySide6.QtCore import QCoreApplication, QTranslator

    from bootleg_catalog.i18n.translator import install_translator

    app = QCoreApplication.instance() or QCoreApplication([])
    install_translator(app, "es")

    assert QTranslator is not None
    assert QCoreApplication.translate("SettingsDialog", "Settings") == (
        "Configuración"
    )

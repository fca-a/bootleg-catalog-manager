"""Tests for AddRecordingDialog, EditExportRecordingDialog, and the ScreenshotManagerDialog rip hint (L15.8.1)."""

from __future__ import annotations

import os
from dataclasses import replace

import pytest

from bootleg_catalog.app.application import BootlegCatalogApplication
from bootleg_catalog.core.settings_service import AppSettings
from bootleg_catalog.models.export_recording import ExportRecording
from bootleg_catalog.ui.dialogs.export_recording_dialog import (
    AddRecordingDialog,
    EditExportRecordingDialog,
    _ExportRecordingFormDialog,
)
from bootleg_catalog.ui.dialogs.screenshot_manager_dialog import (
    ScreenshotManagerDialog,
)

from PySide6.QtWidgets import QLabel


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def qt_app() -> BootlegCatalogApplication:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = BootlegCatalogApplication.instance()
    if app is None:
        app = BootlegCatalogApplication([])
    return app


def _make_recording(**overrides) -> ExportRecording:
    defaults = dict(
        source_path="/media/concert.mkv",
        extension=".mkv",
        file_size=2_500_000_000,
        duration=7421.0,
        container_format="matroska,webm",
        video_codec="h264",
        video_width=1920,
        video_height=1080,
        frame_rate=29.97,
        pixel_format="yuv420p",
        audio_codec="aac",
        audio_channels=2,
        audio_sample_rate=48000,
        audio_bitrate=192000,
    )
    defaults.update(overrides)
    return ExportRecording(**defaults)


def _make_settings(**overrides) -> AppSettings:
    defaults = dict(
        source_suggestions=["Audience", "Blu-ray", "DVD"],
        type_suggestions=["Housecam", "Fancam", "Pro-shot"],
        quality_suggestions=["Excellent", "Good", "Fair"],
    )
    defaults.update(overrides)
    return AppSettings(**defaults)


# ---------------------------------------------------------------------------
# AddRecordingDialog — technical fields
# ---------------------------------------------------------------------------

class TestAddRecordingTechnicalFields:
    def test_loads_technical_fields(self, qt_app: BootlegCatalogApplication) -> None:
        rec = _make_recording()
        dlg = AddRecordingDialog(rec, _make_settings())

        assert dlg._tech_labels["Extension"].text() == ".mkv"
        assert "h264" in dlg._tech_labels["Video Codec"].text()
        assert "aac" in dlg._tech_labels["Audio Codec"].text()
        assert "1920" in dlg._tech_labels["Resolution"].text()
        assert "1080" in dlg._tech_labels["Resolution"].text()

    def test_technical_labels_are_readonly(self, qt_app: BootlegCatalogApplication) -> None:
        rec = _make_recording()
        dlg = AddRecordingDialog(rec, _make_settings())

        from PySide6.QtCore import Qt
        for lbl in dlg._tech_labels.values():
            flags = lbl.textInteractionFlags()
            assert flags & Qt.TextInteractionFlag.TextSelectableByMouse


# ---------------------------------------------------------------------------
# AddRecordingDialog — archival defaults
# ---------------------------------------------------------------------------

class TestAddRecordingArchivalDefaults:
    def test_empty_archival_fields(self, qt_app: BootlegCatalogApplication) -> None:
        rec = _make_recording()
        dlg = AddRecordingDialog(rec, _make_settings())

        assert dlg.date_edit.text() == ""
        assert dlg.venue_edit.text() == ""
        assert dlg.notes_edit.toPlainText() == ""
        assert dlg.description_edit.toPlainText() == ""

    def test_master_defaults_to_unknown(self, qt_app: BootlegCatalogApplication) -> None:
        rec = _make_recording()
        dlg = AddRecordingDialog(rec, _make_settings())

        assert dlg.master_edit.currentText() == "Unknown"


# ---------------------------------------------------------------------------
# AddRecordingDialog — Trade Status combo (L15.9.5)
# ---------------------------------------------------------------------------

class TestTradeStatusCombo:
    def test_editable_combo_saves_nft_and_none(self, qt_app: BootlegCatalogApplication) -> None:
        settings = _make_settings(trade_status_suggestions=["NFT", "NFTF"])
        dlg = AddRecordingDialog(_make_recording(), settings)

        assert dlg.trade_status_edit.isEditable()
        assert dlg.trade_status_edit.findText("NFT") >= 0
        assert dlg.trade_status_edit.findText("NFTF") >= 0

        dlg.trade_status_edit.setEditText("NFT")
        dlg._on_save()
        assert dlg.result_recording is not None
        assert dlg.result_recording.trade_status == "NFT"

        # Blank stays unset (None), like the other archival fields.
        blank_dlg = AddRecordingDialog(_make_recording(), settings)
        blank_dlg._on_save()
        assert blank_dlg.result_recording is not None
        assert blank_dlg.result_recording.trade_status is None

    def test_nft_shows_date_field(self, qt_app: BootlegCatalogApplication) -> None:
        settings = _make_settings(trade_status_suggestions=["NFT", "NFTF"])
        dlg = AddRecordingDialog(_make_recording(), settings)

        dlg.trade_status_edit.setEditText("NFT")

        assert not dlg.trade_status_date_edit.isHidden()
        assert not dlg.trade_status_date_label.isHidden()

    def test_nftf_hides_date_field(self, qt_app: BootlegCatalogApplication) -> None:
        settings = _make_settings(trade_status_suggestions=["NFT", "NFTF"])
        dlg = AddRecordingDialog(_make_recording(), settings)

        dlg.trade_status_edit.setEditText("NFT")
        dlg.trade_status_edit.setEditText("NFTF")

        assert dlg.trade_status_date_edit.isHidden()
        assert dlg.trade_status_date_label.isHidden()

    def test_save_persists_nft_date(
        self, qt_app: BootlegCatalogApplication,
    ) -> None:
        settings = _make_settings(trade_status_suggestions=["NFT", "NFTF"])
        dlg = AddRecordingDialog(_make_recording(), settings)

        dlg.trade_status_edit.setEditText("NFT")
        dlg.trade_status_date_edit.setText("2026-12-31")
        dlg._on_save()

        assert dlg.result_recording is not None
        assert dlg.result_recording.trade_status == "NFT"
        assert dlg.result_recording.trade_status_date == "2026-12-31"

    def test_save_drops_date_for_nftf(
        self, qt_app: BootlegCatalogApplication,
    ) -> None:
        rec = _make_recording(
            trade_status="NFTF", trade_status_date="2026-12-31",
        )
        dlg = EditExportRecordingDialog(rec, _make_settings())

        dlg._on_save()

        assert dlg.result_recording is not None
        assert dlg.result_recording.trade_status == "NFTF"
        assert dlg.result_recording.trade_status_date is None

    def test_edit_prefills_nft_date(
        self, qt_app: BootlegCatalogApplication,
    ) -> None:
        rec = _make_recording(
            trade_status="NFT", trade_status_date="2026-12-31",
        )
        dlg = EditExportRecordingDialog(rec, _make_settings())

        assert dlg.trade_status_date_edit.text() == "2026-12-31"
        assert not dlg.trade_status_date_edit.isHidden()

    def test_trade_rule_prefills_and_is_always_visible(
        self, qt_app: BootlegCatalogApplication,
    ) -> None:
        """Trade Rule is independent free text: filled, never hidden."""
        rec = _make_recording(trade_rule="2:1")
        dlg = EditExportRecordingDialog(rec, _make_settings())

        assert dlg.trade_rule_edit.text() == "2:1"
        assert not dlg.trade_rule_edit.isHidden()
        # Not conditional on trade_status like Trade Status Date.
        dlg.trade_status_edit.setEditText("NFTF")
        assert not dlg.trade_rule_edit.isHidden()

    def test_trade_rule_blank_when_unset(
        self, qt_app: BootlegCatalogApplication,
    ) -> None:
        dlg = EditExportRecordingDialog(_make_recording(), _make_settings())
        assert dlg.trade_rule_edit.text() == ""

    def test_save_persists_trimmed_trade_rule(
        self, qt_app: BootlegCatalogApplication,
    ) -> None:
        dlg = EditExportRecordingDialog(_make_recording(), _make_settings())
        dlg.trade_rule_edit.setText("  1:1  ")
        dlg._on_save()
        assert dlg.result_recording.trade_rule == "1:1"

    def test_save_blank_trade_rule_stores_none(
        self, qt_app: BootlegCatalogApplication,
    ) -> None:
        rec = _make_recording(trade_rule="2:1")
        dlg = EditExportRecordingDialog(rec, _make_settings())
        dlg.trade_rule_edit.setText("   ")
        dlg._on_save()
        assert dlg.result_recording.trade_rule is None


# ---------------------------------------------------------------------------
# AddRecordingDialog — probe error
# ---------------------------------------------------------------------------

class TestAddRecordingProbeError:
    def test_probe_error_shows_warning(self, qt_app: BootlegCatalogApplication) -> None:
        rec = _make_recording(probe_error="FFprobe timed out")
        dlg = AddRecordingDialog(rec, _make_settings())

        # The warning label should contain the error text
        # Find it by checking all labels in the dialog
        from PySide6.QtWidgets import QLabel
        found = False
        for child in dlg.findChildren(QLabel):
            if "FFprobe timed out" in child.text():
                found = True
                break
        assert found, "Warning label with probe_error text not found"

    def test_probe_error_allows_archival_editing(self, qt_app: BootlegCatalogApplication) -> None:
        rec = _make_recording(probe_error="FFprobe failed")
        dlg = AddRecordingDialog(rec, _make_settings())

        # The archival fields should still be editable
        dlg.venue_edit.setText("My Venue")
        dlg.date_edit.setText("2024-05-01")

        dlg._on_save()

        result = dlg.result_recording
        assert result is not None
        assert result.venue == "My Venue"
        assert result.date == "2024-05-01"

    def test_no_probe_error_no_warning(self, qt_app: BootlegCatalogApplication) -> None:
        rec = _make_recording(probe_error=None)
        dlg = AddRecordingDialog(rec, _make_settings())

        from PySide6.QtWidgets import QLabel
        for child in dlg.findChildren(QLabel):
            assert "FFprobe" not in child.text()


# ---------------------------------------------------------------------------
# EditExportRecordingDialog — pre-population
# ---------------------------------------------------------------------------

class TestEditExportRecordingPrePopulate:
    def test_pre_populates_archival_fields(self, qt_app: BootlegCatalogApplication) -> None:
        rec = _make_recording(
            venue="Oakland Coliseum",
            source="Audience",
            type="Housecam",
            quality="Excellent",
            master="Yes",
            notes="Great show",
        )
        dlg = EditExportRecordingDialog(rec, _make_settings())

        assert dlg.venue_edit.text() == "Oakland Coliseum"
        assert dlg.source_edit.currentText() == "Audience"
        assert dlg.type_edit.currentText() == "Housecam"
        assert dlg.quality_edit.currentText() == "Excellent"
        assert dlg.master_edit.currentText() == "Yes"
        assert dlg.notes_edit.toPlainText() == "Great show"

    def test_preserves_technical_fields(self, qt_app: BootlegCatalogApplication) -> None:
        rec = _make_recording()
        dlg = EditExportRecordingDialog(rec, _make_settings())

        assert dlg._tech_labels["Extension"].text() == ".mkv"
        assert "h264" in dlg._tech_labels["Video Codec"].text()


# ---------------------------------------------------------------------------
# Editable combos — free text
# ---------------------------------------------------------------------------

class TestEditableCombos:
    def test_custom_source_not_in_list(self, qt_app: BootlegCatalogApplication) -> None:
        rec = _make_recording(source="My Custom Source")
        dlg = EditExportRecordingDialog(rec, _make_settings())

        assert dlg.source_edit.currentText() == "My Custom Source"

    def test_custom_type_not_in_list(self, qt_app: BootlegCatalogApplication) -> None:
        rec = _make_recording(type="Custom Type")
        dlg = EditExportRecordingDialog(rec, _make_settings())

        assert dlg.type_edit.currentText() == "Custom Type"

    def test_type_combo_from_settings(self, qt_app: BootlegCatalogApplication) -> None:
        settings = _make_settings(type_suggestions=["X", "Y", "Z"])
        rec = _make_recording()
        dlg = AddRecordingDialog(rec, settings)

        # Should have empty + X, Y, Z
        assert dlg.type_edit.count() == 4
        assert dlg.type_edit.itemText(1) == "X"
        assert dlg.type_edit.itemText(2) == "Y"
        assert dlg.type_edit.itemText(3) == "Z"

    def test_source_combo_from_settings(self, qt_app: BootlegCatalogApplication) -> None:
        settings = _make_settings(source_suggestions=["A", "B"])
        rec = _make_recording()
        dlg = AddRecordingDialog(rec, settings)

        assert dlg.source_edit.count() == 3  # empty + A + B

    def test_quality_combo_from_settings(self, qt_app: BootlegCatalogApplication) -> None:
        settings = _make_settings(quality_suggestions=["Q1", "Q2"])
        rec = _make_recording()
        dlg = AddRecordingDialog(rec, settings)

        assert dlg.quality_edit.count() == 3  # empty + Q1 + Q2


# ---------------------------------------------------------------------------
# Master combo
# ---------------------------------------------------------------------------

class TestMasterCombo:
    def test_master_populated_from_master_values(self, qt_app: BootlegCatalogApplication) -> None:
        rec = _make_recording()
        dlg = AddRecordingDialog(rec, _make_settings())

        items = [dlg.master_edit.itemText(i) for i in range(dlg.master_edit.count())]
        # L15.8.1: one suggestion only; the combo stays editable.
        assert items == ["Unknown"]
        assert dlg.master_edit.isEditable()

    def test_master_combo_single_item_in_edit_dialog(
        self, qt_app: BootlegCatalogApplication,
    ) -> None:
        rec = _make_recording()
        dlg = EditExportRecordingDialog(rec, _make_settings())

        items = [dlg.master_edit.itemText(i) for i in range(dlg.master_edit.count())]
        assert items == ["Unknown"]

    def test_master_custom_value(self, qt_app: BootlegCatalogApplication) -> None:
        rec = _make_recording(master="Custom Master")
        dlg = EditExportRecordingDialog(rec, _make_settings())

        assert dlg.master_edit.currentText() == "Custom Master"

    def test_master_accepts_free_text_typing(
        self, qt_app: BootlegCatalogApplication,
    ) -> None:
        """Master stays free text: the user can type any value."""
        rec = _make_recording()
        dlg = AddRecordingDialog(rec, _make_settings())

        dlg.master_edit.setEditText("Bootleg dub")
        dlg._on_save()

        assert dlg.master_edit.currentText() == "Bootleg dub"
        result = dlg.result_recording
        assert result is not None
        assert result.master == "Bootleg dub"


# ---------------------------------------------------------------------------
# Save behavior
# ---------------------------------------------------------------------------

class TestSaveBehavior:
    def test_save_returns_new_recording(self, qt_app: BootlegCatalogApplication) -> None:
        rec = _make_recording()
        dlg = EditExportRecordingDialog(rec, _make_settings())
        dlg.venue_edit.setText("New Venue")
        dlg.date_edit.setText("2024-05-01")

        dlg._on_save()

        result = dlg.result_recording
        assert result is not None
        assert result is not rec
        assert result.venue == "New Venue"
        assert result.date == "2024-05-01"
        assert result.source_path == rec.source_path

    def test_original_not_modified(self, qt_app: BootlegCatalogApplication) -> None:
        rec = _make_recording(venue="Original")
        dlg = EditExportRecordingDialog(rec, _make_settings())
        dlg.venue_edit.setText("Changed")

        dlg._on_save()

        assert rec.venue == "Original"

    def test_cancel_returns_none(self, qt_app: BootlegCatalogApplication) -> None:
        rec = _make_recording(venue="Original")
        dlg = EditExportRecordingDialog(rec, _make_settings())
        dlg.venue_edit.setText("Changed")
        dlg.reject()

        assert dlg.result_recording is None

    def test_whitespace_becomes_none(self, qt_app: BootlegCatalogApplication) -> None:
        rec = _make_recording(venue="Something")
        dlg = EditExportRecordingDialog(rec, _make_settings())
        dlg.venue_edit.setText("   ")

        dlg._on_save()

        result = dlg.result_recording
        assert result is not None
        assert result.venue is None

    def test_removed_fields_keep_original_values(
        self, qt_app: BootlegCatalogApplication,
    ) -> None:
        """Title/Year/Generation are no longer edited: values survive a save."""
        rec = _make_recording(title="Legacy", year=1999, generation="1st gen")
        dlg = EditExportRecordingDialog(rec, _make_settings())
        dlg.venue_edit.setText("Fillmore")

        dlg._on_save()

        result = dlg.result_recording
        assert result is not None
        assert result.title == "Legacy"
        assert result.year == 1999
        assert result.generation == "1st gen"

    def test_whitespace_only_fields_become_none(self, qt_app: BootlegCatalogApplication) -> None:
        rec = _make_recording(venue="Fillmore")
        dlg = EditExportRecordingDialog(rec, _make_settings())
        dlg.venue_edit.setText("   \t  ")

        dlg._on_save()

        result = dlg.result_recording
        assert result is not None
        assert result.venue is None

    def test_notes_multiline(self, qt_app: BootlegCatalogApplication) -> None:
        rec = _make_recording()
        dlg = EditExportRecordingDialog(rec, _make_settings())
        dlg.notes_edit.setPlainText("Line 1\nLine 2\nLine 3")

        dlg._on_save()

        result = dlg.result_recording
        assert result is not None
        assert result.notes == "Line 1\nLine 2\nLine 3"

    def test_description_multiline(self, qt_app: BootlegCatalogApplication) -> None:
        rec = _make_recording()
        dlg = EditExportRecordingDialog(rec, _make_settings())
        dlg.description_edit.setPlainText("First paragraph.\n\nSecond paragraph.")

        dlg._on_save()

        result = dlg.result_recording
        assert result is not None
        assert result.description == "First paragraph.\n\nSecond paragraph."


# ---------------------------------------------------------------------------
# Year validation
# ---------------------------------------------------------------------------

class TestRemovedFieldsAndOrder:
    """Title/Year/Generation are gone; remaining fields are grouped."""

    def test_removed_fields_absent(self, qt_app: BootlegCatalogApplication) -> None:
        dlg = EditExportRecordingDialog(_make_recording(), _make_settings())
        assert not hasattr(dlg, "title_edit")
        assert not hasattr(dlg, "year_edit")
        assert not hasattr(dlg, "generation_edit")

    def test_nft_date_label(self, qt_app: BootlegCatalogApplication) -> None:
        rec = _make_recording(trade_status="NFT", trade_status_date="2026-12-31")
        dlg = EditExportRecordingDialog(rec, _make_settings())
        assert dlg.trade_status_date_label.text() == "NFT Date"

    def test_archival_groups_in_order(self, qt_app: BootlegCatalogApplication) -> None:
        from PySide6.QtWidgets import QGroupBox

        dlg = EditExportRecordingDialog(_make_recording(), _make_settings())
        titles = [
            box.title()
            for box in dlg.findChildren(QGroupBox)
        ]
        expected = [
            "Identification", "Place", "Media", "Trade",
            "Notes and Description",
        ]
        # Keep only the archival groups (Technical Information is first).
        archival_titles = [t for t in titles if t in expected]
        assert archival_titles == expected

    def test_group_field_order(self, qt_app: BootlegCatalogApplication) -> None:
        from PySide6.QtWidgets import QGroupBox, QFormLayout

        dlg = EditExportRecordingDialog(_make_recording(), _make_settings())
        by_title = {
            box.title(): box for box in dlg.findChildren(QGroupBox)
        }

        def labels(title: str) -> list[str]:
            box = by_title[title]
            layout = box.layout()
            assert isinstance(layout, QFormLayout)
            out: list[str] = []
            for row in range(layout.rowCount()):
                item = layout.itemAt(row, QFormLayout.ItemRole.LabelRole)
                label = item.widget() if item is not None else None
                out.append(label.text() if label is not None else "")
            return out

        assert labels("Identification") == ["Show", "Date", "Cast"]
        assert labels("Place") == ["Location", "Country", "Venue", "Tour"]
        assert labels("Media") == [
            "Type", "Source", "Quality",
            "Audio Source", "Video Source", "Master",
        ]
        assert labels("Trade") == ["Trade Status", "NFT Date", "Trade Rule"]
        assert labels("Notes and Description") == ["Notes", "Description"]


# ---------------------------------------------------------------------------
# Result accessor before exec
# ---------------------------------------------------------------------------

class TestResultAccessorBeforeExec:
    def test_result_none_before_exec(self, qt_app: BootlegCatalogApplication) -> None:
        rec = _make_recording()
        dlg = AddRecordingDialog(rec, _make_settings())
        assert dlg.result_recording is None

    def test_result_none_before_exec_edit(self, qt_app: BootlegCatalogApplication) -> None:
        rec = _make_recording()
        dlg = EditExportRecordingDialog(rec, _make_settings())
        assert dlg.result_recording is None


# ---------------------------------------------------------------------------
# Settings flow — suggestion lists from AppSettings
# ---------------------------------------------------------------------------

class TestSettingsFlow:
    def test_suggestions_from_settings(self, qt_app: BootlegCatalogApplication) -> None:
        settings = _make_settings(
            source_suggestions=["S1", "S2", "S3"],
            type_suggestions=["T1", "T2"],
            quality_suggestions=["Q1"],
        )
        rec = _make_recording()
        dlg = AddRecordingDialog(rec, settings)

        # Source: empty + S1 + S2 + S3
        assert dlg.source_edit.count() == 4
        assert dlg.source_edit.itemText(1) == "S1"

        # Type: empty + T1 + T2
        assert dlg.type_edit.count() == 3
        assert dlg.type_edit.itemText(1) == "T1"

        # Quality: empty + Q1
        assert dlg.quality_edit.count() == 2
        assert dlg.quality_edit.itemText(1) == "Q1"

    def test_different_settings_different_combos(self, qt_app: BootlegCatalogApplication) -> None:
        s1 = _make_settings(source_suggestions=["A"])
        s2 = _make_settings(source_suggestions=["X", "Y", "Z"])
        rec = _make_recording()

        dlg1 = AddRecordingDialog(rec, s1)
        dlg2 = AddRecordingDialog(rec, s2)

        assert dlg1.source_edit.count() != dlg2.source_edit.count()
        assert dlg1.source_edit.count() == 2   # empty + A
        assert dlg2.source_edit.count() == 4   # empty + X + Y + Z


# ---------------------------------------------------------------------------
# ScreenshotManagerDialog — rip hint (L15.8.1)
# ---------------------------------------------------------------------------

class TestScreenshotManagerRipHint:
    def test_rip_recording_shows_hint(self, qt_app: BootlegCatalogApplication) -> None:
        rec = _make_recording(
            source_path="C:/rips/concert", extension="VIDEO_TS", is_rip=True,
        )

        dialog = ScreenshotManagerDialog(rec)

        hint = dialog.findChild(QLabel, "ripHintLabel")
        assert hint is not None
        assert "not auto-analyzed" in hint.text()

    def test_non_rip_dvd_shows_no_hint(
        self, qt_app: BootlegCatalogApplication,
    ) -> None:
        """A user-chosen "DVD" extension alone must not mark a rip."""
        rec = _make_recording(extension="DVD", is_rip=False)

        dialog = ScreenshotManagerDialog(rec)

        assert dialog.findChild(QLabel, "ripHintLabel") is None


# ---------------------------------------------------------------------------
# User-defined custom fields on ExportRecording / Edit Recording
# ---------------------------------------------------------------------------

class TestCustomFieldsModel:
    def test_default_is_empty_dict(self) -> None:
        assert ExportRecording(source_path="/x.mkv").custom_fields == {}

    def test_round_trip(self) -> None:
        rec = _make_recording(custom_fields={"Rating": "A", "Condition": "Mint"})
        restored = ExportRecording.from_dict(rec.to_dict())
        assert restored.custom_fields == {"Rating": "A", "Condition": "Mint"}

    def test_missing_key_loads_empty(self) -> None:
        data = _make_recording().to_dict()
        del data["custom_fields"]
        assert ExportRecording.from_dict(data).custom_fields == {}

    def test_malformed_value_loads_empty(self) -> None:
        data = _make_recording().to_dict()
        data["custom_fields"] = ["Rating"]
        assert ExportRecording.from_dict(data).custom_fields == {}

    def test_non_string_entries_dropped(self) -> None:
        data = _make_recording().to_dict()
        data["custom_fields"] = {"Rating": "A", "Bad": 3}
        assert ExportRecording.from_dict(data).custom_fields == {"Rating": "A"}


class TestEditDialogCustomFields:
    def test_one_edit_per_configured_field(self, qt_app) -> None:
        settings = _make_settings()
        settings.custom_fields = ["Rating", "Condition"]
        dlg = EditExportRecordingDialog(_make_recording(), settings)
        assert list(dlg._custom_edits) == ["Rating", "Condition"]

    def test_no_edits_without_configured_fields(self, qt_app) -> None:
        dlg = EditExportRecordingDialog(_make_recording(), _make_settings())
        assert dlg._custom_edits == {}

    def test_prefills_stored_values(self, qt_app) -> None:
        settings = _make_settings()
        settings.custom_fields = ["Rating", "Condition"]
        rec = _make_recording(custom_fields={"Rating": "A"})
        dlg = EditExportRecordingDialog(rec, settings)
        assert dlg._custom_edits["Rating"].text() == "A"
        assert dlg._custom_edits["Condition"].text() == ""

    def test_save_stores_values_and_drops_empty(self, qt_app) -> None:
        settings = _make_settings()
        settings.custom_fields = ["Rating", "Condition"]
        dlg = EditExportRecordingDialog(_make_recording(), settings)
        dlg._custom_edits["Rating"].setText("  A+  ")
        dlg._custom_edits["Condition"].setText("   ")
        dlg._on_save()
        result = dlg.result_recording
        assert result is not None
        assert result.custom_fields == {"Rating": "A+"}

    def test_save_drops_unconfigured_names(self, qt_app) -> None:
        """A value for a since-removed field is not written back."""
        settings = _make_settings()
        settings.custom_fields = ["Rating"]
        rec = _make_recording(
            custom_fields={"Rating": "A", "Old": "keep me"},
        )
        dlg = EditExportRecordingDialog(rec, settings)
        dlg._on_save()
        result = dlg.result_recording
        assert result is not None
        # "Old" is no longer configured, so it is not round-tripped by
        # the dialog, but the source recording itself is untouched.
        assert result.custom_fields == {"Rating": "A"}
        assert rec.custom_fields == {"Rating": "A", "Old": "keep me"}

    def test_custom_group_sits_before_notes(self, qt_app) -> None:
        from PySide6.QtWidgets import QGroupBox

        settings = _make_settings()
        settings.custom_fields = ["Rating"]
        dlg = EditExportRecordingDialog(_make_recording(), settings)
        titles = [b.title() for b in dlg.findChildren(QGroupBox)]
        assert titles.index("Custom Fields") < titles.index(
            "Notes and Description"
        )

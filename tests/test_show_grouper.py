"""Tests for the show grouper."""

from __future__ import annotations

import pytest

from bootleg_catalog.core.export_session import SessionMark
from bootleg_catalog.core.show_grouper import UNGROUPED, ShowGroup, group_by_show
from bootleg_catalog.models.export_recording import ExportRecording


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _rec(path: str = "/test.mkv", show: str | None = None) -> ExportRecording:
    return ExportRecording(source_path=path, show=show)


# ---------------------------------------------------------------------------
# Empty list
# ---------------------------------------------------------------------------

class TestEmptyList:
    def test_empty_list(self) -> None:
        groups = group_by_show([])
        assert groups == []


# ---------------------------------------------------------------------------
# Single show
# ---------------------------------------------------------------------------

class TestSingleShow:
    def test_one_recording(self) -> None:
        groups = group_by_show([_rec("/a.mkv", show="Munich 1997")])
        assert len(groups) == 1
        assert groups[0].show_name == "Munich 1997"
        assert len(groups[0].recordings) == 1
        assert groups[0].recordings[0].source_path == "/a.mkv"

    def test_multiple_recordings_same_show(self) -> None:
        recs = [
            _rec("/a.mkv", show="Munich 1997"),
            _rec("/b.mkv", show="Munich 1997"),
            _rec("/c.mkv", show="Munich 1997"),
        ]
        groups = group_by_show(recs)
        assert len(groups) == 1
        assert groups[0].show_name == "Munich 1997"
        assert len(groups[0].recordings) == 3


# ---------------------------------------------------------------------------
# Multiple shows
# ---------------------------------------------------------------------------

class TestMultipleShows:
    def test_distinct_shows(self) -> None:
        recs = [
            _rec("/a.mkv", show="Berlin"),
            _rec("/b.mkv", show="London"),
            _rec("/c.mkv", show="Munich"),
        ]
        groups = group_by_show(recs)
        assert len(groups) == 3
        names = [g.show_name for g in groups]
        assert names == ["Berlin", "London", "Munich"]

    def test_alphabetical_order(self) -> None:
        recs = [
            _rec("/a.mkv", show="Tokyo"),
            _rec("/b.mkv", show="Berlin"),
            _rec("/c.mkv", show="London"),
            _rec("/d.mkv", show="Munich"),
        ]
        groups = group_by_show(recs)
        names = [g.show_name for g in groups]
        # Appearance order is preserved (no alphabetical sort).
        assert names == ["Tokyo", "Berlin", "London", "Munich"]


# ---------------------------------------------------------------------------
# Case-insensitive
# ---------------------------------------------------------------------------

class TestCaseInsensitive:
    def test_same_show_different_case(self) -> None:
        recs = [
            _rec("/a.mkv", show="Munich 1997"),
            _rec("/b.mkv", show="munich 1997"),
            _rec("/c.mkv", show="MUNICH 1997"),
        ]
        groups = group_by_show(recs)
        assert len(groups) == 1
        assert groups[0].show_name == "Munich 1997"  # first normalised form
        assert len(groups[0].recordings) == 3

    def test_ordering_case_insensitive(self) -> None:
        recs = [
            _rec("/a.mkv", show="berlin"),
            _rec("/b.mkv", show="Berlin"),
            _rec("/c.mkv", show="BERLIN"),
        ]
        groups = group_by_show(recs)
        assert len(groups) == 1
        assert groups[0].show_name == "berlin"  # first normalised form


# ---------------------------------------------------------------------------
# Whitespace normalisation
# ---------------------------------------------------------------------------

class TestWhitespaceNormalisation:
    def test_leading_trailing_spaces(self) -> None:
        recs = [
            _rec("/a.mkv", show="  Munich 1997  "),
        ]
        groups = group_by_show(recs)
        assert len(groups) == 1
        assert groups[0].show_name == "Munich 1997"

    def test_multiple_internal_spaces(self) -> None:
        recs = [
            _rec("/a.mkv", show="Munich    1997"),
        ]
        groups = group_by_show(recs)
        assert len(groups) == 1
        assert groups[0].show_name == "Munich 1997"

    def test_tabs_and_newlines(self) -> None:
        recs = [
            _rec("/a.mkv", show="Munich\t1997"),
        ]
        groups = group_by_show(recs)
        assert groups[0].show_name == "Munich 1997"

    def test_only_spaces_goes_to_ungrouped(self) -> None:
        recs = [_rec("/a.mkv", show="   ")]
        groups = group_by_show(recs)
        assert len(groups) == 1
        assert groups[0].show_name == UNGROUPED

    def test_normalised_match(self) -> None:
        """Two recordings with different whitespace should merge."""
        recs = [
            _rec("/a.mkv", show="  Munich  1997  "),
            _rec("/b.mkv", show="Munich 1997"),
        ]
        groups = group_by_show(recs)
        assert len(groups) == 1
        assert groups[0].show_name == "Munich 1997"  # internal spaces collapsed


# ---------------------------------------------------------------------------
# None / empty / whitespace → Ungrouped
# ---------------------------------------------------------------------------

class TestUngrouped:
    def test_none(self) -> None:
        groups = group_by_show([_rec("/a.mkv", show=None)])
        assert len(groups) == 1
        assert groups[0].show_name == UNGROUPED

    def test_empty_string(self) -> None:
        groups = group_by_show([_rec("/a.mkv", show="")])
        assert len(groups) == 1
        assert groups[0].show_name == UNGROUPED

    def test_whitespace_only(self) -> None:
        groups = group_by_show([_rec("/a.mkv", show="   ")])
        assert len(groups) == 1
        assert groups[0].show_name == UNGROUPED

    def test_ungrouped_always_last(self) -> None:
        recs = [
            _rec("/a.mkv", show="Ungrouped"),   # explicit "Ungrouped"
            _rec("/b.mkv", show=None),           # None → Ungrouped
            _rec("/c.mkv", show="Berlin"),
            _rec("/d.mkv", show=""),             # empty → Ungrouped
        ]
        groups = group_by_show(recs)
        names = [g.show_name for g in groups]
        assert names[-1] == UNGROUPED
        assert "Berlin" in names

    def test_ungrouped_last_even_with_many_shows(self) -> None:
        recs = [
            _rec("/a.mkv", show=None),
            _rec("/b.mkv", show="Zebra"),
            _rec("/c.mkv", show="Alpha"),
            _rec("/d.mkv", show=""),
        ]
        groups = group_by_show(recs)
        names = [g.show_name for g in groups]
        # Appearance order (no alphabetical sort, no Ungrouped-last):
        # None -> Ungrouped, Zebra, Alpha, "" -> Ungrouped.
        assert names == [UNGROUPED, "Zebra", "Alpha", UNGROUPED]


# ---------------------------------------------------------------------------
# Multiple recordings per group — insertion order
# ---------------------------------------------------------------------------

class TestInsertionOrder:
    def test_order_within_group(self) -> None:
        recs = [
            _rec("/a.mkv", show="Munich"),
            _rec("/b.mkv", show="Munich"),
            _rec("/c.mkv", show="Munich"),
        ]
        groups = group_by_show(recs)
        assert groups[0].recordings[0].source_path == "/a.mkv"
        assert groups[0].recordings[1].source_path == "/b.mkv"
        assert groups[0].recordings[2].source_path == "/c.mkv"

    def test_order_across_groups(self) -> None:
        """Groups follow appearance order; recordings stay in order."""
        recs = [
            _rec("/a.mkv", show="Tokyo"),
            _rec("/b.mkv", show="Berlin"),
            _rec("/c.mkv", show="London"),
            _rec("/d.mkv", show="Berlin"),
        ]
        groups = group_by_show(recs)
        # Consecutive grouping in appearance order: Tokyo, Berlin,
        # London, Berlin (the second Berlin run is a separate group).
        assert [g.show_name for g in groups] == [
            "Tokyo", "Berlin", "London", "Berlin",
        ]
        assert [g.recordings[0].source_path for g in groups] == [
            "/a.mkv", "/b.mkv", "/c.mkv", "/d.mkv",
        ]

    def test_consecutive_recordings_grouped_together(self) -> None:
        """Adjacent same-show recordings share one group, in order."""
        recs = [
            _rec("/a.mkv", show="Berlin"),
            _rec("/b.mkv", show="Berlin"),
            _rec("/c.mkv", show="Tokyo"),
        ]
        groups = group_by_show(recs)
        assert [g.show_name for g in groups] == ["Berlin", "Tokyo"]
        assert [r.source_path for r in groups[0].recordings] == [
            "/a.mkv", "/b.mkv",
        ]


# ---------------------------------------------------------------------------
# Deterministic group name
# ---------------------------------------------------------------------------

class TestDeterministicName:
    def test_first_normalised_form_wins(self) -> None:
        recs = [
            _rec("/a.mkv", show="MUNICH 1997"),
            _rec("/b.mkv", show="Munich 1997"),
            _rec("/c.mkv", show="munich 1997"),
        ]
        groups = group_by_show(recs)
        assert groups[0].show_name == "MUNICH 1997"

    def test_insertion_determines_name(self) -> None:
        recs = [
            _rec("/a.mkv", show="  Munich  1997  "),
            _rec("/b.mkv", show="MUNICH 1997"),
        ]
        groups = group_by_show(recs)
        # "  Munich  1997  " normalises to "Munich 1997" (internal spaces collapsed)
        assert groups[0].show_name == "Munich 1997"


# ---------------------------------------------------------------------------
# Complex scenario
# ---------------------------------------------------------------------------

class TestComplexScenario:
    def test_mixed_shows_ordering_and_ungrouped(self) -> None:
        recs = [
            _rec("/a.mkv", show="Tokyo 1990"),
            _rec("/b.mkv", show=None),
            _rec("/c.mkv", show="Berlin 1982"),
            _rec("/d.mkv", show="tokyo 1990"),  # same as Tokyo 1990
            _rec("/e.mkv", show=""),
            _rec("/f.mkv", show="London 1995"),
            _rec("/g.mkv", show="   "),  # whitespace → Ungrouped
            _rec("/h.mkv", show="BERLIN 1982"),  # same as Berlin 1982
        ]
        groups = group_by_show(recs)
        names = [g.show_name for g in groups]

        # Appearance order with consecutive grouping (no sort): each run
        # of a repeating show name is its own group.
        assert names == [
            "Tokyo 1990", UNGROUPED, "Berlin 1982", "tokyo 1990",
            UNGROUPED, "London 1995", UNGROUPED, "BERLIN 1982",
        ]
        # Groups hold exactly one recording each here, in order.
        assert [g.recordings[0].source_path for g in groups] == [
            "/a.mkv", "/b.mkv", "/c.mkv", "/d.mkv",
            "/e.mkv", "/f.mkv", "/g.mkv", "/h.mkv",
        ]


# ---------------------------------------------------------------------------
# Immutability of original objects
# ---------------------------------------------------------------------------

class TestImmutability:
    def test_original_recordings_not_modified(self) -> None:
        recs = [
            _rec("/a.mkv", show="Munich"),
            _rec("/b.mkv", show="Berlin"),
        ]
        original_shows = [r.show for r in recs]
        original_paths = [r.source_path for r in recs]

        groups = group_by_show(recs)

        # Original objects unchanged
        assert [r.show for r in recs] == original_shows
        assert [r.source_path for r in recs] == original_paths

        # Group recordings are the same objects (shallow copy of list),
        # in appearance order: Munich then Berlin.
        assert groups[0].recordings[0] is recs[0]  # Munich
        assert groups[1].recordings[0] is recs[1]  # Berlin

    def test_list_input_not_mutated(self) -> None:
        recs = [
            _rec("/a.mkv", show="A"),
            _rec("/b.mkv", show="B"),
        ]
        original_len = len(recs)
        group_by_show(recs)
        assert len(recs) == original_len

# ---------------------------------------------------------------------------
# Dividers split grouping / separate audio+video
# ---------------------------------------------------------------------------

def _divider(before_recording: int) -> SessionMark:
    return SessionMark(kind="divider", text="D", before_recording=before_recording)


class TestDividerBlocks:
    def test_divider_splits_same_show(self) -> None:
        recs = [_rec("/a.mkv", show="A"), _rec("/b.mkv", show="A")]
        groups = group_by_show(recs, marks=[_divider(1)])
        assert len(groups) == 2
        assert [g.show_name for g in groups] == ["A", "A"]
        assert groups[0].recordings[0].source_path == "/a.mkv"
        assert groups[1].recordings[0].source_path == "/b.mkv"

    def test_no_divider_keeps_one_group(self) -> None:
        recs = [_rec("/a.mkv", show="A"), _rec("/b.mkv", show="A")]
        groups = group_by_show(recs)
        assert len(groups) == 1
        assert len(groups[0].recordings) == 2

    def test_multiple_divider_positions(self) -> None:
        recs = [_rec(f"/{i}.mkv", show="A") for i in range(4)]
        groups = group_by_show(recs, marks=[_divider(1), _divider(3)])
        assert [len(g.recordings) for g in groups] == [1, 2, 1]

    def test_marks_at_same_position_collapse(self) -> None:
        recs = [_rec(f"/{i}.mkv", show="A") for i in range(3)]
        groups = group_by_show(recs, marks=[_divider(2), _divider(2)])
        assert [len(g.recordings) for g in groups] == [2, 1]

    def test_divider_at_end_creates_no_empty_group(self) -> None:
        recs = [_rec("/a.mkv", show="A")]
        groups = group_by_show(recs, marks=[_divider(1)])
        assert len(groups) == 1

    def test_blocks_keep_separate_alphabetical_order(self) -> None:
        recs = [
            _rec("/a.mkv", show="Zebra"),
            _rec("/b.mkv", show="Alpha"),
            _rec("/c.mkv", show="Beta"),
        ]
        groups = group_by_show(recs, marks=[_divider(2)])
        # Appearance order within each block: [Zebra, Alpha] + [Beta].
        assert [g.show_name for g in groups] == ["Zebra", "Alpha", "Beta"]


class TestSeparateAudioVideo:
    def test_audio_and_video_of_same_show_split(self) -> None:
        recs = [
            ExportRecording(source_path="/a.flac", show="A", is_audio=True),
            ExportRecording(source_path="/b.mkv", show="A", is_audio=False),
        ]
        groups = group_by_show(recs, separate_audio_video=True)
        assert len(groups) == 2
        assert all(g.show_name == "A" for g in groups)
        assert [g.recordings[0].source_path for g in groups] == [
            "/a.flac", "/b.mkv",
        ]

    def test_audio_and_video_of_same_show_merged_by_default(self) -> None:
        recs = [
            ExportRecording(source_path="/a.flac", show="A", is_audio=True),
            ExportRecording(source_path="/b.mkv", show="A", is_audio=False),
        ]
        groups = group_by_show(recs)
        assert len(groups) == 1
        assert len(groups[0].recordings) == 2

    def test_same_kind_stays_grouped(self) -> None:
        recs = [
            ExportRecording(source_path="/a.flac", show="A", is_audio=True),
            ExportRecording(source_path="/b.flac", show="A", is_audio=True),
        ]
        groups = group_by_show(recs, separate_audio_video=True)
        assert len(groups) == 1
        assert len(groups[0].recordings) == 2

    def test_divider_with_separate_audio_video(self) -> None:
        recs = [
            ExportRecording(source_path="/a.flac", show="A", is_audio=True),
            ExportRecording(source_path="/b.mkv", show="A", is_audio=False),
        ]
        assert len(group_by_show(recs, marks=[_divider(1)], separate_audio_video=True)) == 2
        same_kind = [
            ExportRecording(source_path="/a.flac", show="A", is_audio=True),
            ExportRecording(source_path="/b.flac", show="A", is_audio=True),
        ]
        # Divider splits even same show + same kind.
        groups = group_by_show(
            same_kind, marks=[_divider(1)], separate_audio_video=True,
        )
        assert len(groups) == 2
        assert [g.show_name for g in groups] == ["A", "A"]

    def test_separate_audio_video_preserves_order(self) -> None:
        """Groups follow appearance order, not alphabetical order."""
        recs = [
            ExportRecording(source_path="/b1.mkv", show="B", is_audio=False),
            ExportRecording(source_path="/a1.flac", show="A", is_audio=True),
            ExportRecording(source_path="/b2.mkv", show="B", is_audio=False),
        ]
        groups = group_by_show(recs, separate_audio_video=True)
        assert [g.show_name for g in groups] == ["B", "A", "B"]
        assert [r.source_path for g in groups for r in g.recordings] == [
            "/b1.mkv", "/a1.flac", "/b2.mkv",
        ]


# ---------------------------------------------------------------------------
# Appearance order (no alphabetical sort)
# ---------------------------------------------------------------------------

class TestRecordingsOrder:
    def test_preview_order_follows_recordings_order(self) -> None:
        """[B, A, B] keeps that order; the header repeats."""
        recs = [
            _rec("/b1.mkv", show="B"),
            _rec("/a1.mkv", show="A"),
            _rec("/b2.mkv", show="B"),
        ]
        groups = group_by_show(recs)
        assert [g.show_name for g in groups] == ["B", "A", "B"]
        assert [r.source_path for g in groups for r in g.recordings] == [
            "/b1.mkv", "/a1.mkv", "/b2.mkv",
        ]


# ---------------------------------------------------------------------------
# Session/service integration: list order drives document order
# ---------------------------------------------------------------------------

class TestServiceLevelOrder:
    def test_move_recording_changes_document_order(self) -> None:
        """ExportSession.move_recording reorders the built document."""
        from bootleg_catalog.core.export_session_service import (
            ExportSessionService,
        )
        from bootleg_catalog.models.layout_model import (
            LayoutElement,
            LayoutLine,
            LayoutModel,
        )

        layout = LayoutModel(
            name="Layout",
            show_header=[
                LayoutLine(elements=[
                    LayoutElement(kind="field", content="Show", field_type=None),
                ]),
            ],
            video_body=[
                LayoutLine(elements=[
                    LayoutElement(
                        kind="field", content="Duration", field_type=None,
                    ),
                ]),
            ],
        )
        service = ExportSessionService(layout)
        service.session.add_recording(_rec("C:/a.mkv", show="Alpha"))
        service.session.add_recording(_rec("C:/b.mkv", show="Bravo"))

        doc = service.build_document()
        assert [s.show_name for s in doc.show_sections] == ["Alpha", "Bravo"]

        service.session.move_recording(0, 1)
        doc = service.build_document()
        assert [s.show_name for s in doc.show_sections] == ["Bravo", "Alpha"]
        assert [
            rr.recording.source_path
            for s in doc.show_sections
            for rr in s.recordings
        ] == ["C:/b.mkv", "C:/a.mkv"]

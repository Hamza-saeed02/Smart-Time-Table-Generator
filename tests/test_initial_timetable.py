"""Tests for the conservative initial timetable constructor."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from backend.scheduler.constraints import ValidationStatus
from backend.scheduler.initial_timetable import ConstructionStatus, construct_initial_timetable, construct_real_timetable
from backend.scheduler.inputs import build_inputs, load_inputs
from tests._legacy_inputs import requires_legacy_inputs
from tests.test_constraints import OfferingSpec, sample_records


DATA = Path(__file__).resolve().parents[1] / "data"
SETTINGS = DATA / "scheduling-assumptions.json"
LEGACY_ROOMS = {"G54": ("CEN 323", "PL1"), "G80": ("SEN 321", "NW-L")}


@requires_legacy_inputs
class InitialTimetableTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.inputs = load_inputs(DATA / "fall-2026.real.json", SETTINGS)
        cls.result = construct_initial_timetable(cls.inputs)
        cls.by_block = {meeting.block_id: meeting for meeting in cls.result.meetings}
        cls.baseline = {meeting.block_id: meeting for meeting in cls.inputs.published}

    def test_real_baseline_repair_is_complete_and_minimal(self):
        self.assertEqual(self.result.status, ConstructionStatus.COMPLETE)
        self.assertEqual(self.result.required_meetings, 132)
        self.assertEqual(self.result.scheduled_meetings, 132)
        self.assertEqual(self.result.excluded_unresolved_projects, 3)
        self.assertEqual(self.result.validation.status, ValidationStatus.FEASIBLE_PROVISIONAL)
        self.assertFalse(self.result.hard_violations)
        self.assertEqual(len(self.result.mandatory_corrections), 2)
        self.assertEqual(self.result.optional_changed_meetings, 0)
        self.assertEqual((self.result.optional_time_changes, self.result.optional_room_changes), (0, 0))
        self.assertEqual(self.result.total_changed_meetings, 2)
        self.assertGreaterEqual(self.result.runtime_seconds, 0)

    def test_both_legacy_lecture_in_lab_bookings_are_corrected(self):
        corrections = {change.source_cell: change for change in self.result.mandatory_corrections}
        self.assertEqual(set(corrections), set(LEGACY_ROOMS))
        for source_cell, (course_code, published_room) in LEGACY_ROOMS.items():
            change = corrections[source_cell]
            self.assertEqual(change.field, "room")
            self.assertEqual(change.before, published_room)
            module = self.inputs.blocks[change.block_id].offering
            self.assertEqual(module.course_code, course_code)
            corrected = self.by_block[change.block_id]
            self.assertNotEqual(corrected.room_code, published_room)
            self.assertEqual(self.inputs.rooms[corrected.room_code].kind, "LECTURE")

    def test_preferred_room_is_a_hint_not_a_hardcoded_replacement(self):
        without_hint = construct_initial_timetable(self.inputs, preferred_rooms=())
        self.assertEqual(without_hint.status, ConstructionStatus.COMPLETE)
        self.assertEqual(len(without_hint.mandatory_corrections), 2)
        self.assertEqual(without_hint.optional_changed_meetings, 0)
        for change in without_hint.mandatory_corrections:
            self.assertEqual(self.inputs.rooms[change.after].kind, "LECTURE")
            self.assertNotIn(change.after, {room for _, room in LEGACY_ROOMS.values()})

    def test_legacy_wrapper_honours_the_same_configured_room_policy(self):
        wrapped = construct_real_timetable(DATA / "fall-2026.real.json", SETTINGS)
        self.assertEqual(wrapped.meetings, self.result.meetings)
        self.assertEqual([change.after for change in wrapped.mandatory_corrections], ["F2", "F2"])

        settings = json.loads(SETTINGS.read_text(encoding="utf-8"))
        settings["preferred_rooms"] = ["B2"]
        with TemporaryDirectory() as temporary:
            settings_path = Path(temporary) / "configured-settings.json"
            settings_path.write_text(json.dumps(settings), encoding="utf-8")
            custom = construct_real_timetable(DATA / "fall-2026.real.json", settings_path)
        self.assertEqual([change.after for change in custom.mandatory_corrections], ["B2", "B2"])
        self.assertFalse(custom.hard_violations)

    def test_teachers_and_meeting_times_are_preserved(self):
        for block_id, block in self.inputs.blocks.items():
            candidate = self.by_block[block_id]
            baseline = self.baseline[block_id]
            self.assertEqual(candidate.teacher_label_id, self.inputs.teacher_for(block.offering))
            self.assertEqual(candidate.teacher_label_id, baseline.teacher_label_id)
            self.assertEqual(candidate.start_slot_id, baseline.start_slot_id)

    def test_durations_and_complete_coverage_are_preserved(self):
        self.assertEqual(set(self.by_block), set(self.inputs.blocks))
        for block_id, block in self.inputs.blocks.items():
            meeting = self.by_block[block_id]
            baseline = self.baseline[block_id]
            start = self.inputs.calendar.slots[meeting.start_slot_id]
            span = self.inputs.calendar.span(start, block.periods)
            baseline_start = self.inputs.calendar.slots[baseline.start_slot_id]
            baseline_span = self.inputs.calendar.span(baseline_start, block.periods)
            self.assertTrue(span)
            self.assertEqual(meeting.start_slot_id, baseline.start_slot_id)
            self.assertEqual(span[-1].time.end, baseline_span[-1].time.end)
            self.assertEqual(
                span[-1].time.end - span[0].time.start,
                baseline_span[-1].time.end - baseline_span[0].time.start,
            )

    def test_repaired_timetable_has_no_hard_clashes(self):
        self.assertFalse(self.result.hard_violations)
        self.assertEqual(self.result.validation.status, ValidationStatus.FEASIBLE_PROVISIONAL)
        occupied = {}
        for meeting in self.result.meetings:
            block = self.inputs.blocks[meeting.block_id]
            start = self.inputs.calendar.slots[meeting.start_slot_id]
            for slot in self.inputs.calendar.span(start, block.periods):
                for kind, resource in (
                    ("teacher", meeting.teacher_label_id),
                    ("section", block.offering.group_id),
                    ("room", meeting.room_code),
                ):
                    key = (kind, resource, slot.id)
                    self.assertNotIn(key, occupied, f"{kind} clash on {resource} at {slot.id}")
                    occupied[key] = meeting.block_id

    def test_unresolved_projects_are_excluded_and_reported_separately(self):
        unresolved = {"O-088", "O-097", "O-106"}
        scheduled_offerings = {meeting.offering_id for meeting in self.result.meetings}
        self.assertTrue(unresolved.isdisjoint(scheduled_offerings))
        findings = [
            issue for issue in self.result.warnings if issue.code == "PROJECT_REQUIREMENTS_UNRESOLVED"
        ]
        self.assertEqual({issue.resource_id for issue in findings}, unresolved)

    def test_experimental_constructor_covers_every_required_block(self):
        experimental = load_inputs(DATA / "fall-2026.experimental.json", SETTINGS)
        result = construct_initial_timetable(experimental)
        self.assertEqual(result.status, ConstructionStatus.COMPLETE)
        self.assertEqual(result.required_meetings, 178)
        self.assertEqual(result.scheduled_meetings, 178)
        self.assertFalse(result.hard_violations)
        self.assertEqual(
            {meeting.block_id for meeting in result.meetings}, set(experimental.blocks),
        )

    def test_failure_is_reported_when_no_compatible_room_exists(self):
        dataset, settings = sample_records(OfferingSpec("A"))
        # Keep only the lab room and remove its lecture counterparts.
        dataset["rooms"] = [row for row in dataset["rooms"] if row["code"] == "L1"]
        settings["room_settings"] = [row for row in settings["room_settings"] if row["room_code"] == "L1"]
        inputs = build_inputs(dataset, settings)

        result = construct_initial_timetable(inputs)
        self.assertEqual(result.status, ConstructionStatus.FAILED)
        self.assertEqual(result.required_meetings, 1)
        self.assertEqual(result.scheduled_meetings, 0)
        failure, = result.failures
        self.assertEqual(failure.block_id, "A/1")
        self.assertIn("NO_COMPATIBLE_ROOM", failure.reason_codes)
        self.assertIn("A/1", {issue.block_ids[0] for issue in result.hard_violations})


if __name__ == "__main__":
    unittest.main()

"""Integration checks using the unchanged Fall 2026 data files."""

from dataclasses import replace
from pathlib import Path
import unittest

from backend.scheduler.constraints import ValidationStatus, validate_timetable
from backend.scheduler.inputs import Meeting, load_inputs
from backend.scheduler.rescheduling import compare_rescheduling
from tests._legacy_inputs import requires_legacy_inputs


DATA = Path(__file__).resolve().parents[1] / "data"
SETTINGS = DATA / "scheduling-assumptions.json"
LEGACY_ROOMS = {"G54": ("CEN 323", "PL1"), "G80": ("SEN 321", "NW-L")}


@requires_legacy_inputs
class PublishedTimetableTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.inputs = load_inputs(DATA / "fall-2026.real.json", SETTINGS)

    def test_published_baseline_flags_exactly_the_two_legacy_rooms(self):
        result = validate_timetable(self.inputs, self.inputs.published)
        self.assertEqual(result.status, ValidationStatus.INVALID)
        self.assertEqual(result.hard_violation_count, 2)
        self.assertEqual({issue.code for issue in result.hard_violations}, {"ROOM_TYPE_MISMATCH"})
        rooms = {
            issue.source_cells[0]: (issue.details["course_code"], issue.details["room_code"])
            for issue in result.hard_violations
        }
        self.assertEqual(rooms, LEGACY_ROOMS)
        warnings = {issue.code for issue in result.warnings}
        self.assertTrue({"CAPACITY_ASSUMED", "CALENDAR_PROVISIONAL", "AVAILABILITY_UNVERIFIED"} <= warnings)
        self.assertNotIn("POTENTIAL_ALIAS_CLASH", warnings)

    def test_room_only_corrections_have_zero_optional_disruption(self):
        # These two explicit room substitutions keep every published time and teacher.
        fixes = {"O-054/1": "F2", "O-080/1": "F2"}
        candidate = tuple(
            replace(meeting, room_code=fixes[meeting.block_id]) if meeting.block_id in fixes else meeting
            for meeting in self.inputs.published
        )
        self.assertEqual(validate_timetable(self.inputs, candidate).status, ValidationStatus.FEASIBLE_PROVISIONAL)
        report = compare_rescheduling(self.inputs, candidate)
        self.assertEqual({c.source_cell for c in report.mandatory_corrections}, set(LEGACY_ROOMS))
        self.assertEqual(len(report.mandatory_corrections), 2)
        self.assertEqual(report.total_changed_meetings, 2)
        self.assertEqual((report.optional_changed_meetings, report.optional_time_changes, report.optional_room_changes), (0, 0, 0))
        self.assertEqual([meeting.room_code for meeting in self.inputs.published if meeting.block_id in fixes], ["PL1", "NW-L"])

    def test_teacher_label_counts_remain_distinct(self):
        experimental = load_inputs(DATA / "fall-2026.experimental.json", SETTINGS)
        self.assertEqual(len(self.inputs.teachers), 46)
        self.assertEqual(len(experimental.teachers), 54)
        self.assertEqual(len(experimental.blocks), 178)
        self.assertEqual(len(self.inputs.alias_groups), 8)
        self.assertTrue(self.inputs.teachers.keys() <= experimental.teachers.keys())

    def test_experimental_teacher_unavailability_is_enforced(self):
        experimental = load_inputs(DATA / "fall-2026.experimental.json", SETTINGS)
        meeting = Meeting("SYN-O001", 1, "Mon-08:30", "F2")
        result = validate_timetable(experimental, (meeting,))
        issues = [issue for issue in result.hard_violations if issue.block_ids == (meeting.block_id,)]
        self.assertEqual([issue.code for issue in issues], ["TEACHER_UNAVAILABLE"])

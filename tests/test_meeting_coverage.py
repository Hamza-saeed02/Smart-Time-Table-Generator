"""Coverage tests for configured contact plans on the saved real and experimental data."""

from dataclasses import replace
from pathlib import Path
import unittest

from backend.scheduler.constraints import validate_timetable
from backend.scheduler.inputs import load_inputs
from tests._legacy_inputs import requires_legacy_inputs


DATA = Path(__file__).resolve().parents[1] / "data"
SETTINGS = DATA / "scheduling-assumptions.json"
COVERAGE_CODES = {
    "MISSING_MEETING_BLOCK",
    "DUPLICATE_MEETING_BLOCK",
    "UNEXPECTED_MEETING_BLOCK",
    "INVALID_DURATION",
    "NON_CONSECUTIVE_LAB",
}


def codes(result):
    return {issue.code for issue in result.hard_violations}


@requires_legacy_inputs
class MeetingCoverageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.real = load_inputs(DATA / "fall-2026.real.json", SETTINGS)
        cls.experimental = load_inputs(DATA / "fall-2026.experimental.json", SETTINGS)

    def real_candidate(self):
        return tuple(self.real.published)

    def test_complete_real_baseline_has_one_placement_per_required_block(self):
        candidate = self.real_candidate()
        self.assertEqual({meeting.block_id for meeting in candidate}, set(self.real.blocks))
        self.assertEqual(len(candidate), len(self.real.blocks))
        result = validate_timetable(self.real, candidate)
        self.assertFalse(COVERAGE_CODES & codes(result))

    def test_missing_meeting_is_detected(self):
        candidate = tuple(m for m in self.real_candidate() if m.block_id != "O-006/1")
        result = validate_timetable(self.real, candidate)
        missing, = (issue for issue in result.hard_violations if issue.code == "MISSING_MEETING_BLOCK")
        self.assertEqual(missing.block_ids, ("O-006/1",))

    def test_duplicate_meeting_is_detected(self):
        original = next(m for m in self.real.published if m.block_id == "O-006/1")
        result = validate_timetable(self.real, (*self.real_candidate(), original))
        duplicate, = (issue for issue in result.hard_violations if issue.code == "DUPLICATE_MEETING_BLOCK")
        self.assertEqual(duplicate.block_ids, ("O-006/1",))

    def test_unexpected_meeting_is_detected(self):
        original = next(m for m in self.real.published if m.block_id == "O-006/1")
        unexpected = replace(original, block_index=3, offering_id="O-006")
        result = validate_timetable(self.real, (*self.real_candidate(), unexpected))
        finding, = (issue for issue in result.hard_violations if issue.code == "UNEXPECTED_MEETING_BLOCK")
        self.assertEqual(finding.block_ids, ("O-006/3",))

    def test_incorrect_total_contact_duration_is_detected(self):
        original = next(m for m in self.real.published if m.block_id == "O-006/2")
        short = replace(original, end_minute=original.end_minute - 55)
        candidate = tuple(short if m.block_id == short.block_id else m for m in self.real_candidate())
        result = validate_timetable(self.real, candidate)
        duration, = (issue for issue in result.hard_violations if issue.code == "INVALID_DURATION")
        self.assertEqual(duration.block_ids, ("O-006/2",))
        self.assertEqual(duration.details["required_minutes"], 115)

    def test_incorrect_meeting_split_is_detected(self):
        original = next(m for m in self.real.published if m.block_id == "O-006/1")
        span = self.real.calendar.span(self.real.calendar.slots[original.start_slot_id], 3)
        combined = replace(original, occupied_slot_ids=tuple(slot.id for slot in span))
        candidate = tuple(
            combined if m.block_id == "O-006/1" else m
            for m in self.real_candidate() if m.block_id != "O-006/2"
        )
        result = validate_timetable(self.real, candidate)
        found = codes(result)
        self.assertIn("INVALID_DURATION", found)
        self.assertIn("MISSING_MEETING_BLOCK", found)

    def test_missing_lecture_component_is_detected_independently(self):
        block = self.real.blocks["O-109/1"]
        self.assertEqual(block.offering.kind, "LECTURE")
        candidate = tuple(m for m in self.real_candidate() if m.block_id != "O-109/1")
        result = validate_timetable(self.real, candidate)
        missing, = (
            issue for issue in result.hard_violations
            if issue.code == "MISSING_MEETING_BLOCK" and issue.block_ids == ("O-109/1",)
        )
        self.assertEqual(missing.details["course_code"], "SEN 320")

    def test_missing_lab_component_is_detected_independently(self):
        block = self.real.blocks["O-081/1"]
        self.assertEqual(block.offering.kind, "LAB")
        candidate = tuple(m for m in self.real_candidate() if m.block_id != "O-081/1")
        result = validate_timetable(self.real, candidate)
        missing, = (
            issue for issue in result.hard_violations
            if issue.code == "MISSING_MEETING_BLOCK" and issue.block_ids == ("O-081/1",)
        )
        self.assertEqual(missing.details["course_code"], "SEN 320")

    def test_contact_plan_splits_and_totals_are_exposed_for_known_offerings(self):
        self.assertEqual([self.real.blocks[f"O-006/{i}"].periods for i in (1, 2)], [1, 2])
        self.assertEqual(sum(self.real.blocks[f"O-006/{i}"].periods for i in (1, 2)), 3)
        self.assertEqual(self.real.blocks["O-007/1"].periods, 3)
        self.assertEqual(self.real.blocks["O-081/1"].offering.kind, "LAB")
        self.assertEqual(self.real.blocks["O-109/1"].offering.kind, "LECTURE")
        self.assertNotEqual(self.real.blocks["O-081/1"].offering.group_id,
                            self.real.blocks["O-109/1"].offering.group_id)

    def test_each_unresolved_project_cannot_be_scheduled(self):
        template = next(m for m in self.real.published if m.block_id == "O-006/1")
        for offering_id, course_code in (("O-088", "FYP 400"), ("O-097", "FYP 400"), ("O-106", "ESC 499")):
            with self.subTest(offering_id=offering_id):
                self.assertNotIn(offering_id, {block.offering.id for block in self.real.blocks.values()})
                misplaced = replace(template, offering_id=offering_id, block_index=1)
                result = validate_timetable(self.real, (*self.real_candidate(), misplaced))
                finding, = (
                    issue for issue in result.hard_violations
                    if issue.code == "UNRESOLVED_PROJECT" and issue.resource_id == offering_id
                )
                self.assertEqual(finding.details["course_code"], course_code)

    def test_experimental_published_rows_report_all_synthetic_blocks_as_missing(self):
        result = validate_timetable(self.experimental, self.experimental.published)
        missing = {
            issue.block_ids[0] for issue in result.hard_violations
            if issue.code == "MISSING_MEETING_BLOCK"
        }
        expected = set(self.experimental.blocks) - {m.block_id for m in self.experimental.published}
        self.assertEqual(missing, expected)
        self.assertEqual(len(missing), 46)
        self.assertNotIn("UNEXPECTED_MEETING_BLOCK", codes(result))


if __name__ == "__main__":
    unittest.main()

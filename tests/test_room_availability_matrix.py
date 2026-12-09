"""Room evidence is scoped to observed minutes and shared by all search modes."""

from dataclasses import replace
import unittest

from backend.scheduler.constraints import check_placement, validate_timetable
from backend.scheduler.inputs import Meeting, build_inputs_from_profile, room_period_status
from backend.scheduler.optimizer import PreparedSolver, SearchConfig
from tests.test_profiles import fixture_document


def _inputs(periods=2, matrix=True):
    dataset = fixture_document("dataset.json")
    dataset["rooms"].append({**dataset["rooms"][0], "code": "HALL-2"})
    for room in dataset["rooms"]:
        room["availability"] = {"verification": "UNKNOWN"}
    dataset["offerings"][0]["sessions"] = [periods]
    slots = [dict(id=f"Mon-{hour:02d}:30", weekday="Mon", start=f"{hour:02d}:30", end=f"{hour+1:02d}:25",
                  verification="VERIFIED") for hour in (8, 9, 10, 11, 12, 18, 19, 20)]
    dataset["calendar"].update(periods=slots, teaching_period_ids=[slot["id"] for slot in slots],
                               period_start_spacing_minutes=60, single_period_elapsed_minutes=55)
    if matrix:
        statuses = ((8, "AVAILABLE"), (9, "UNAVAILABLE"), (10, "UNKNOWN"), (11, "AVAILABLE"),
                    (12, "AVAILABLE"), (18, "AVAILABLE"))
        dataset["room_availability_matrix"] = {"rooms": {"HALL-1": [
            dict(weekday="Mon", start=f"{hour:02d}:30", end=f"{hour+1:02d}:25", status=status,
                  source_cell=f"Facilities!B{hour}", verification="VERIFIED") for hour, status in statuses
        ]}}
    return build_inputs_from_profile(dataset, fixture_document("policies.json"))


class MatrixPlacementTests(unittest.TestCase):
    def test_explicit_available_and_unavailable_slots(self):
        inputs = _inputs()
        block = inputs.blocks["O-LEC-A/1"]
        _, issues = check_placement(inputs, block, Meeting("O-LEC-A", 1, "Mon-11:30", "HALL-1"))
        self.assertFalse(issues)  # Both occupied periods are explicitly 1.
        _, issues = check_placement(inputs, block, Meeting("O-LEC-A", 1, "Mon-08:30", "HALL-1"))
        self.assertEqual([issue.code for issue in issues], ["ROOM_SLOT_UNAVAILABLE"])
        self.assertEqual(issues[0].details["slot_ids"], ("Mon-09:30",))
        self.assertEqual(issues[0].details["availability_cells"], ("Facilities!B9",))

    def test_blank_absent_room_and_after_hours_warn_without_denying(self):
        inputs = _inputs()
        self.assertNotIn("Mon-10:30", inputs.room_slot_availability["HALL-1"])
        self.assertNotIn("HALL-2", inputs.room_slot_availability)
        meetings = (
            Meeting("O-LEC-A", 1, "Mon-18:30", "HALL-1"),  # 18:30 known, 19:30 out of range
            Meeting("O-LEC-B", 1, "Mon-10:30", "HALL-1"),  # blank cell
            Meeting("O-LAB-A", 1, "Mon-08:30", "LAB-X"),   # room absent from matrix
        )
        result = validate_timetable(inputs, meetings)
        self.assertEqual(result.hard_violation_count, 0)
        warning, = (issue for issue in result.warnings if issue.code == "ROOM_AVAILABILITY_UNKNOWN")
        self.assertEqual(warning.details["unknown_room_periods"], 3)
        self.assertEqual(set(warning.block_ids), {meeting.block_id for meeting in meetings})
        _, issues = check_placement(inputs, inputs.blocks["O-LEC-B/1"], Meeting("O-LEC-B", 1, "Mon-09:30", "HALL-2"))
        self.assertFalse(issues)  # HALL-1's 0 does not apply to another room.

    def test_three_period_class_rejects_a_single_zero_and_allows_past_matrix_end(self):
        inputs = _inputs(periods=3)
        block = inputs.blocks["O-LEC-A/1"]
        _, issues = check_placement(inputs, block, Meeting("O-LEC-A", 1, "Mon-08:30", "HALL-1"))
        self.assertEqual([issue.code for issue in issues], ["ROOM_SLOT_UNAVAILABLE"])
        placed, issues = check_placement(inputs, block, Meeting("O-LEC-A", 1, "Mon-18:30", "HALL-1"))
        self.assertFalse(issues)
        self.assertEqual(placed.occupied_slot_ids, ("Mon-18:30", "Mon-19:30", "Mon-20:30"))

    def test_optimizers_and_repair_check_the_same_matrix(self):
        original = (
            Meeting("O-LEC-A", 1, "Mon-08:30", "HALL-1"),
            Meeting("O-LEC-B", 1, "Mon-11:30", "HALL-1"),
            Meeting("O-LAB-A", 1, "Mon-10:30", "LAB-X"),
        )
        self.assertFalse(validate_timetable(_inputs(matrix=False), original).hard_violations)
        inputs = replace(_inputs(), published=original)
        solver = PreparedSolver(inputs)
        for algorithm in ("ga", "sa"):
            for mode, repair in (("reference", False), ("scratch", False), ("reference", True)):
                with self.subTest(algorithm=algorithm, mode=mode, repair=repair):
                    result = solver.solve(algorithm, SearchConfig(generation_mode=mode, repair=repair,
                                                                 candidate_budget=8, population_size=4))
                    self.assertEqual(result.status, "COMPLETE")
                    self.assertEqual({meeting.block_id for meeting in result.meetings}, set(inputs.blocks))
                    self.assertEqual(len(result.meetings), 3)
                    self.assertFalse(validate_timetable(inputs, result.meetings).hard_violations)
                    self.assertFalse(validate_timetable(inputs, result.initialization.meetings).hard_violations)
                    if repair:
                        self.assertEqual(result.changes.comparison.changed_meetings, 1)
                        self.assertEqual(result.changes.comparison.time_changes, 0)
                        self.assertEqual(result.changes.comparison.room_changes, 1)

    def test_university_b_does_not_need_a_matrix(self):
        inputs = build_inputs_from_profile(fixture_document("dataset.json"), fixture_document("policies.json"))
        self.assertIsNone(inputs.room_slot_availability)
        result = PreparedSolver(inputs).solve("sa", SearchConfig(generation_mode="scratch", candidate_budget=6))
        self.assertEqual(len(result.meetings), 3)
        self.assertTrue(all(warning.code != "ROOM_AVAILABILITY_UNKNOWN" for warning in result.validation.warnings))

    def test_unverified_room_restrictions_do_not_close_or_confirm_a_period(self):
        dataset = fixture_document("dataset.json")
        dataset["rooms"][0]["availability"] = {
            "verification": "UNVERIFIED", "default": "ALL_PERMITTED_SLOTS", "unavailable_period_ids": ["Mon-09:00"],
        }
        dataset["room_availability_matrix"] = {"rooms": {"HALL-1": [
            dict(weekday="Mon", start="09:00", end="10:30", status="UNAVAILABLE", verification="UNVERIFIED"),
        ]}}
        dataset["calendar"]["closures"] = [
            dict(room_code="HALL-1", weekday="Mon", start="09:00", end="12:10", verification="UNKNOWN"),
        ]
        inputs = build_inputs_from_profile(dataset, fixture_document("policies.json"))
        meeting = Meeting("O-LEC-A", 1, "Mon-09:00", "HALL-1")
        self.assertFalse(check_placement(inputs, inputs.blocks[meeting.block_id], meeting)[1])
        self.assertEqual(room_period_status(inputs, "HALL-1", inputs.calendar.slots["Mon-09:00"]), "UNKNOWN")

    def test_confirmed_windows_cover_passing_gaps_and_matrix_closures_block_them(self):
        dataset = fixture_document("dataset.json")
        dataset["rooms"][0]["availability"] = {"verification": "VERIFIED", "authorized_windows": [
            dict(weekday="Mon", start="09:00", end="12:10"),
        ]}
        policies = fixture_document("policies.json")
        inputs = build_inputs_from_profile(dataset, policies)
        lesson = inputs.blocks["O-LEC-A/1"]
        monday = Meeting("O-LEC-A", 1, "Mon-09:00", "HALL-1")
        self.assertFalse(check_placement(inputs, lesson, monday)[1])
        _, issues = check_placement(inputs, lesson, replace(monday, start_slot_id="Tue-09:00"))
        self.assertEqual([finding.code for finding in issues], ["ROOM_OUTSIDE_AUTHORIZED_WINDOW"])
        dataset["room_availability_matrix"] = {"rooms": {"HALL-1": [
            dict(weekday="Mon", start="10:32", end="10:38", status="UNAVAILABLE", verification="VERIFIED",
                 source_cell="Facilities!C2"),
        ]}}
        inputs = build_inputs_from_profile(dataset, policies)
        _, issues = check_placement(inputs, inputs.blocks[lesson.id], monday)
        self.assertEqual([finding.code for finding in issues], ["ROOM_SLOT_UNAVAILABLE"])
        self.assertEqual(issues[0].details["availability_cells"], ("Facilities!C2",))

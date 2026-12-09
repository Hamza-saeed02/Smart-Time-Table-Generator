"""Extended scheduling inputs exercise the same engine through a saved profile."""

from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from backend.profiles import ProfileError, ProfileStore
from backend.scheduler.constraints import check_placement, validate_timetable
from backend.scheduler.curriculum import load_canonical_dataset
from backend.scheduler.initial_timetable import construct_initial_timetable
from backend.scheduler.inputs import Meeting, build_inputs_from_profile
from tests.test_profiles import UNIVERSITY_B, fixture_document


def mixed_profile():
    dataset = fixture_document("dataset.json")
    calendar = dataset["calendar"]
    del calendar["period_start_spacing_minutes"], calendar["single_period_elapsed_minutes"]
    calendar["periods"][0].update(end="09:50", next_period_id="Mon-10:40")
    calendar["periods"][1].update(end="11:20")
    calendar["periods"][3].update(end="09:50", next_period_id="Tue-10:40")
    calendar["periods"][4].update(end="11:20")
    offering = dataset["offerings"][0]
    del offering["group_id"], offering["teacher_id"]
    offering.update(group_ids=["GROUP-A", "GROUP-B"], teacher_ids=["LECT-A", "LECT-B"],
                    resource_ids=["KIT"], sessions=[{"duration_minutes": 140}])
    dataset["resources"] = [{"id": "KIT", "kind": "equipment"}]
    return dataset


class ExtendedModelTests(unittest.TestCase):
    def test_mixed_periods_and_shared_teaching_survive_profile_restart(self):
        dataset = mixed_profile()
        with TemporaryDirectory() as temporary:
            store = ProfileStore(Path(temporary) / "profiles")
            store.initialize(seed_default=False)
            store.import_profile(UNIVERSITY_B, dataset=dataset, policies=fixture_document("policies.json"),
                                 curriculum=fixture_document("curriculum.json"))
            loaded = ProfileStore(store.root).load(UNIVERSITY_B)
            inputs = loaded.scheduling_inputs()
        result = construct_initial_timetable(inputs)
        self.assertEqual((result.scheduled_meetings, len(result.hard_violations)), (3, 0))
        meeting = next(row for row in result.meetings if row.offering_id == "O-LEC-A")
        checked, issues = check_placement(inputs, inputs.blocks[meeting.block_id], meeting)
        self.assertFalse(issues)
        self.assertEqual(checked.assignment.teacher_label_ids, ("LECT-A", "LECT-B"))
        self.assertEqual(checked.assignment.time.end - checked.assignment.time.start, 140)
        self.assertEqual(checked.occupied_slot_ids, ("Mon-09:00", "Mon-10:40"))
        actual = load_canonical_dataset(dataset)
        self.assertEqual({row.section_id for row in actual.offerings if row.id == meeting.offering_id},
                         {"GROUP-A", "GROUP-B"})

    def test_all_teachers_groups_and_exclusive_resources_are_checked(self):
        dataset = mixed_profile()
        dataset["offerings"][2]["resource_ids"] = ["KIT"]
        dataset["rooms"].append({**dataset["rooms"][0], "code": "HALL-2"})
        inputs = build_inputs_from_profile(dataset, fixture_document("policies.json"))
        result = validate_timetable(inputs, (
            Meeting("O-LEC-A", 1, "Mon-09:00", "HALL-1"),
            Meeting("O-LAB-A", 1, "Tue-09:00", "LAB-X"),
            Meeting("O-LEC-B", 1, "Mon-10:40", "HALL-2"),
        ))
        self.assertEqual({issue.code for issue in result.hard_violations},
                         {"TEACHER_CLASH", "SECTION_CLASH", "RESOURCE_CLASH"})
        findings = {issue.code: issue.resource_id for issue in result.hard_violations}
        self.assertEqual(findings, {"TEACHER_CLASH": "LECT-B", "SECTION_CLASH": "GROUP-B", "RESOURCE_CLASH": "KIT"})

        dataset["rooms"][0]["capacity"] = 29
        dataset["teachers"][1]["availability"]["unavailable_period_ids"] = ["Mon-10:40"]
        inputs = build_inputs_from_profile(dataset, fixture_document("policies.json"))
        _, issues = check_placement(inputs, inputs.blocks["O-LEC-A/1"], Meeting("O-LEC-A", 1, "Mon-09:00", "HALL-1"))
        self.assertEqual({issue.code for issue in issues}, {"ROOM_OVER_CAPACITY", "TEACHER_UNAVAILABLE"})

    def test_a_mixed_span_does_not_cross_an_undeclared_gap_or_accept_a_partial_period(self):
        dataset = mixed_profile()
        for minutes, link in ((140, False), (130, True)):
            with self.subTest(minutes=minutes, link=link):
                trial = deepcopy(dataset)
                trial["offerings"][0]["sessions"] = [{"duration_minutes": minutes}]
                if not link:
                    del trial["calendar"]["periods"][0]["next_period_id"]
                inputs = build_inputs_from_profile(trial, fixture_document("policies.json"))
                _, issues = check_placement(inputs, inputs.blocks["O-LEC-A/1"], Meeting("O-LEC-A", 1, "Mon-09:00", "HALL-1"))
                self.assertEqual([issue.code for issue in issues], ["INVALID_CALENDAR_SLOT"])

    def test_dated_holiday_and_room_closure_apply_only_in_the_selected_week(self):
        dataset = mixed_profile()
        evidence = {"hard": True, "verification": "VERIFIED"}
        dataset["calendar"]["closures"] = [
            {**evidence, "date": "2027-02-01"},
            {**evidence, "date": "2027-02-02", "room_code": "HALL-1", "start": "09:55", "end": "10:05"},
        ]
        policies = fixture_document("policies.json")
        closed = build_inputs_from_profile(dataset, policies, week_of="2027-02-01")
        open_week = build_inputs_from_profile(dataset, policies, week_of="2027-02-08")
        for start, code in (("Mon-09:00", "INVALID_CALENDAR_SLOT"), ("Tue-09:00", "ROOM_UNAVAILABLE")):
            meeting = Meeting("O-LEC-A", 1, start, "HALL-1")
            _, issues = check_placement(closed, closed.blocks[meeting.block_id], meeting)
            self.assertEqual([issue.code for issue in issues], [code])
            self.assertFalse(check_placement(open_week, open_week.blocks[meeting.block_id], meeting)[1])
        template = construct_initial_timetable(build_inputs_from_profile(dataset, policies))
        self.assertIn("DATED_CLOSURES_NOT_APPLIED", {finding.code for finding in template.warnings})

    def test_invalid_extended_data_cannot_be_saved(self):
        dataset = mixed_profile()
        dataset["offerings"][0]["teacher_ids"].append("LECT-B")
        with TemporaryDirectory() as temporary:
            store = ProfileStore(temporary)
            with self.assertRaisesRegex(ProfileError, r"teacher_ids.*duplicate"):
                store.import_profile(UNIVERSITY_B, dataset=dataset, policies=fixture_document("policies.json"),
                                     curriculum=fixture_document("curriculum.json"))

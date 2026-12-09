"""Isolated checks on small, fully specified scheduling inputs."""

from typing import NamedTuple
import unittest

from backend.scheduler.constraints import ValidationStatus, validate_timetable
from backend.scheduler.inputs import (
    VERIFIED,
    UNKNOWN,
    Assignment,
    Availability,
    Meeting,
    TimeWindow,
    build_inputs,
)
from backend.scheduler.rescheduling import compare_rescheduling


class OfferingSpec(NamedTuple):
    id: str
    teacher: str = "T1"
    group: str = "S1"
    kind: str = "LECTURE"
    lengths: tuple[int, ...] | None = (1,)


def verified_availability(*blocked):
    return {
        "source_classification": "REAL", "default": "ALL_PERMITTED_SLOTS", "unavailable_slot_ids": list(blocked),
        "verification": VERIFIED,
    }


def sample_records(*offerings, period_minutes=55, extra_starts=()):
    offerings = offerings or (OfferingSpec("A"),)
    teachers = ("T1", "T2", "T3")
    groups = ("S1", "S2", "S3")
    rooms = {"R1": "LECTURE", "R2": "LECTURE", "L1": "LAB"}
    starts = [("Mon", hour, 30) for hour in range(8, 13)]
    slots = []
    for weekday, hour, minute in [*starts, *extra_starts]:
        end_hour, end_minute = divmod(hour * 60 + minute + period_minutes, 60)
        start = f"{hour:02}:{minute:02}"
        slots.append({
            "id": f"{weekday}-{start}", "weekday": weekday, "start": start, "end": f"{end_hour:02}:{end_minute:02}",
            "eligibility": "ALL_GROUPS", "source_classification": "REAL",
        })
    dataset = {
        "sections": [{"id": group} for group in groups],
        "teacher_labels": [{"id": teacher} for teacher in teachers],
        "rooms": [{"code": room} for room in rooms],
        "course_variants": [{"id": o.id, "code": o.id, "type": o.kind} for o in offerings],
        "offerings": [
            {
                "id": o.id, "course_variant_id": o.id, "attendance_group_id": o.group,
                "teacher_label_id": o.teacher,
            }
            for o in offerings
        ],
    }
    settings = {
        "calendar": {
            "source_classification": "REAL", "verification": VERIFIED,
            "approved_teaching_slots": [slot["id"] for slot in slots],
            "friday_prayer_window": [], "csp_event_windows": [], "period_start_spacing_minutes": 60,
            "single_period_elapsed_minutes": period_minutes, "slots": slots,
        },
        "room_compatibility": {"room_type_by_session_type": {"LECTURE": "LECTURE", "LAB": "LAB"}},
        "room_settings": [
            {
                "room_code": code, "room_type": kind, "source_classification": "REAL", "capacity": 30,
                "kind_verification": VERIFIED, "capacity_verification": VERIFIED,
                "capacity_provenance": "REAL", "availability": verified_availability(),
            }
            for code, kind in rooms.items()
        ],
        "group_sizes": [
            {"attendance_group_id": group, "student_count": 20, "source_classification": "REAL", "verification": VERIFIED}
            for group in groups
        ],
        "teacher_profiles": [
            {
                "id": teacher, "label_ids": [teacher], "identity_status": "WORKBOOK_LABEL",
                "availability": verified_availability(),
            }
            for teacher in teachers
        ],
        "contact_requirements": [
            {"offering_id": o.id, "session_lengths_periods": o.lengths, "source_classification": "REAL", "verification": VERIFIED}
            for o in offerings
        ],
    }
    return dataset, settings


class HardConstraintTests(unittest.TestCase):
    def assert_violation(self, inputs, meetings, code):
        result = validate_timetable(inputs, meetings)
        self.assertEqual(result.status, ValidationStatus.INVALID)
        self.assertEqual(result.hard_violation_count, 1)
        self.assertEqual([issue.code for issue in result.hard_violations], [code])
        return result.hard_violations[0]

    def test_teacher_collision(self):
        inputs = build_inputs(*sample_records(OfferingSpec("A"), OfferingSpec("B", group="S2")))
        meetings = (Meeting("A", 1, "Mon-08:30", "R1"), Meeting("B", 1, "Mon-08:30", "R2"))
        issue = self.assert_violation(inputs, meetings, "TEACHER_CLASH")
        self.assertEqual(issue.resource_id, "T1")

    def test_section_collision(self):
        inputs = build_inputs(*sample_records(OfferingSpec("A"), OfferingSpec("B", teacher="T2")))
        meetings = (Meeting("A", 1, "Mon-08:30", "R1"), Meeting("B", 1, "Mon-08:30", "R2"))
        issue = self.assert_violation(inputs, meetings, "SECTION_CLASH")
        self.assertEqual(issue.resource_id, "S1")

    def test_room_collision(self):
        inputs = build_inputs(*sample_records(OfferingSpec("A"), OfferingSpec("B", "T2", "S2")))
        meetings = (Meeting("A", 1, "Mon-08:30", "R1"), Meeting("B", 1, "Mon-08:30", "R1"))
        issue = self.assert_violation(inputs, meetings, "ROOM_CLASH")
        self.assertEqual(issue.resource_id, "R1")

    def test_overlapping_meetings_with_different_durations(self):
        inputs = build_inputs(*sample_records(OfferingSpec("A", lengths=(2,)), OfferingSpec("B", group="S2")))
        meetings = (Meeting("A", 1, "Mon-08:30", "R1"), Meeting("B", 1, "Mon-09:30", "R2"))
        issue = self.assert_violation(inputs, meetings, "TEACHER_CLASH")
        self.assertEqual(issue.block_ids, ("A/1", "B/1"))
        self.assertEqual(issue.details["slot_id"], "Mon-09:30")

    def test_full_interval_detects_overlap_without_a_shared_start_grid_slot(self):
        inputs = build_inputs(*sample_records(
            OfferingSpec("A", lengths=(2,)), OfferingSpec("B", group="S2"),
            period_minutes=25, extra_starts=(("Mon", 9, 0),),
        ))
        meetings = (Meeting("A", 1, "Mon-08:30", "R1"), Meeting("B", 1, "Mon-09:00", "R2"))
        self.assert_violation(inputs, meetings, "TEACHER_CLASH")

    def test_meetings_touching_at_an_endpoint_do_not_overlap(self):
        inputs = build_inputs(*sample_records(OfferingSpec("A", lengths=(2,)), OfferingSpec("B"), period_minutes=60))
        meetings = (Meeting("A", 1, "Mon-08:30", "R1"), Meeting("B", 1, "Mon-10:30", "R1"))
        result = validate_timetable(inputs, meetings)
        self.assertEqual(result.status, ValidationStatus.VERIFIED_FEASIBLE)
        self.assertFalse(result.hard_violations)
        self.assertFalse(result.warnings)

    def test_lecture_in_a_lab(self):
        inputs = build_inputs(*sample_records())
        self.assert_violation(inputs, (Meeting("A", 1, "Mon-08:30", "L1"),), "ROOM_TYPE_MISMATCH")

    def test_lab_in_a_lecture_room(self):
        inputs = build_inputs(*sample_records(OfferingSpec("A", kind="LAB", lengths=(3,))))
        self.assert_violation(inputs, (Meeting("A", 1, "Mon-08:30", "R1"),), "ROOM_TYPE_MISMATCH")

    def test_room_capacity_exceeded(self):
        dataset, settings = sample_records()
        settings["group_sizes"][0]["student_count"] = 31
        inputs = build_inputs(dataset, settings)
        issue = self.assert_violation(inputs, (Meeting("A", 1, "Mon-08:30", "R1"),), "ROOM_OVER_CAPACITY")
        self.assertEqual((issue.details["capacity"], issue.details["enrollment"]), (30, 31))

    def test_teacher_unavailable_during_later_period_of_block(self):
        dataset, settings = sample_records(OfferingSpec("A", lengths=(2,)))
        settings["teacher_profiles"][0]["availability"] = verified_availability("Mon-09:30")
        inputs = build_inputs(dataset, settings)
        issue = self.assert_violation(inputs, (Meeting("A", 1, "Mon-08:30", "R1"),), "TEACHER_UNAVAILABLE")
        self.assertEqual(issue.details["slot_ids"], ("Mon-09:30",))

    def test_configured_room_closure(self):
        dataset, settings = sample_records()
        settings["room_settings"][0]["availability"] = verified_availability("Mon-08:30")
        inputs = build_inputs(dataset, settings)
        self.assert_violation(inputs, (Meeting("A", 1, "Mon-08:30", "R1"),), "ROOM_UNAVAILABLE")

    def test_lab_ends_before_required_duration(self):
        inputs = build_inputs(*sample_records(OfferingSpec("A", kind="LAB", lengths=(3,))))
        meeting = Meeting("A", 1, "Mon-08:30", "L1", end_minute=10 * 60 + 25)
        issue = self.assert_violation(inputs, (meeting,), "INVALID_DURATION")
        self.assertEqual(issue.details["required_minutes"], 175)

    def test_wrong_number_of_claimed_periods(self):
        inputs = build_inputs(*sample_records(OfferingSpec("A", lengths=(2,))))
        meeting = Meeting("A", 1, "Mon-08:30", "R1", occupied_slot_ids=("Mon-08:30",))
        self.assert_violation(inputs, (meeting,), "INVALID_DURATION")

    def test_lab_claims_non_consecutive_periods(self):
        inputs = build_inputs(*sample_records(OfferingSpec("A", kind="LAB", lengths=(3,))))
        meeting = Meeting("A", 1, "Mon-08:30", "L1", occupied_slot_ids=("Mon-08:30", "Mon-10:30", "Mon-11:30"))
        self.assert_violation(inputs, (meeting,), "NON_CONSECUTIVE_LAB")

    def test_lab_cannot_span_a_missing_calendar_period(self):
        dataset, settings = sample_records(OfferingSpec("A", kind="LAB", lengths=(3,)))
        calendar = settings["calendar"]
        calendar["slots"] = [slot for slot in calendar["slots"] if slot["id"] != "Mon-09:30"]
        calendar["approved_teaching_slots"].remove("Mon-09:30")
        inputs = build_inputs(dataset, settings)
        self.assert_violation(inputs, (Meeting("A", 1, "Mon-08:30", "L1"),), "NON_CONSECUTIVE_LAB")

    def test_unknown_calendar_slot(self):
        inputs = build_inputs(*sample_records())
        self.assert_violation(inputs, (Meeting("A", 1, "Mon-08:00", "R1"),), "INVALID_CALENDAR_SLOT")

    def test_section_cannot_use_an_allied_only_period_in_its_span(self):
        dataset, settings = sample_records(OfferingSpec("A", lengths=(2,)))
        settings["calendar"]["slots"][1]["eligibility"] = "ALLIED_ONLY"
        inputs = build_inputs(dataset, settings)
        self.assert_violation(inputs, (Meeting("A", 1, "Mon-08:30", "R1"),), "INVALID_CALENDAR_SLOT")

    def test_known_calendar_blackout_inside_elapsed_block(self):
        dataset, settings = sample_records(OfferingSpec("A", lengths=(2,)))
        settings["calendar"]["closed_windows"] = [{"weekday": "Mon", "start": "09:25", "end": "09:30"}]
        inputs = build_inputs(dataset, settings)
        self.assert_violation(inputs, (Meeting("A", 1, "Mon-08:30", "R1"),), "INVALID_CALENDAR_SLOT")

    def test_unresolved_project_cannot_be_placed(self):
        inputs = build_inputs(*sample_records(OfferingSpec("P", kind="PROJECT", lengths=None)))
        self.assert_violation(inputs, (Meeting("P", 1, "Mon-08:30", "R1"),), "UNRESOLVED_PROJECT")

    def test_unapproved_teacher_substitution(self):
        inputs = build_inputs(*sample_records())
        meeting = Meeting("A", 1, "Mon-08:30", "R1", teacher_label_id="T2")
        self.assert_violation(inputs, (meeting,), "UNAPPROVED_TEACHER_SUBSTITUTION")

    def test_approved_substitute_is_fixed_for_the_offering(self):
        inputs = build_inputs(*sample_records(), approved_substitutions={"A": "T2"})
        meeting = Meeting("A", 1, "Mon-08:30", "R1", teacher_label_id="T2")
        self.assertEqual(validate_timetable(inputs, (meeting,)).status, ValidationStatus.VERIFIED_FEASIBLE)
        original = Meeting("A", 1, "Mon-08:30", "R1", teacher_label_id="T1")
        self.assert_violation(inputs, (original,), "UNAPPROVED_TEACHER_SUBSTITUTION")

    def test_missing_required_block(self):
        inputs = build_inputs(*sample_records())
        self.assert_violation(inputs, (), "MISSING_MEETING_BLOCK")

    def test_duplicate_block_does_not_count_as_a_clash(self):
        inputs = build_inputs(*sample_records())
        meeting = Meeting("A", 1, "Mon-08:30", "R1")
        self.assert_violation(inputs, (meeting, meeting), "DUPLICATE_MEETING_BLOCK")

    def test_new_block_must_be_in_the_contact_plan(self):
        inputs = build_inputs(*sample_records())
        meetings = (Meeting("A", 1, "Mon-08:30", "R1"), Meeting("A", 2, "Mon-09:30", "R1"))
        self.assert_violation(inputs, meetings, "UNEXPECTED_MEETING_BLOCK")

    def test_locked_block_cannot_move(self):
        lock = Assignment(TimeWindow("Mon", 8 * 60 + 30, 9 * 60 + 25), "T1", "R1")
        inputs = build_inputs(*sample_records(), locks={"A/1": lock})
        self.assert_violation(inputs, (Meeting("A", 1, "Mon-08:30", "R2"),), "LOCKED_MEETING_CHANGED")


class ProvenanceTests(unittest.TestCase):
    def assert_provisional(self, inputs, meetings, code):
        result = validate_timetable(inputs, meetings)
        self.assertEqual(result.status, ValidationStatus.FEASIBLE_PROVISIONAL)
        self.assertFalse(result.hard_violations)
        self.assertIn(code, {issue.code for issue in result.warnings})
        return result

    def test_unknown_teacher_availability_warns_without_blocking(self):
        dataset, settings = sample_records()
        settings["teacher_profiles"][0]["availability"] = None
        inputs = build_inputs(dataset, settings)
        self.assert_provisional(inputs, (Meeting("A", 1, "Mon-08:30", "R1"),), "AVAILABILITY_UNVERIFIED")

    def test_synthetic_availability_cannot_verify_a_real_teacher(self):
        override = Availability(provenance="SYNTHETIC")
        inputs = build_inputs(*sample_records(), teacher_availability_overrides={"T1": override})
        self.assert_provisional(inputs, (Meeting("A", 1, "Mon-08:30", "R1"),), "AVAILABILITY_UNVERIFIED")

    def test_explicitly_configured_unavailability_is_hard_even_if_other_times_are_unverified(self):
        override = Availability(unavailable_slot_ids=frozenset({"Mon-08:30"}), provenance="ASSUMED")
        inputs = build_inputs(*sample_records(), teacher_availability_overrides={"T1": override})
        result = validate_timetable(inputs, (Meeting("A", 1, "Mon-08:30", "R1"),))
        self.assertEqual(result.status, ValidationStatus.INVALID)
        self.assertEqual([issue.code for issue in result.hard_violations], ["TEACHER_UNAVAILABLE"])
        self.assertEqual([issue.code for issue in result.warnings], ["AVAILABILITY_UNVERIFIED"])

    def test_assumed_room_capacity_is_reported_as_provisional(self):
        dataset, settings = sample_records()
        settings["room_settings"][0]["capacity_provenance"] = "ASSUMED"
        settings["room_settings"][0]["capacity_verification"] = UNKNOWN
        inputs = build_inputs(dataset, settings)
        self.assert_provisional(inputs, (Meeting("A", 1, "Mon-08:30", "R1"),), "CAPACITY_ASSUMED")

    def test_missing_capacity_does_not_invent_a_limit(self):
        dataset, settings = sample_records()
        settings["room_settings"][0]["capacity"] = None
        inputs = build_inputs(dataset, settings)
        self.assert_provisional(inputs, (Meeting("A", 1, "Mon-08:30", "R1"),), "CAPACITY_UNKNOWN")

    def test_unknown_calendar_breaks_do_not_invent_restrictions(self):
        dataset, settings = sample_records(extra_starts=(("Fri", 12, 30),))
        settings["calendar"]["friday_prayer_window"] = None
        settings["calendar"]["verification"] = UNKNOWN
        inputs = build_inputs(dataset, settings)
        self.assert_provisional(inputs, (Meeting("A", 1, "Fri-12:30", "R1"),), "CALENDAR_PROVISIONAL")

    def test_unscheduled_project_remains_unresolved(self):
        inputs = build_inputs(*sample_records(OfferingSpec("P", kind="PROJECT", lengths=None)))
        self.assert_provisional(inputs, (), "PROJECT_REQUIREMENTS_UNRESOLVED")

    def test_potential_teacher_alias_collision_is_not_a_hard_clash(self):
        dataset, settings = sample_records(OfferingSpec("A", lengths=(2,)), OfferingSpec("B", "T2", "S2"))
        settings["teacher_profiles"] = [{
            "id": "possible-alias", "label_ids": ["T1", "T2"], "identity_status": "PROVISIONAL_ALIAS_GROUP",
            "availability": verified_availability("Mon-09:30"),
        }]
        inputs = build_inputs(dataset, settings)
        meetings = (Meeting("A", 1, "Mon-08:30", "R1"), Meeting("B", 1, "Mon-09:30", "R2"))
        result = self.assert_provisional(inputs, meetings, "POTENTIAL_ALIAS_CLASH")
        finding, = (issue for issue in result.warnings if issue.code == "POTENTIAL_ALIAS_CLASH")
        self.assertEqual(finding.details["teacher_label_ids"], ("T1", "T2"))
        self.assertEqual(finding.details["overlap_start_minute"], 9 * 60 + 30)


class ReschedulingTests(unittest.TestCase):
    def test_counts_one_optional_meeting_with_both_time_and_room_changes(self):
        inputs = build_inputs(*sample_records())
        baseline = (Meeting("A", 1, "Mon-08:30", "R1"),)
        result = compare_rescheduling(inputs, (Meeting("A", 1, "Mon-09:30", "R2"),), baseline=baseline)
        self.assertFalse(result.mandatory_corrections)
        self.assertEqual(result.optional_changed_meetings, 1)
        self.assertEqual((result.optional_time_changes, result.optional_room_changes), (1, 1))
        self.assertEqual(result.total_changed_meetings, 1)

    def test_mandatory_room_and_optional_time_on_same_block_are_separate(self):
        inputs = build_inputs(*sample_records())
        baseline = (Meeting("A", 1, "Mon-08:30", "L1"),)
        result = compare_rescheduling(inputs, (Meeting("A", 1, "Mon-09:30", "R1"),), baseline=baseline)
        correction, = result.mandatory_corrections
        self.assertEqual((correction.field, correction.reason_codes), ("room", ("ROOM_TYPE_MISMATCH",)))
        self.assertEqual(result.optional_changed_meetings, 1)
        self.assertEqual((result.optional_time_changes, result.optional_room_changes), (1, 0))
        self.assertEqual(result.total_changed_meetings, 1)

    def test_time_change_for_fixed_teacher_unavailability_is_mandatory(self):
        override = Availability(
            unavailable_slot_ids=frozenset({"Mon-08:30"}),
            provenance="REAL",
            verification=VERIFIED,
        )
        inputs = build_inputs(*sample_records(), teacher_availability_overrides={"T1": override})
        baseline = (Meeting("A", 1, "Mon-08:30", "R1"),)
        result = compare_rescheduling(inputs, (Meeting("A", 1, "Mon-09:30", "R1"),), baseline=baseline)
        correction, = result.mandatory_corrections
        self.assertEqual((correction.field, correction.reason_codes), ("weekly_start", ("TEACHER_UNAVAILABLE",)))
        self.assertEqual(result.optional_changed_meetings, 0)

    def test_approved_substitution_is_reported_outside_optional_optimization(self):
        dataset, settings = sample_records()
        baseline_inputs = build_inputs(dataset, settings)
        inputs = build_inputs(dataset, settings, approved_substitutions={"A": "T2"})
        placement = (Meeting("A", 1, "Mon-08:30", "R1"),)
        result = compare_rescheduling(inputs, placement, baseline=placement, baseline_inputs=baseline_inputs)
        correction, = result.mandatory_corrections
        self.assertEqual((correction.field, correction.before, correction.after), ("teacher", "T1", "T2"))
        self.assertEqual(result.optional_changed_meetings, 0)

    def test_invalid_candidate_cannot_be_reported_as_a_feasible_repair(self):
        inputs = build_inputs(*sample_records())
        with self.assertRaisesRegex(ValueError, "ROOM_TYPE_MISMATCH"):
            compare_rescheduling(inputs, (Meeting("A", 1, "Mon-08:30", "L1"),))

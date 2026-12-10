"""Check the shared section scores on timetables with hand-computable outcomes."""

from dataclasses import replace
import unittest

from backend.scheduler.constraints import validate_timetable
from backend.scheduler.inputs import Meeting, build_inputs, build_inputs_from_profile
from backend.scheduler.objective import BALANCED_WEEK_FITNESS_MODEL, FITNESS_MODEL, Objective
from backend.scheduler.optimizer import PreparedSolver, SearchConfig
from backend.scheduler.schema import SchemaError, resolve_soft_weights, student_convenience_policy, validate_policies
from backend.scheduler.search import PlacementSpace
from backend.scheduler.student_convenience import balanced_week_policy
from tests.test_constraints import OfferingSpec, sample_records
from tests.test_profiles import fixture_document


class StudentConvenienceTests(unittest.TestCase):
    def score(self, inputs, *meetings, fitness_model=FITNESS_MODEL):
        self.assertFalse(validate_timetable(inputs, meetings).hard_violations)
        space = PlacementSpace(inputs)
        score = Objective(space, {}, fitness_model=fitness_model).assess(space.encode(meetings))
        for penalty in score.penalties.values():
            self.assertGreaterEqual(penalty.raw, 0)
            self.assertLessEqual(penalty.raw, penalty.bound)
        return score

    def test_gaps_count_eligible_minutes_only_between_classes_on_a_mixed_calendar(self):
        dataset = fixture_document("dataset.json")
        dataset["offerings"][0]["sessions"] = [1]
        periods = [
            ("Mon", "08:00", "08:50"), ("Mon", "09:00", "09:40"), ("Mon", "10:00", "10:30"),
            ("Mon", "10:45", "11:25"), ("Mon", "12:00", "12:35"), ("Mon", "13:00", "14:00"),
            ("Tue", "09:00", "10:00"),
        ]
        calendar = dataset["calendar"]
        for key in ("period_start_spacing_minutes", "single_period_elapsed_minutes", "teaching_period_ids"):
            del calendar[key]
        calendar["periods"] = [dict(id=f"{day}-{start}", weekday=day, start=start, end=end, verification="VERIFIED")
                               for day, start, end in periods]
        calendar["closures"] = [dict(weekday="Mon", start="10:45", end="11:25", hard=True, verification="VERIFIED")]
        meetings = (Meeting("O-LEC-A", 1, "Mon-09:00", "HALL-1"), Meeting("O-LAB-A", 1, "Mon-12:00", "LAB-X"),
                    Meeting("O-LEC-B", 1, "Tue-09:00", "HALL-1"))
        policies = fixture_document("policies.json")
        score = self.score(build_inputs_from_profile(dataset, policies), *meetings)
        self.assertEqual(score.penalties["gaps"].raw, 30)

        calendar["teaching_period_ids"] = [period["id"] for period in calendar["periods"] if period["id"] != "Mon-10:00"]
        score = self.score(build_inputs_from_profile(dataset, policies), *meetings)
        self.assertEqual(score.penalties["gaps"].raw, 0)

    def test_start_times_are_neutral_when_preferences_are_not_configured(self):
        inputs = build_inputs(*sample_records(OfferingSpec("A"), OfferingSpec("B")))
        early = self.score(inputs, Meeting("A", 1, "Mon-08:30", "R1"), Meeting("B", 1, "Mon-09:30", "R1"))
        late = self.score(inputs, Meeting("A", 1, "Mon-11:30", "R1"), Meeting("B", 1, "Mon-12:30", "R1"))
        self.assertEqual(early.penalties, late.penalties)
        self.assertEqual(late.penalties["gaps"].bound, 3 * 55)
        self.assertEqual(late.penalties["preferred_hours"].bound, 0)

    def test_consecutive_counts_lab_periods_and_resets_at_scheduled_breaks(self):
        dataset, settings = sample_records(OfferingSpec("LAB", kind="LAB", lengths=(3,)), OfferingSpec("A"), OfferingSpec("B"))
        meetings = (Meeting("LAB", 1, "Mon-08:30", "L1"), Meeting("A", 1, "Mon-11:30", "R1"),
                    Meeting("B", 1, "Mon-12:30", "R1"))
        continuous = self.score(build_inputs(dataset, settings), *meetings)
        self.assertEqual(continuous.penalties["consecutive_periods"].raw, 2)
        settings["calendar"]["closed_windows"] = [dict(weekday="Mon", start="11:25", end="11:30")]
        separated = self.score(build_inputs(dataset, settings), *meetings)
        self.assertEqual(separated.penalties["consecutive_periods"].raw, 0)
        self.assertEqual(separated.penalties["gaps"].raw, 0)

    def test_attendance_penalizes_extra_days_and_single_short_trips(self):
        inputs = build_inputs(*sample_records(OfferingSpec("A", lengths=(2,)), OfferingSpec("B"),
                              OfferingSpec("C", lengths=(2,)), extra_starts=tuple(
                                  (day, hour, 30) for day in ("Tue", "Wed") for hour in range(8, 13))))
        a = Meeting("A", 1, "Mon-08:30", "R1")
        c = Meeting("C", 1, "Tue-08:30", "R1")
        compact = self.score(inputs, a, Meeting("B", 1, "Mon-10:30", "R1"), c)
        isolated = self.score(inputs, a, Meeting("B", 1, "Wed-08:30", "R1"), c)
        self.assertEqual(compact.penalties["attendance_days"].raw, 1)
        self.assertEqual(isolated.penalties["attendance_days"].raw, 2.25)

    def test_one_class_days_count_whole_blocks_and_outweigh_a_soft_late_finish(self):
        inputs = build_inputs(*sample_records(
            OfferingSpec("LAB", kind="LAB", lengths=(3,)), OfferingSpec("A"),
            extra_starts=tuple(("Tue", hour, 30) for hour in range(15, 19)),
        ))
        # An enforced start-only policy must not make the default finish a hard limit.
        policy = student_convenience_policy({"student_convenience": {
            "preferred_earliest_start": "08:30", "enforce_time_window": True,
        }})
        evening_policy = replace(policy, earliest_start=17 * 60)
        self.assertIsNone(balanced_week_policy(evening_policy).latest_finish)
        inputs = replace(inputs, student_convenience=policy)
        separated = self.score(inputs, Meeting("LAB", 1, "Mon-08:30", "L1"), Meeting("A", 1, "Tue-15:30", "R1"),
                               fitness_model=BALANCED_WEEK_FITNESS_MODEL)
        paired = self.score(inputs, Meeting("LAB", 1, "Tue-15:30", "L1"), Meeting("A", 1, "Tue-18:30", "R1"),
                            fitness_model=BALANCED_WEEK_FITNESS_MODEL)
        self.assertEqual(separated.student_metrics["single_meeting_days"], 2)
        self.assertEqual(separated.student_metrics["late_minutes"], 0)
        self.assertEqual(paired.student_metrics["single_meeting_days"], 0)
        self.assertEqual(paired.student_metrics["late_minutes"], 175)
        self.assertLess(paired.soft, separated.soft)

    def test_balanced_week_prefers_compact_light_weeks_and_spreads_heavier_loads(self):
        for count, first_day, second_day in ((4, 4, 2), (8, 5, 4)):
            with self.subTest(meetings=count):
                inputs = build_inputs(*sample_records(
                    OfferingSpec("A", lengths=(1,) * count),
                    extra_starts=tuple(("Tue", hour, 30) for hour in range(8, 13)),
                ))

                def score_split(monday):
                    starts = [("Mon", hour) for hour in range(8, 8 + monday)]
                    starts += [("Tue", hour) for hour in range(8, 8 + count - monday)]
                    meetings = [Meeting("A", index, f"{day}-{hour:02d}:30", "R1")
                                for index, (day, hour) in enumerate(starts, 1)]
                    return self.score(inputs, *meetings, fitness_model=BALANCED_WEEK_FITNESS_MODEL)

                compact, spread = score_split(first_day), score_split(second_day)
                if count == 4:
                    self.assertLess(compact.soft, spread.soft)
                    self.assertEqual(spread.penalties["attendance_days"].raw, 1)
                else:
                    self.assertLess(spread.soft, compact.soft)
                    self.assertEqual(spread.penalties["attendance_days"].raw, 0)
                    self.assertEqual(spread.penalties["student_workload"].raw, 0)

    def test_solvers_can_open_a_second_day_for_a_heavy_section_without_leaving_a_lone_class(self):
        inputs = build_inputs(*sample_records(
            OfferingSpec("A", lengths=(1,) * 6),
            extra_starts=(("Mon", 13, 30), *[("Tue", hour, 30) for hour in range(8, 13)]),
        ))
        seed = tuple(Meeting("A", index, f"Mon-{hour:02d}:30", "R1") for index, hour in enumerate(range(8, 14), 1))
        solver = PreparedSolver(replace(inputs, published=seed))
        config = SearchConfig(fitness_model=BALANCED_WEEK_FITNESS_MODEL, candidate_budget=60, temperature=0.22)
        for algorithm in ("ga", "sa"):
            with self.subTest(algorithm=algorithm):
                result = solver.solve(algorithm, config)
                self.assertEqual((result.status, result.validation.hard_violation_count), ("COMPLETE", 0))
                self.assertEqual(result.initial_score.student_metrics["attendance_days"], 1)
                self.assertEqual(result.score.student_metrics["attendance_days"], 2)
                self.assertEqual(result.score.student_metrics["single_meeting_days"], 0)
                self.assertLess(result.score.penalties["student_workload"].raw, result.initial_score.penalties["student_workload"].raw)

    def test_workload_can_disfavor_a_packed_day_and_respects_soft_contact_limit(self):
        inputs = build_inputs(*sample_records(OfferingSpec("A", lengths=(2,)), OfferingSpec("B"),
                              OfferingSpec("C", lengths=(2,)), extra_starts=tuple(
                                  (day, hour, 30) for day in ("Tue", "Wed") for hour in range(8, 13))))
        a = Meeting("A", 1, "Mon-08:30", "R1")
        b = Meeting("B", 1, "Mon-10:30", "R1")
        spread = (a, b, Meeting("C", 1, "Tue-08:30", "R1"))
        packed = (a, b, Meeting("C", 1, "Mon-11:30", "R1"))
        self.assertLess(self.score(inputs, *spread).penalties["student_workload"].raw,
                        self.score(inputs, *packed).penalties["student_workload"].raw)
        policy = student_convenience_policy({"student_convenience": {"preferred_max_daily_contact_minutes": 120}})
        limited = replace(inputs, student_convenience=policy)
        # Only two active days: 165 and 110 minutes. The free day isn't an imbalance.
        self.assertEqual(self.score(limited, *spread).penalties["student_workload"].raw, 27.5 + 45)
        self.assertEqual(self.score(limited, *packed).penalties["student_workload"].raw, 155)

    def test_policy_window_is_soft_until_explicitly_enforced(self):
        dataset = fixture_document("dataset.json")
        dataset["offerings"][0]["sessions"] = [1]
        policies = fixture_document("policies.json")
        policy = {"preferred_earliest_start": "09:30", "preferred_latest_finish": "14:00"}
        policies["student_convenience"] = policy
        meetings = (Meeting("O-LEC-A", 1, "Mon-09:00", "HALL-1"), Meeting("O-LAB-A", 1, "Tue-10:40", "LAB-X"),
                    Meeting("O-LEC-B", 1, "Tue-13:00", "HALL-1"))
        inputs = build_inputs_from_profile(dataset, policies)
        self.assertEqual(self.score(inputs, *meetings).penalties["preferred_hours"].raw, 60)
        policy["enforce_time_window"] = True
        validate_policies(policies)
        enforced = build_inputs_from_profile(dataset, policies)
        result = validate_timetable(enforced, meetings)
        self.assertEqual([issue.code for issue in result.hard_violations], ["STUDENT_TIME_WINDOW"] * 2)
        solver = PreparedSolver(enforced)
        for algorithm in ("ga", "sa"):
            with self.subTest(algorithm=algorithm):
                result = solver.solve(algorithm, SearchConfig(candidate_budget=8, generation_mode="scratch"))
                self.assertEqual(result.status, "COMPLETE")
                self.assertFalse(result.validation.hard_violations)
                self.assertEqual(result.score.penalties["preferred_hours"].raw, 0)

    def test_profile_policy_validation_and_legacy_weight_names(self):
        weights = resolve_soft_weights({"consecutive_lectures": 2, "late_lectures": 3}, {"consecutive_periods": 4})
        self.assertEqual((weights["consecutive_periods"], weights["preferred_hours"]), (4, 3))
        self.assertNotIn("late_lectures", weights)
        policies = fixture_document("policies.json")
        for config in ({"preferred_earliest_start": "08:70"}, {"preferred_max_daily_contact_minutes": False},
                       {"enforce_time_window": True}, {"preferred_earliest_start": "10:00", "preferred_latest_finish": "09:00"}):
            with self.subTest(config=config), self.assertRaises(SchemaError):
                validate_policies({**policies, "student_convenience": config})

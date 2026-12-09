"""Feasibility, repeatability and objective checks for both metaheuristics."""

from collections import Counter
from dataclasses import replace
from pathlib import Path
import unittest
from unittest.mock import patch

from backend.scheduler.constraints import validate_timetable
from backend.scheduler.initial_timetable import construct_initial_timetable
from backend.scheduler.inputs import Assignment, Meeting, TimeWindow, build_inputs, build_inputs_from_profile, load_inputs
from backend.scheduler.objective import Objective
from backend.scheduler.optimizer import PreparedSolver, SearchConfig
from backend.scheduler.schema import DEFAULT_SOFT_WEIGHTS
from backend.scheduler.search import PlacementSpace
from tests._legacy_inputs import requires_legacy_inputs
from tests.test_constraints import OfferingSpec, sample_records
from tests.test_phase4 import mixed_profile
from tests.test_profiles import fixture_document


def placements(meetings):
    return {meeting.block_id: (meeting.start_slot_id, meeting.room_code) for meeting in meetings}


class OptimizationTests(unittest.TestCase):
    def test_scores_match_known_penalties(self):
        dataset, settings = sample_records(
            OfferingSpec("A", lengths=(1, 1)), OfferingSpec("B"), OfferingSpec("C"), OfferingSpec("D"),
            extra_starts=(("Tue", 8, 30),),
        )
        settings["teacher_profiles"][0]["preferences"] = {"avoid_slot_ids": ["Mon-09:30"]}
        inputs = build_inputs(dataset, settings)
        space = PlacementSpace(inputs)
        meetings = tuple(
            Meeting(block.offering.id, block.index, f"Mon-{hour:02d}:30", ("R1", "R2")[hour % 2])
            for block, hour in zip(space.blocks, range(8, 13))
        )
        self.assertFalse(validate_timetable(inputs, meetings).hard_violations)
        score = Objective(space, {}).assess(space.encode(meetings))
        self.assertEqual({name: value.raw for name, value in score.penalties.items()}, {
            "gaps": 0, "consecutive_periods": 2, "attendance_days": 0,
            "student_workload": 275, "preferred_hours": 0, "teacher_preferences": 1,
            "spread": 1, "teacher_workload": 2.5, "room_changes": 4,
        })
        self.assertEqual((score.preference_teachers_known, score.teaching_teachers), (1, 1))
        self.assertAlmostEqual(score.soft, sum(value.weighted for value in score.penalties.values()))

    def test_seeded_algorithms_improve_a_known_preference_and_reproduce(self):
        dataset = fixture_document("dataset.json")
        dataset["teachers"][0]["preferences"] = {"avoid_period_ids": ["Mon-09:00", "Mon-10:40", "Mon-13:00"]}
        solver = PreparedSolver(build_inputs_from_profile(dataset, fixture_document("policies.json")))
        weights = {name: 100 if name == "teacher_preferences" else 0 for name in DEFAULT_SOFT_WEIGHTS}
        config = SearchConfig(seed=17, iterations=65, population_size=8, temperature=0.12, weights=weights)
        for algorithm in ("ga", "sa"):
            with self.subTest(algorithm=algorithm):
                first, second = (solver.solve(algorithm, config) for _ in range(2))
                self.assertEqual(first.status, "COMPLETE")
                self.assertFalse(first.validation.hard_violations)
                self.assertEqual(len({meeting.block_id for meeting in first.meetings}), 3)
                self.assertEqual(first.meetings, second.meetings)
                self.assertEqual(first.score, second.score)
                self.assertEqual(first.progress, second.progress)
                self.assertEqual(first.score.soft, 0)
                self.assertLess(first.score.soft, first.initial_score.soft)
                self.assertTrue(all(left.objective >= right.objective for left, right in zip(first.progress, first.progress[1:])))

    def test_mixed_multi_resource_blocks_are_never_moved_through_a_lock(self):
        dataset = mixed_profile()
        lock = Assignment(TimeWindow("Tue", 540, 680), "LECT-A", "HALL-1", ("LECT-A", "LECT-B"))
        inputs = build_inputs_from_profile(dataset, fixture_document("policies.json"), locks={"O-LEC-A/1": lock})
        solver = PreparedSolver(inputs)
        for algorithm in ("ga", "sa"):
            with self.subTest(algorithm=algorithm):
                result = solver.solve(algorithm, SearchConfig(iterations=12, population_size=5))
                self.assertFalse(result.validation.hard_violations)
                meeting = next(meeting for meeting in result.meetings if meeting.block_id == "O-LEC-A/1")
                self.assertEqual((meeting.start_slot_id, meeting.room_code), ("Tue-09:00", "HALL-1"))
                self.assertEqual(meeting.teacher_label_ids, lock.teacher_label_ids)

    def test_repair_keeps_times_when_a_room_change_suffices(self):
        dataset = fixture_document("dataset.json")
        policies = fixture_document("policies.json")
        original = construct_initial_timetable(build_inputs_from_profile(dataset, policies)).meetings
        dataset["rooms"].append({**dataset["rooms"][0], "code": "HALL-2"})
        inputs = build_inputs_from_profile(dataset, policies)
        hall = inputs.rooms["HALL-1"]
        closure = replace(hall.availability, unavailable_slot_ids=frozenset({"Mon-09:00"}))
        rerun = replace(inputs, published=original, rooms={**inputs.rooms, "HALL-1": replace(hall, availability=closure)})
        prepared = PreparedSolver(rerun)
        for algorithm in ("ga", "sa"):
            with self.subTest(algorithm=algorithm):
                result = prepared.solve(algorithm, SearchConfig(iterations=20, repair=True))
                self.assertEqual(result.status, "COMPLETE")
                self.assertEqual(result.changes.optional_time_changes, 0)
                self.assertEqual(result.changes.optional_room_changes, 1)
                self.assertEqual(result.score.optional_room_changes, result.changes.optional_room_changes)
                self.assertLessEqual(result.score.objective, result.initial_score.objective)
                self.assertEqual(result.initialization.source, "repaired_reference")
                self.assertEqual(result.changes.comparison.time_changes, 0)
                self.assertEqual(result.changes.comparison.room_changes, 1)

    def test_empty_domain_and_empty_timetable_have_distinct_results(self):
        dataset = fixture_document("dataset.json")
        dataset["rooms"][0]["capacity"] = 0
        inputs = build_inputs_from_profile(dataset, fixture_document("policies.json"))
        impossible = PreparedSolver(inputs)
        empty = PreparedSolver(replace(inputs, blocks={}, published=()))
        for algorithm in ("ga", "sa"):
            with self.subTest(algorithm=algorithm):
                failure = impossible.solve(algorithm)
                self.assertEqual(failure.status, "FAILED")
                self.assertFalse(failure.meetings)
                self.assertIsNone(failure.score)
                self.assertIn("ROOM_OVER_CAPACITY", failure.failures[0].reason_codes)
                result = empty.solve(algorithm)
                self.assertEqual(result.status, "COMPLETE")
                self.assertEqual(result.score.soft, 0)

    def test_bounded_construction_finds_a_seed_when_greedy_order_fails(self):
        dataset, settings = sample_records(OfferingSpec("A"), OfferingSpec("B", teacher="T2"))
        availability = settings["teacher_profiles"][1]["availability"]
        availability["unavailable_slot_ids"] = [f"Mon-{hour:02d}:30" for hour in range(9, 13)]
        solver = PreparedSolver(build_inputs(dataset, settings))
        self.assertEqual(solver.initial.status, "FAILED")
        for algorithm in ("ga", "sa"):
            with self.subTest(algorithm=algorithm):
                result = solver.solve(algorithm, SearchConfig(iterations=5, seed=42))
                self.assertEqual(result.status, "COMPLETE")
                self.assertIsNone(result.initial_score)
                self.assertFalse(result.validation.hard_violations)
                start = next(meeting.start_slot_id for meeting in result.meetings if meeting.offering_id == "B")
                self.assertEqual(start, "Mon-08:30")

    def test_invalid_search_parameters_are_rejected(self):
        for settings in (
            {"population_size": 1}, {"cooling_rate": 1}, {"seed": -1}, {"weights": {"gaps": -2}},
            {"generation_mode": "unknown"}, {"repair": True, "generation_mode": "scratch"},
            {"iterations": 2, "candidate_budget": 3},
        ):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                SearchConfig(**settings)

    def test_scratch_results_are_independent_of_published_days_times_and_rooms(self):
        dataset = fixture_document("dataset.json")
        dataset["rooms"].extend((
            {**dataset["rooms"][0], "code": "HALL-2"}, {**dataset["rooms"][2], "code": "LAB-Y"},
        ))
        inputs = build_inputs_from_profile(dataset, fixture_document("policies.json"))
        original = (
            Meeting("O-LEC-A", 1, "Mon-09:00", "HALL-1"),
            Meeting("O-LAB-A", 1, "Tue-10:40", "LAB-X"),
            Meeting("O-LEC-B", 1, "Mon-13:00", "HALL-1"),
        )
        alternate = (
            Meeting("O-LEC-A", 1, "Thu-09:00", "HALL-2"),
            Meeting("O-LAB-A", 1, "Wed-09:00", "LAB-Y"),
            Meeting("O-LEC-B", 1, "Wed-10:40", "HALL-2"),
        )
        self.assertFalse(validate_timetable(inputs, original).hard_violations)
        self.assertFalse(validate_timetable(inputs, alternate).hard_violations)
        config = SearchConfig(generation_mode="scratch", candidate_budget=12, population_size=5, seed=23)
        with patch("backend.scheduler.optimizer.construct_initial_timetable", side_effect=AssertionError("Reference used")):
            for algorithm in ("ga", "sa"):
                with self.subTest(algorithm=algorithm):
                    results = [PreparedSolver(replace(inputs, published=baseline)).solve(algorithm, config)
                               for baseline in ((), original, alternate)]
                    for result in results:
                        self.assertEqual(result.status, "COMPLETE")
                        self.assertEqual(result.initialization.source, "constructed")
                        self.assertEqual(result.initialization, results[0].initialization)
                        self.assertEqual(result.meetings, results[0].meetings)
                        self.assertEqual(result.score, results[0].score)
                        self.assertEqual(result.score.objective, result.score.soft)
                        self.assertEqual(result.progress, results[0].progress)
                    self.assertIsNone(results[0].changes.comparison)
                    self.assertEqual(results[1].changes.comparison.compared_meetings, 3)
                    self.assertNotEqual(results[1].changes.comparison, results[2].changes.comparison)

    def test_scratch_ga_builds_independent_seeds_and_shares_the_first_seed_with_sa(self):
        inputs = build_inputs_from_profile(fixture_document("dataset.json"), fixture_document("policies.json"))
        solver = PreparedSolver(inputs)
        config = SearchConfig(generation_mode="scratch", candidate_budget=7, population_size=4, seed=42)
        with patch.object(solver.space, "repair", wraps=solver.space.repair) as construct:
            ga = solver.solve("ga", config)
        sa = solver.solve("sa", config)
        self.assertGreaterEqual(construct.call_count, config.population_size)
        self.assertTrue(all(call.args[0] == (None,) * len(inputs.blocks)
                            for call in construct.call_args_list[:config.population_size]))
        self.assertGreater(ga.initialization.distinct_candidates, 1)
        self.assertEqual(ga.initialization.meetings, sa.initialization.meetings)
        self.assertEqual(ga.initial_score, sa.initial_score)
        for result in (ga, sa):
            self.assertEqual(result.proposals, config.candidate_budget)
            self.assertFalse(result.validation.hard_violations)
        self.assertEqual(SearchConfig().budget_for("ga"), SearchConfig().budget_for("sa"))
        population_only = solver.solve("ga", replace(config, candidate_budget=2))
        self.assertEqual(population_only.proposals, 2)
        self.assertEqual(population_only.progress[-1].objective, population_only.score.objective)

    def test_scratch_failure_never_uses_even_a_feasible_published_timetable(self):
        inputs = build_inputs_from_profile(fixture_document("dataset.json"), fixture_document("policies.json"))
        inputs = replace(inputs, published=construct_initial_timetable(inputs).meetings)
        solver = PreparedSolver(inputs)
        with patch.object(solver.space, "repair", return_value=None), patch(
            "backend.scheduler.optimizer.construct_initial_timetable", side_effect=AssertionError("Reference used"),
        ):
            for algorithm in ("ga", "sa"):
                with self.subTest(algorithm=algorithm):
                    failed = solver.solve(algorithm, SearchConfig(generation_mode="scratch"))
                    self.assertEqual(failed.status, "FAILED")
                    self.assertEqual(failed.initialization.source, "unavailable")
                    self.assertFalse(failed.meetings or failed.initialization.meetings)
                    self.assertIsNone(failed.score)
                    self.assertIn("NO_FEASIBLE_SCRATCH_SEED", failed.failures[0].reason_codes)
        self.assertEqual(solver.solve().status, "COMPLETE")

    @requires_legacy_inputs
    def test_bahria_initialization_and_coverage_in_both_modes(self):
        data = Path(__file__).resolve().parents[1] / "data"
        inputs = load_inputs(data / "fall-2026.real.json", data / "scheduling-assumptions.json")
        solver = PreparedSolver(inputs)
        original = placements(inputs.published)
        repaired = placements(solver.initial.meetings)
        self.assertEqual({key for key in original if original[key] != repaired[key]}, {"O-054/1", "O-080/1"})
        self.assertEqual(len(inputs.blocks), 132)
        for mode in ("reference", "scratch"):
            for algorithm in ("ga", "sa"):
                with self.subTest(mode=mode, algorithm=algorithm):
                    result = solver.solve(algorithm, SearchConfig(
                        generation_mode=mode, candidate_budget=7, population_size=3, seed=42,
                    ))
                    self.assertEqual(result.status, "COMPLETE")
                    self.assertEqual(result.config.generation_mode, mode)
                    self.assertEqual(Counter(meeting.block_id for meeting in result.meetings),
                                     Counter({block_id: 1 for block_id in inputs.blocks}))
                    self.assertEqual(validate_timetable(inputs, result.meetings).hard_violation_count, 0)
                    self.assertEqual(result.score.objective, result.score.soft)
                    seeded = placements(result.initialization.meetings)
                    if mode == "reference":
                        self.assertEqual(seeded, repaired)
                        self.assertEqual(result.initialization.source, "repaired_reference")
                    else:
                        self.assertEqual(result.initialization.source, "constructed")
                        self.assertLess(sum(original[key] == value for key, value in seeded.items()), 66)
                    comparison = result.changes.comparison
                    final = placements(result.meetings)
                    self.assertEqual(comparison.changed_meetings, sum(original[key] != final[key] for key in original))
                    self.assertEqual(comparison.room_changes, sum(original[key][1] != final[key][1] for key in original))
                    old_times = [inputs.calendar.slots[original[key][0]].time for key in original]
                    new_times = [inputs.calendar.slots[final[key][0]].time for key in original]
                    self.assertEqual(comparison.day_changes, sum(a.weekday != b.weekday for a, b in zip(old_times, new_times)))
                    self.assertEqual(comparison.time_changes, sum(a.start != b.start for a, b in zip(old_times, new_times)))
        self.assertEqual(placements(inputs.published), original)

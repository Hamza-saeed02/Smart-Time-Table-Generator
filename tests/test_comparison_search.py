"""Budget accounting and starting conditions for paired optimizer runs."""

from dataclasses import replace
import unittest
from unittest.mock import patch

from backend.scheduler.constraints import ValidationStatus, validate_timetable
from backend.scheduler.initial_timetable import construct_initial_timetable
from backend.scheduler.inputs import build_inputs_from_profile
from backend.scheduler.objective import FITNESS_MODEL, Objective
from backend.scheduler.optimizer import PreparedSolver, SearchConfig, _Search
from tests.test_profiles import fixture_document


class ComparisonSearchTests(unittest.TestCase):
    def setUp(self):
        inputs = build_inputs_from_profile(fixture_document("dataset.json"), fixture_document("policies.json"))
        self.published = construct_initial_timetable(inputs).meetings
        self.inputs = replace(inputs, published=self.published)

    def test_shared_candidate_and_objective_and_actual_evaluation_accounting(self):
        lab = next(meeting for meeting in self.published if meeting.offering_id == "O-LAB-A")
        inputs = replace(self.inputs, published=tuple(replace(m, room_code="HALL-1") if m == lab else m
                                                       for m in self.published))
        solver = PreparedSolver(inputs)
        for mode in ("reference", "scratch"):
            with self.subTest(mode=mode):
                starts = {}
                assessments = []
                original = Objective.assess

                def assess(objective, schedule):
                    assessments.append(schedule)
                    return original(objective, schedule)

                def observe(algorithm, optimize):
                    def run(search, seed):
                        starts[algorithm] = (seed, search.objective, search.evaluations)
                        return optimize(search, seed)
                    return run

                config = SearchConfig(seed=12, population_size=4, weights={"gaps": 19}, generation_mode=mode)
                with (patch.object(Objective, "assess", assess),
                      patch.object(_Search, "genetic", observe("ga", _Search.genetic)),
                      patch.object(_Search, "anneal", observe("sa", _Search.anneal))):
                    pair = solver.comparison_pair(config, config, 15)
                self.assertIs(starts["ga"][0], starts["sa"][0])
                self.assertIs(starts["ga"][1], starts["sa"][1])
                self.assertEqual(starts["ga"][2], starts["sa"][2])
                self.assertEqual(pair.seed_evaluations, 1)
                self.assertEqual(len(assessments), 29)  # One score shared by both methods.
                self.assertIs(pair.initial_score, starts["ga"][0].score)
                self.assertEqual(pair.initial_score.penalties["gaps"].weight, 19)
                self.assertEqual(len({pair.construction_seed, *(run.stream_seed for run in pair.runs)}), 3)
                for run in pair.runs:
                    self.assertEqual((run.evaluations, run.stop_reason), (15, "evaluation_budget"))
                    self.assertEqual(run.score.fitness_model, FITNESS_MODEL)
                    self.assertEqual(run.score.objective, run.score.soft)
                    self.assertEqual(run.validation.hard_violation_count, 0)
                    self.assertEqual([point.evaluations for point in run.convergence], list(range(1, 16)))
                    self.assertEqual(run.convergence[0].soft, pair.initial_score.soft)
                    self.assertEqual(run.convergence[-1].soft, run.score.soft)
                    self.assertEqual([p.soft for p in run.convergence], sorted((p.soft for p in run.convergence), reverse=True))
                if mode == "reference":
                    self.assertEqual(pair.seed.source, "repaired_reference")
                    self.assertNotEqual(pair.seed.meetings, inputs.published)
                    self.assertEqual(validate_timetable(inputs, pair.seed.meetings).hard_violation_count, 0)
                else:
                    self.assertEqual(pair.seed.source, "constructed")
                    self.assertGreater(next(run for run in pair.runs if run.algorithm == "ga").distinct_candidates, 1)

    def test_scratch_is_independent_of_the_published_placements(self):
        config = SearchConfig(seed=21, generation_mode="scratch", population_size=4)
        altered = tuple(replace(meeting, start_slot_id="Wed-09:00", room_code="TUT-1") for meeting in self.published)
        with patch("backend.scheduler.optimizer.construct_initial_timetable", side_effect=AssertionError("Reference used")):
            pairs = [PreparedSolver(replace(self.inputs, published=baseline)).comparison_pair(config, config, 8)
                     for baseline in ((), self.published, altered)]
        self.assertTrue(all(p.seed.meetings == pairs[0].seed.meetings for p in pairs))
        for pair in pairs[1:]:
            for run, original in zip(pair.runs, pairs[0].runs):
                self.assertEqual((run.meetings, run.score, run.convergence), (original.meetings, original.score, original.convergence))

    def test_seed_only_budget_and_bounded_stopping(self):
        solver = PreparedSolver(self.inputs)
        config = SearchConfig(generation_mode="scratch")
        pair = solver.comparison_pair(config, config, 1)
        for run in pair.runs:
            self.assertEqual((run.evaluations, run.proposals), (1, 0))
            self.assertEqual(run.meetings, pair.seed.meetings)
        with patch.object(solver.space, "neighbour", return_value=None):
            sa = next(run for run in solver.comparison_pair(config, config, 10).runs if run.algorithm == "sa")
            self.assertEqual((sa.evaluations, sa.proposals, sa.stop_reason), (1, 100, "proposal_limit"))

    def test_sensitivity_uses_the_same_start_and_budget_as_the_paired_control(self):
        solver = PreparedSolver(self.inputs)
        ga = SearchConfig(seed=4, generation_mode="scratch", population_size=4)
        sa = replace(ga, temperature=.22, cooling_rate=.97)
        baseline = solver.comparison_pair(ga, sa, 20)
        trials = [(name, ga, sa) for name in ("ga", "sa")]
        trials.extend(("ga", replace(ga, population_size=size), sa) for size in (2, 8))
        trials.append(("sa", ga, replace(sa, cooling_rate=.90)))
        controls = {run.algorithm: run for run in baseline.runs}
        for name, ga_config, sa_config in trials:
            with self.subTest(algorithm=name, ga=ga_config, sa=sa_config):
                trial = solver.comparison_pair(ga_config, sa_config, 20, algorithms=(name,))
                run, = trial.runs
                self.assertEqual((trial.seed.meetings, trial.initial_score), (baseline.seed.meetings, baseline.initial_score))
                self.assertEqual((run.algorithm, run.evaluations, run.stop_reason), (name, 20, "evaluation_budget"))
                self.assertEqual(run.stream_seed, controls[name].stream_seed)
                if (ga_config, sa_config) == (ga, sa):
                    self.assertEqual((run.score, run.meetings, run.convergence),
                                     (controls[name].score, controls[name].meetings, controls[name].convergence))

    def test_scratch_failure_does_not_call_reference(self):
        solver = PreparedSolver(self.inputs)
        config = SearchConfig(generation_mode="scratch")
        with (patch.object(solver.space, "repair", return_value=None),
              patch("backend.scheduler.optimizer.construct_initial_timetable", side_effect=AssertionError("Reference used"))):
            pair = solver.comparison_pair(config, config, 10)
        self.assertEqual(pair.failures[0].reason_codes, ("NO_FEASIBLE_SCRATCH_SEED",))
        self.assertIsNone(pair.initial_score)
        for run in pair.runs:
            self.assertEqual(run.validation.status, ValidationStatus.INVALID)
            self.assertEqual(run.stop_reason, "no_feasible_seed")
            self.assertIsNone(run.score)

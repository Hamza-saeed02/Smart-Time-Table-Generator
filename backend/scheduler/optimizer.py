"""Seeded genetic and simulated annealing searches over shared legal placements."""

from collections import Counter
from dataclasses import dataclass, field, replace
from functools import cached_property
from hashlib import sha256
from math import exp
from random import Random
from time import perf_counter

from .constraints import ValidationResult, ValidationStatus, validate_timetable
from .initial_timetable import GENERATION_MODES, ConstructionStatus, PlacementFailure, construct_initial_timetable
from .inputs import Meeting, SchedulingInputs
from .objective import BALANCED_WEEK_FITNESS_MODEL, FITNESS_MODEL, Objective, Score
from .rescheduling import ReschedulingChanges, compare_rescheduling
from .schema import validate_soft_weights
from .search import PlacementSpace, Schedule


ALGORITHMS = ("initial", "ga", "sa")
DEFAULT_CANDIDATE_BUDGET = 152
SEED_ATTEMPTS = 3
COMPARISON_PROPOSALS_PER_EVALUATION = 10


@dataclass(frozen=True)
class SearchConfig:
    seed: int = 42
    iterations: int | None = None
    population_size: int = 10
    mutation_rate: float = 0.45
    temperature: float = 1.0
    cooling_rate: float = 0.96
    repair: bool = False
    weights: dict[str, float] = field(default_factory=dict)
    generation_mode: str = "reference"
    candidate_budget: int | None = None
    fitness_model: str = FITNESS_MODEL

    def __post_init__(self):
        for name, minimum, maximum in (
            ("seed", 0, 2**32 - 1), ("population_size", 2, 60),
        ):
            value = getattr(self, name)
            if type(value) is not int or not minimum <= value <= maximum:
                raise ValueError(f"{name} must be an integer between {minimum} and {maximum}")
        for name in ("iterations", "candidate_budget"):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or not 0 <= value <= 5000):
                raise ValueError(f"{name} must be an integer between 0 and 5000")
        if self.iterations is not None and self.candidate_budget is not None:
            raise ValueError("Choose either candidate_budget or iterations.")
        for name, minimum, maximum in (
            ("mutation_rate", 0, 1), ("temperature", 0.000001, 1000000000),
        ):
            value = getattr(self, name)
            if type(value) not in (float, int) or not minimum <= value <= maximum:
                raise ValueError(f"{name} must be between {minimum} and {maximum}")
        if type(self.cooling_rate) not in (float, int) or not 0 < self.cooling_rate < 1:
            raise ValueError("cooling_rate must be strictly between 0 and 1")
        if type(self.repair) is not bool:
            raise ValueError("repair must be a boolean")
        if self.generation_mode not in GENERATION_MODES:
            raise ValueError("generation_mode must be 'reference' or 'scratch'")
        if self.repair and self.generation_mode == "scratch":
            raise ValueError("Repair needs a reference timetable and cannot generate from scratch.")
        if self.fitness_model not in (FITNESS_MODEL, BALANCED_WEEK_FITNESS_MODEL):
            raise ValueError("Unknown timetable fitness model.")
        validate_soft_weights(self.weights)

    def budget_for(self, algorithm):
        if algorithm == "initial":
            return 0
        if self.candidate_budget is not None:
            return self.candidate_budget
        if self.iterations is None:
            return DEFAULT_CANDIDATE_BUDGET
        if algorithm == "ga" and self.iterations:
            # Preserve explicit GA generation counts for the original CLI and benchmark.
            return (self.population_size - 1) * (self.iterations + 1)
        return self.iterations


@dataclass(frozen=True)
class Progress:
    step: int
    soft: float
    objective: float


@dataclass(frozen=True)
class Initialization:
    source: str
    meetings: tuple[Meeting, ...]
    population_size: int
    distinct_candidates: int


@dataclass(frozen=True)
class ScheduleResult:
    algorithm: str
    config: SearchConfig
    status: ConstructionStatus
    meetings: tuple[Meeting, ...]
    validation: ValidationResult
    score: Score | None
    initial_score: Score | None
    initial_hard_violations: int
    initial_runtime_seconds: float
    preparation_seconds: float
    search_seconds: float
    evaluations: int
    rejected: dict[str, int]
    progress: tuple[Progress, ...]
    changes: ReschedulingChanges | None
    failures: tuple[PlacementFailure, ...]
    required_meetings: int
    unresolved_offerings: int
    initialization: Initialization
    candidate_budget: int
    proposals: int
    runtime_seconds: float


@dataclass(frozen=True)
class _Candidate:
    schedule: Schedule
    score: Score


@dataclass(frozen=True)
class EvaluationPoint:
    evaluations: int
    soft: float | None


@dataclass(frozen=True)
class ComparisonRun:
    algorithm: str
    config: SearchConfig
    stream_seed: int
    meetings: tuple[Meeting, ...]
    score: Score | None
    validation: ValidationResult
    changes: ReschedulingChanges | None
    runtime_seconds: float
    evaluations: int
    proposals: int
    convergence: tuple[EvaluationPoint, ...]
    stop_reason: str
    rejected: dict[str, int]
    population_size: int
    distinct_candidates: int


@dataclass(frozen=True)
class ComparisonPair:
    seed: Initialization
    initial_score: Score | None
    seed_seconds: float
    seed_evaluations: int
    construction_seed: int
    failures: tuple[PlacementFailure, ...]
    runs: tuple[ComparisonRun, ...]


class _Search:
    def __init__(self, space, config, algorithm, published, *, evaluation_limit=None, stream_seed=None, objective=None):
        self.space = space
        self.config = config
        self.rng = Random(config.seed if stream_seed is None else stream_seed)
        self.objective = objective if objective is not None else Objective(
            space, config.weights, repair=config.repair, published=published, fitness_model=config.fitness_model,
        )
        self.evaluation_limit = evaluation_limit
        # An attempt limit also bounds runs where no new candidate can be evaluated.
        self.budget = (config.budget_for(algorithm) if evaluation_limit is None
                       else COMPARISON_PROPOSALS_PER_EVALUATION * evaluation_limit)
        self.proposals = 0
        self.population_size = 0
        self.distinct_candidates = 0
        self.evaluations = 0
        self.rejected = Counter()
        self.progress = []
        self.convergence = []
        self.best_evaluated = None

    def can_propose(self):
        return self.proposals < self.budget and (self.evaluation_limit is None or self.evaluations < self.evaluation_limit)

    def take_proposal(self):
        if not self.can_propose():
            return False
        self.proposals += 1
        return True

    def _trace(self, candidate):
        if self.evaluation_limit is not None:
            if candidate is not None and (self.best_evaluated is None or candidate.score.soft < self.best_evaluated):
                self.best_evaluated = candidate.score.soft
            self.convergence.append(EvaluationPoint(self.evaluations, self.best_evaluated))

    def assess(self, schedule):
        if schedule is None:
            self.rejected["NO_FEASIBLE_PROPOSAL"] += 1
            return None
        self.evaluations += 1
        validation = validate_timetable(self.space.inputs, (option.meeting for option in schedule))
        if validation.hard_violation_count:
            self.rejected.update(issue.code for issue in validation.hard_violations)
            self._trace(None)
            return None
        candidate = _Candidate(schedule, self.objective.assess(schedule))
        self._trace(candidate)
        return candidate

    def record(self, step, candidate):
        if self.evaluation_limit is None:
            self.progress.append(Progress(step, candidate.score.soft, candidate.score.objective))

    def seed(self, initial):
        if initial is not None:
            return initial
        if self.space.failures:
            return None
        for _ in range(SEED_ATTEMPTS):
            if self.evaluation_limit is not None and self.evaluations >= self.evaluation_limit:
                break
            candidate = self.assess(self.construct_candidate())
            if candidate is not None:
                return candidate
        return None

    def construct_candidate(self):
        return self.space.repair((None,) * len(self.space.blocks), self.rng)

    def neighbour(self, schedule):
        if (self.config.fitness_model == BALANCED_WEEK_FITNESS_MODEL
                and not self.config.repair and self.rng.random() < 0.75):
            guided = self.space.student_neighbour(schedule, self.rng, self.objective.student_cost,
                                                 self.objective.student_convenience.target_days)
            if guided is not None:
                return guided
        return self.space.neighbour(schedule, self.rng)

    def genetic(self, seed):
        config, rng = self.config, self.rng
        best = seed
        self.record(0, best)
        if not self.can_propose() or not self.space.movable:
            return best
        scratch = config.generation_mode == "scratch"
        population = [seed]
        seen = {_placement_key(seed)}
        for _ in range(min(config.population_size - 1, self.budget)):
            if not self.take_proposal():
                break
            if scratch:
                schedule = self.construct_candidate()
            elif config.repair:
                schedule = self.space.neighbour(seed.schedule, rng)
            else:
                schedule = self.space.variant(seed.schedule, rng)
            candidate = self.assess(schedule)
            if scratch and (candidate is None or _placement_key(candidate) in seen):
                continue
            candidate = candidate or seed
            population.append(candidate)
            seen.add(_placement_key(candidate))
        self.population_size = len(population)
        self.distinct_candidates = len(seen)
        offering_ids = tuple(block.offering.id for block in self.space.blocks)
        unique_offerings = tuple(dict.fromkeys(offering_ids))
        best = min(population, key=_cost)
        if not self.can_propose():
            self.record(1, best)
            return best

        generation = 0
        while self.can_propose():
            generation += 1
            offspring = [best]
            for _ in range(min(config.population_size - 1, self.budget - self.proposals)):
                if not self.take_proposal():
                    break
                left, right = (min(rng.choices(population, k=3), key=_cost) for _ in range(2))
                source = {offering: rng.randrange(2) for offering in unique_offerings}
                inherited = tuple(
                    (left.schedule, right.schedule)[source[offering]][index]
                    for index, offering in enumerate(offering_ids)
                )
                child = self.space.repair(inherited, rng) if inherited not in (left.schedule, right.schedule) else inherited
                if child is not None and rng.random() < config.mutation_rate:
                    child = self.neighbour(child) or child
                if child == left.schedule:
                    offspring.append(left)
                elif child == right.schedule:
                    offspring.append(right)
                else:
                    candidate = self.assess(child)
                    if candidate is not None:
                        offspring.append(candidate)
            population = offspring
            best = min(population, key=_cost)
            self.record(generation, best)
        return best

    def anneal(self, seed):
        config = self.config
        current = best = seed
        temperature = config.temperature
        self.record(0, best)
        if not self.space.movable:
            return best
        while self.take_proposal():
            candidate = self.assess(self.neighbour(current.schedule))
            if candidate is not None:
                increase = _cost(candidate) - _cost(current)
                if increase <= 0 or self.rng.random() < exp(-increase / temperature):
                    current = candidate
                    if _cost(current) < _cost(best):
                        best = current
            temperature = max(temperature * config.cooling_rate, 1e-12)
            self.record(self.proposals, best)
        return best


def _cost(candidate):
    return candidate.score.objective


def _placement_key(candidate):
    return tuple((option.meeting.start_slot_id, option.meeting.room_code) for option in candidate.schedule)


def _stream_seed(seed, stream):
    return int(sha256(f"{seed}:{stream}".encode()).hexdigest()[:16], 16)


class PreparedSolver:
    """Prepare once for comparable runs on the same inputs and hard constraints."""

    def __init__(self, inputs: SchedulingInputs):
        started = perf_counter()
        self.inputs = inputs
        # Legal placement domains depend only on constraints, not on the imported schedule.
        self.space = PlacementSpace(replace(inputs, published=()))
        self.preparation_seconds = perf_counter() - started

    @cached_property
    def initial(self):
        return construct_initial_timetable(self.inputs)

    def _completed(self, best):
        meetings = tuple(option.meeting for option in best.schedule)
        validation = validate_timetable(self.inputs, meetings)
        if validation.status is ValidationStatus.INVALID:
            raise RuntimeError("The selected candidate failed final validation")
        return meetings, validation, compare_rescheduling(self.inputs, meetings)

    def comparison_pair(self, ga, sa, evaluation_budget, *, algorithms=("ga", "sa")):
        """Run both solvers, or the one solver whose parameter a study varies."""
        matched = (ga.seed, ga.generation_mode, ga.weights, ga.fitness_model) == (
            sa.seed, sa.generation_mode, sa.weights, sa.fitness_model,
        )
        if not matched or ga.repair or sa.repair:
            raise ValueError("A comparison needs matching seeds, starting methods, weights and fitness models, without Repair.")
        if type(evaluation_budget) is not int or not 1 <= evaluation_budget <= 5000:
            raise ValueError("Evaluation budget must be between 1 and 5000.")
        if algorithms not in (("ga", "sa"), ("ga",), ("sa",)):
            raise ValueError("Choose GA, SA, or both for a comparison.")
        scratch = ga.generation_mode == "scratch"
        if not scratch and not self.inputs.published:
            raise ValueError("Reference comparison requires a published timetable.")
        started = perf_counter()
        published = () if scratch else self.inputs.published
        construction_seed = _stream_seed(ga.seed, "construction")
        shared = _Search(self.space, ga, "initial", published,
                         evaluation_limit=evaluation_budget, stream_seed=construction_seed)
        constructor = None if scratch or self.space.failures else self.initial
        if scratch:
            seed = shared.seed(None)
        elif constructor is not None and constructor.status is ConstructionStatus.COMPLETE:
            seed = shared.assess(self.space.encode(constructor.meetings))
        else:
            seed = None
        if seed is None:
            failure_validation = constructor.validation if constructor else validate_timetable(self.space.inputs, ())
            failures = tuple(self.space.failures) or (constructor.failures if constructor is not None else (
                PlacementFailure("", None, ("NO_FEASIBLE_SCRATCH_SEED",),
                                 f"No feasible scratch seed in {SEED_ATTEMPTS} bounded attempts."),
            ))
            initialization = Initialization("unavailable", (), 0, 0)
        else:
            failures = ()
            initialization = Initialization(
                "constructed" if scratch else "repaired_reference",
                tuple(option.meeting for option in seed.schedule), 1, 1,
            )
        seed_seconds = perf_counter() - started
        runs = []
        variants = [(name, config) for name, config in (("ga", ga), ("sa", sa)) if name in algorithms]
        # Alternate the first algorithm to balance process warm-up effects.
        order = variants if ga.seed % 2 else reversed(variants)
        for algorithm, config in order:
            start = perf_counter()
            stream_seed = _stream_seed(ga.seed, algorithm)
            search = _Search(self.space, config, algorithm, published, objective=shared.objective,
                             evaluation_limit=evaluation_budget, stream_seed=stream_seed)
            search.evaluations = shared.evaluations
            search.convergence = list(shared.convergence)
            search.best_evaluated = shared.best_evaluated
            search.rejected = shared.rejected.copy()
            if seed is None:
                best, meetings, validation, changes = None, (), failure_validation, None
                stop = "no_feasible_seed"
            else:
                search.population_size = search.distinct_candidates = 1
                best = search.genetic(seed) if algorithm == "ga" else search.anneal(seed)
                meetings, validation, changes = self._completed(best)
                if search.evaluations >= evaluation_budget:
                    stop = "evaluation_budget"
                elif not self.space.movable:
                    stop = "no_movable_placement"
                else:
                    stop = "proposal_limit"
            runs.append(ComparisonRun(
                algorithm, config, stream_seed, meetings, best.score if best else None, validation, changes,
                perf_counter() - start, search.evaluations, search.proposals, tuple(search.convergence), stop,
                dict(sorted(search.rejected.items())), search.population_size, search.distinct_candidates,
            ))
        return ComparisonPair(initialization, seed.score if seed else None, seed_seconds, shared.evaluations,
                              construction_seed, failures, tuple(runs))

    def solve(self, algorithm="initial", config=None):
        if algorithm not in ALGORITHMS:
            raise ValueError(f"Unknown scheduling algorithm {algorithm!r}")
        config = SearchConfig() if config is None else config
        scratch = config.generation_mode == "scratch"
        constructor = None if scratch else self.initial
        preparation_seconds = self.preparation_seconds + (constructor.runtime_seconds if constructor else 0)
        initial_hard = constructor.validation.hard_violation_count if constructor else 0
        started = perf_counter()
        search = _Search(self.space, config, algorithm, () if scratch else self.inputs.published)
        if scratch:
            seed_started = perf_counter()
            initial = seed = search.seed(None)
            initial_runtime = perf_counter() - seed_started
            source = "constructed"
        else:
            initial = None
            if constructor.status is ConstructionStatus.COMPLETE:
                initial = search.assess(self.space.encode(constructor.meetings))
            seed = initial if algorithm == "initial" else search.seed(initial)
            initial_runtime = constructor.runtime_seconds
            source = "repaired_reference" if initial is not None and self.inputs.published else "constructed"

        best = seed
        if seed is not None:
            search.population_size = search.distinct_candidates = 1
            if algorithm == "ga":
                best = search.genetic(seed)
            elif algorithm == "sa":
                best = search.anneal(seed)
            else:
                search.record(0, seed)

        if best is None:
            meetings = ()
            validation = validate_timetable(self.space.inputs, ()) if scratch else constructor.validation
            changes = None
            failures = tuple(self.space.failures)
            if scratch:
                initial_hard = validation.hard_violation_count
            if not failures:
                if scratch:
                    failures = (PlacementFailure(
                        "", None, ("NO_FEASIBLE_SCRATCH_SEED",),
                        f"No feasible timetable found from scratch after {SEED_ATTEMPTS} bounded attempts.",
                    ),)
                else:
                    failures = constructor.failures
        else:
            meetings, validation, changes = self._completed(best)
            failures = ()
        initialization = Initialization(
            source if seed is not None else "unavailable",
            tuple(option.meeting for option in seed.schedule) if seed is not None else (),
            search.population_size, search.distinct_candidates,
        )
        search_seconds = perf_counter() - started
        return ScheduleResult(
            algorithm, config, ConstructionStatus.COMPLETE if best is not None else ConstructionStatus.FAILED,
            meetings, validation, best.score if best is not None else None, initial.score if initial is not None else None,
            initial_hard, initial_runtime, preparation_seconds,
            search_seconds, search.evaluations, dict(sorted(search.rejected.items())), tuple(search.progress),
            changes, failures, len(self.inputs.blocks), len(self.inputs.unresolved_projects),
            initialization, search.budget, search.proposals, preparation_seconds + search_seconds,
        )

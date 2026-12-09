"""Run and reopen paired experiments without activating or editing a profile."""

from collections import Counter
from dataclasses import asdict, dataclass, replace
import logging
from threading import Lock, Thread

from backend.application import _programme_inputs, _schedule_rows
from backend.comparison_analysis import (
    OBJECTIVES, STUDENT_METRICS, STUDENT_OBJECTIVES, best_seeds, chart_specs, data_warnings, summarize, summary_rows,
)
from backend.profiles import ProfileError
from backend.profiles.experiments import ExperimentStore
from backend.profiles.store import REVISIONS_DIR, _checksum, _encode, _read_json, utc_now
from backend.scheduler.objective import FITNESS_MODEL
from backend.scheduler.optimizer import COMPARISON_PROPOSALS_PER_EVALUATION, SEED_ATTEMPTS, PreparedSolver, SearchConfig
from backend.scheduler.schema import resolve_soft_weights


@dataclass(frozen=True)
class ExperimentConfig:
    profile_id: str
    starting_method: str = "reference"
    seed_count: int = 10
    evaluation_budget: int = 153
    first_seed: int = 1
    programme: str | None = None
    ga_population: int = 9
    ga_mutation_rate: float = 0.45
    sa_temperature: float = 0.22
    sa_cooling_rate: float = 0.97

    def __post_init__(self):
        if type(self.seed_count) is not int or not 10 <= self.seed_count <= 100:
            raise ValueError("Compare 10 to 100 paired seeds.")
        if type(self.evaluation_budget) is not int or not 1 <= self.evaluation_budget <= 5000:
            raise ValueError("Candidate-evaluation budget must be between 1 and 5000.")
        if type(self.first_seed) is not int or not 0 <= self.first_seed <= 2**32 - self.seed_count:
            raise ValueError("The requested seed range must fit in unsigned 32-bit integers.")
        if self.programme is not None and (not isinstance(self.programme, str) or not self.programme):
            raise ValueError("Provide a programme ID or use the full term.")
        self.search_configs(self.first_seed)

    def search_configs(self, seed, weights=None):
        shared = dict(seed=seed, generation_mode=self.starting_method, weights=weights if weights is not None else {})
        return (
            SearchConfig(**shared, population_size=self.ga_population, mutation_rate=self.ga_mutation_rate),
            SearchConfig(**shared, temperature=self.sa_temperature, cooling_rate=self.sa_cooling_rate),
        )


def _constraints(inputs):
    return {
        "model": "published-occupancy-v1",
        "weekly_template": inputs.calendar.week_of is None,
        "complete_coverage": True,
        "clashes": ["teacher", "room", "section", "exclusive resource"],
        "fixed_teacher_assignments": True,
        "approved_substitutions": len(inputs.approved_substitutions),
        "teacher_availability": "Explicit unavailable periods and intervals are enforced.",
        "room_capacity": "Known room capacities and enrollments are enforced.",
        "room_types": {key: sorted(value) for key, value in inputs.allowed_room_types_by_kind.items()},
        "room_matrix": inputs.room_slot_availability is not None,
        "room_matrix_rule": "Only verified independent availability is used; unknown coverage only warns.",
        "fixed_external_bookings": len(inputs.fixed_bookings),
        "teaching_periods": len(inputs.calendar.slots),
        "student_hours": asdict(inputs.student_convenience),
        "calendar_closures": [asdict(window) for window in inputs.calendar.closures],
        "locked_meetings": len(inputs.locks),
    }


class ComparisonLab:
    def __init__(self, app):
        self.app = app
        self.store = ExperimentStore(app.profiles)
        self.lock = Lock()
        self.active = None

    def start(self, body):
        settings = dict(body)
        expected_revision = settings.pop("expected_profile_revision", None)
        config = ExperimentConfig(**settings)
        profile = self.app.profiles.load(config.profile_id)
        if expected_revision is not None and expected_revision != profile.revision:
            raise ProfileError("The selected profile revision changed. Reload the app to see the current revision.")
        record, inputs = self._prepare(config, profile)
        with self.lock:
            record = self._create(record)
            started = self.active
            try:
                Thread(target=self._run, args=(record, profile, inputs, config), daemon=True).start()
            except RuntimeError as error:
                self.active = None
                self.store.checkpoint({**record, "status": "failed", "error": str(error), "completed_at": utc_now()})
                raise ProfileError("The comparison worker failed to start.") from error
        return started

    def run_study(self, config, profile, study, *, dataset=None, dataset_file=None):
        """Run a documented study synchronously and retain it in Experiment History."""
        if dataset is not None:
            profile = replace(profile, dataset=dataset)
        record, inputs = self._prepare(config, profile)
        record["study"] = study
        if dataset is not None:
            record["dataset"]["source_sha256"] = record["dataset"]["sha256"]
            record["dataset"].update(file=dataset_file, sha256=_checksum(_encode(dataset)))
        offerings = {block.offering.id for block in inputs.blocks.values()}
        timed = [row for row in profile.dataset["offerings"] if row["id"] in offerings]
        record["dataset"].update(
            courses=len(profile.dataset["courses"]), scheduled_courses=len({row["course_id"] for row in timed}),
            offerings=len(profile.dataset["offerings"]), scheduled_offerings=len(offerings),
            teacher_roster=len(inputs.teachers), group_roster=len(inputs.attendance_groups), resources=len(inputs.resources),
            room_types=dict(sorted(Counter(row["kind"] for row in profile.dataset["rooms"]).items())),
            meeting_types=dict(sorted(Counter(block.offering.kind for block in inputs.blocks.values()).items())),
            synthetic_meetings=sum(len(row["sessions"]) for row in timed if row.get("provenance") == "SYNTHETIC"),
        )
        record["assumptions"].extend(study["notes"])
        with self.lock:
            record = self._create(record)
        self._run(record, profile, inputs, config)
        return self.record(record["id"])

    def _create(self, record):
        if self.active is not None:
            raise ProfileError("A comparison is already running; open it from Experiment History.")
        record = self.store.create(record)
        self.active = self._summary(record)
        return record

    def _prepare(self, config, profile):
        inputs = profile.scheduling_inputs()
        if config.programme:
            if config.programme not in profile.programmes:
                raise ProfileError("Choose a programme in this profile.")
        inputs = _programme_inputs(inputs, profile.dataset, config.programme)
        if not inputs.blocks:
            raise ProfileError("The selected scope has no required meetings to compare.")
        if config.starting_method == "reference" and not inputs.published:
            raise ProfileError("This scope has no published timetable. Choose Scratch.")
        weights = resolve_soft_weights(inputs.soft_weights)
        groups = {group for block in inputs.blocks.values() for group in block.offering.group_ids}
        teachers = {teacher for block in inputs.blocks.values() for teacher in inputs.teachers_for(block.offering)}
        record = dict(
            created_at=utc_now(), status="running", config=asdict(config),
            profile_id=profile.profile_id, profile_revision=profile.revision,
            institution=profile.institution, term=profile.term,
            dataset=dict(schema=profile.dataset["schema_version"], revision=profile.revision,
                         file=profile.profile["files"]["dataset"], sha256=profile.profile["checksums"]["dataset"],
                         policies_sha256=profile.profile["checksums"]["policies"], meetings=len(inputs.blocks),
                         unresolved_offerings=len(inputs.unresolved_projects), published_meetings=len(inputs.published),
                         rooms=len(inputs.rooms), teachers=len(teachers), sections=len(groups),
                         teacher_preferences_known=sum(inputs.teacher_preferences.get(teacher) is not None for teacher in teachers),
                         source=profile.dataset.get("provenance"),
                         room_matrix_source=(profile.dataset.get("room_availability_matrix") or {}).get("source")),
            constraints=_constraints(inputs), fitness_model=FITNESS_MODEL, weights=weights,
            methodology=dict(version="paired-evaluations-v1", proposal_limit=COMPARISON_PROPOSALS_PER_EVALUATION * config.evaluation_budget,
                             scratch_seed_attempts=SEED_ATTEMPTS, stream_derivation="first 64 bits of SHA-256(seed:stream)"),
            objectives={key: dict(label=label, meaning=meaning, student=key in STUDENT_OBJECTIVES)
                        for key, (label, meaning) in OBJECTIVES.items() if key in weights},
            student_metric_definitions={key: dict(label=label, unit=unit) for key, (label, unit) in STUDENT_METRICS.items()},
            seeds=list(range(config.first_seed, config.first_seed + config.seed_count)), pairs=[],
            assumptions=[
                "This weekly-template experiment excludes date-specific closures.",
                "Programme-only scope checks confirmed external bookings and warns about unconfirmed or missing coverage." if config.programme
                else "The term-wide scope checks shared resources across all included timed requirements.",
            ],
        )
        record["analysis"] = summarize(record)
        return record, inputs

    def _run(self, record, profile, inputs, config):
        try:
            solver = PreparedSolver(inputs)
            record["preparation_seconds"] = solver.preparation_seconds
            record["lab_capacity"] = solver.space.lab_capacity
            algorithms = tuple(record.get("study", {}).get("algorithms", ("ga", "sa")))
            for seed in record["seeds"]:
                settings = {"algorithms": algorithms} if algorithms != ("ga", "sa") else {}
                pair = solver.comparison_pair(*config.search_configs(seed, record["weights"]),
                                              config.evaluation_budget, **settings)
                fingerprint = _checksum(_encode([asdict(meeting) for meeting in pair.seed.meetings])) if pair.initial_score is not None else None
                runs = []
                for run in pair.runs:
                    feasible = run.score is not None and run.validation.hard_violation_count == 0
                    timetable = dict(meetings=[asdict(m) for m in run.meetings], rows=_schedule_rows(profile, inputs, run.meetings),
                                     changes=asdict(run.changes) if run.changes else None) if feasible else None
                    runs.append(dict(
                        algorithm=run.algorithm, config=asdict(run.config), stream_seed=str(run.stream_seed),
                        feasible=feasible, final_score=asdict(run.score) if feasible else None,
                        validation=asdict(run.validation), runtime_seconds=run.runtime_seconds,
                        evaluations=run.evaluations, proposals=run.proposals, stop_reason=run.stop_reason,
                        convergence=[asdict(point) for point in run.convergence], rejected=run.rejected,
                        population_size=run.population_size, distinct_candidates=run.distinct_candidates,
                        initial_fingerprint=fingerprint, timetable=timetable,
                    ))
                entry = dict(
                    seed=seed, initial_score=asdict(pair.initial_score) if pair.initial_score else None,
                    source=pair.seed.source, initial_fingerprint=fingerprint, seed_seconds=pair.seed_seconds,
                    construction_seed=str(pair.construction_seed), seed_evaluations=pair.seed_evaluations,
                    failures=[asdict(failure) for failure in pair.failures], runs=runs,
                )
                updated = {**record, "pairs": [*record["pairs"], entry]}
                updated["analysis"] = summarize(updated)
                self.store.checkpoint(updated)
                record = updated
                with self.lock:
                    self.active = self._summary(record)
            self.store.checkpoint({**record, "status": "complete", "completed_at": utc_now()})
        except Exception as error:
            logger = logging.getLogger(__name__)
            logger.exception("Comparison %s failed", record["id"])
            try:
                self.store.checkpoint({**record, "status": "failed", "error": str(error), "completed_at": utc_now()})
            except (OSError, ProfileError):
                logger.exception("Unable to persist comparison failure; the last checkpoint remains intact")
        finally:
            with self.lock:
                self.active = None

    @staticmethod
    def _summary(record):
        if record["status"] == "damaged":
            return record
        study = record.get("study")
        return {**{key: record[key] for key in ("id", "created_at", "institution", "term", "profile_revision", "fitness_model")},
                 **({"study": {key: study[key] for key in ("case", "family", "label", "source_label", "batch_id")}} if study else {}),
                "status": record["status"], "starting_method": record["config"]["starting_method"],
                "programme": record["config"]["programme"], "total_pairs": len(record["seeds"]),
                "completed_pairs": len(record["pairs"]), "feasible_runs": sum(
                    row["feasible"] for row in record["analysis"]["algorithms"].values())}

    def _status(self, record):
        with self.lock:
            active_id = self.active["id"] if self.active is not None else None
        if record["status"] == "running" and active_id != record["id"]:
            return {**record, "status": "incomplete"}
        return record

    def history(self):
        summaries = [self._summary(self._status(record)) for record in self.store.history()]
        return sorted(summaries, key=lambda row: (row["created_at"], row["id"]), reverse=True)

    def progress(self, experiment_id):
        with self.lock:
            if self.active is not None and self.active["id"] == experiment_id:
                return self.active
        return self._summary(self.record(experiment_id))

    def record(self, experiment_id):
        return self._status(self.store.load(experiment_id))

    def view(self, experiment_id):
        record = self.record(experiment_id)
        pairs = [{**pair, "runs": [{key: value for key, value in run.items() if key != "timetable"}
                                   for run in pair["runs"]]} for pair in record["pairs"]]
        return {**record, "pairs": pairs, "charts": chart_specs(record), "metrics": list(summary_rows(record["analysis"])),
                "best_seeds": best_seeds(record["analysis"]), "warnings": data_warnings(record)}

    def timetable(self, experiment_id, seed, algorithm):
        if type(seed) is not int or algorithm not in ("ga", "sa"):
            raise ProfileError("Choose a seed and algorithm from this experiment.")
        record = self.record(experiment_id)
        for pair in record["pairs"]:
            if pair["seed"] != seed:
                continue
            for run in pair["runs"]:
                if run["algorithm"] == algorithm and run["feasible"]:
                    return {
                        **run["timetable"], "profile_id": record["profile_id"], "profile_revision": record["profile_revision"],
                        "institution": record["institution"], "term": record["term"],
                        "selection": {"programme": record["config"]["programme"], "semester": None, "section": None},
                        "scope": "programme" if record["config"]["programme"] else "term", "week_of": None,
                        "parent_id": None, "exceptions": [], "status": "COMPLETE", "algorithm": algorithm,
                        "config": run["config"], "validation": run["validation"],
                        "score": run["final_score"], "initial_score": pair["initial_score"],
                        "required_meetings": record["dataset"]["meetings"], "failures": [],
                        "lab_capacity": record.get("lab_capacity"),
                        "fixed_external_bookings": record["constraints"].get("fixed_external_bookings"),
                        "initialization": {"source": pair["source"], "population_size": run["population_size"],
                                           "distinct_candidates": run["distinct_candidates"]},
                        "search_seconds": run["runtime_seconds"], "runtime_seconds": run["runtime_seconds"],
                        "evaluations": run["evaluations"], "proposals": run["proposals"],
                        "progress": [dict(step=p["evaluations"], soft=p["soft"], objective=p["soft"])
                                     for p in run["convergence"] if p["soft"] is not None],
                        "experiment_id": experiment_id, "experiment_seed": seed,
                        "experiment_evaluation_budget": record["config"]["evaluation_budget"],
                        "derived_workload": "source_sha256" in record["dataset"],
                        "dataset_sha256": record["dataset"]["sha256"], "policies_sha256": record["dataset"]["policies_sha256"],
                    }
        raise ProfileError("No feasible timetable was saved for that seed and algorithm.")

    def save_timetable(self, experiment_id, seed, algorithm, label):
        timetable = self.timetable(experiment_id, seed, algorithm)
        if timetable["derived_workload"]:
            raise ProfileError("A benchmark timetable belongs to its derived workload, not the source profile.")
        profiles = self.app.profiles
        with profiles._write_lock():
            profile = profiles.get_profile(timetable["profile_id"])
            if profile["revision"] != timetable["profile_revision"]:
                directory = profiles._profile_directory(timetable["profile_id"])
                profile = _read_json(directory / REVISIONS_DIR / f"{timetable['profile_revision']}.json")
            if any(profile["checksums"][key] != timetable[f"{key}_sha256"] for key in ("dataset", "policies")):
                raise ProfileError("The experiment's original profile revision does not match this profile's history.")
            saved = self.app.revisions.save(timetable, label)
        return self.app.revisions.summary(saved)

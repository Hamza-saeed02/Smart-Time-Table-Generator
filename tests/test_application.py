"""Exercise the real HTTP workflow, persistence and profile isolation."""

import csv
import json
from pathlib import Path
from shutil import copytree
from importlib.util import find_spec
from io import BytesIO, StringIO
from statistics import mean, median, stdev
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zipfile import ZipFile

from backend.application import TimetableApplication, _programme_inputs
from backend.comparison_lab import ComparisonLab, ExperimentConfig
from backend.profiles import ProfileCorruptError, ProfileStore
from backend.profiles.experiments import ExperimentStore
from backend.scheduler.constraints import check_placement, validate_timetable
from backend.scheduler.inputs import Meeting, room_period_status
from backend.scheduler.objective import BALANCED_WEEK_FITNESS_MODEL
from backend.scheduler.optimizer import PreparedSolver
from backend.web import create_server
from tests.test_profiles import UNIVERSITY_B, fixture_document


class ApplicationTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory())
        self.root = Path(temporary) / "profiles"
        self.store = ProfileStore(self.root)
        self.store.initialize(seed_default=False)
        self.app = TimetableApplication(self.store)
        assets = Path(__file__).resolve().parents[1] / "frontend" / "src"
        self.assets = Path(temporary) / "frontend"
        copytree(assets, self.assets)
        self.enterContext(patch("http.server.BaseHTTPRequestHandler.log_message"))
        self.server = self.enterContext(create_server(("127.0.0.1", 0), self.app, self.assets))
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def get(self, path, body=None, *, binary=False):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = Request(self.url + path, data=data, headers={"Content-Type": "application/json"} if data else {})
        with urlopen(request, timeout=10) as response:
            if binary:
                return response.read()
            if response.headers.get_content_type() == "application/json":
                return json.load(response)
            return response.read().decode("utf-8-sig")

    def import_companion(self, institution="university-b", baseline=()):
        docs = {key: fixture_document(f"{key}.json") for key in ("dataset", "policies", "curriculum")}
        docs["dataset"]["institution"]["id"] = institution
        docs["dataset"]["baseline"] = list(baseline)
        docs["curriculum"]["institution_id"] = institution
        return self.get("/api/profiles", {"action": "import", "profile_id": f"{institution}/spring-2027", **docs})

    def generate(self, **options):
        return self.get("/api/generate", {"programme": "BSIT", "semester": 3, "section": "GROUP-A", **options})

    def experiment(self, **options):
        started = self.get("/api/experiments", {"profile_id": UNIVERSITY_B, "evaluation_budget": 12, **options})
        self.assertEqual(started["total_pairs"], 10)
        endpoint = f"/api/experiment/progress?id={started['id']}"
        deadline = monotonic() + 12
        while self.get(endpoint)["status"] == "running":
            self.assertLess(monotonic(), deadline, "Experiment did not finish")
            sleep(.04)
        return self.get(f"/api/experiment?id={started['id']}")

    def test_frontend_asset_updates_are_served_without_restarting(self):
        initial = self.get("/app.js")
        rebuilt = initial + "\n// Rebuilt asset\n"
        (self.assets / "app.js").write_text(rebuilt, encoding="utf-8", newline="\n")
        self.assertEqual(self.get("/app.js"), rebuilt)

    def test_http_import_optimize_save_reload_repair_and_export(self):
        self.assertIn("Smart Time Table Generator", self.get("/"))
        state = self.import_companion()
        self.assertEqual(state["active"]["profile"]["profile_id"], UNIVERSITY_B)
        self.assertEqual(state["active"]["generation_preferences"]["preferred_latest_finish"], "16:30")
        generated = self.generate(algorithm="ga", config={"iterations": 7, "seed": 3})
        self.assertEqual((generated["status"], len(generated["rows"])), ("COMPLETE", 3))
        self.assertEqual(generated["validation"]["hard_violation_count"], 0)
        self.assertEqual(generated["score"]["fitness_model"], BALANCED_WEEK_FITNESS_MODEL)
        self.assertLessEqual(generated["score"]["soft"], generated["initial_score"]["soft"])
        # Group B only has one required meeting, so one-class days are still allowed and reported.
        self.assertGreaterEqual(generated["score"]["student_metrics"]["single_meeting_days"], 1)
        first = self.get("/api/timetable", {"label": "Baseline", "token": generated["token"]})
        loaded = TimetableApplication(ProfileStore(self.root)).revisions.load(UNIVERSITY_B, first["id"])
        self.assertEqual(loaded["rows"], generated["rows"])
        self.assertEqual(loaded["generation_preferences"], generated["generation_preferences"])
        affected = next(row for row in generated["meetings"] if row["offering_id"] == "O-LEC-A")
        repair = self.generate(
            algorithm="sa", baseline_id=first["id"], config={"repair": True, "iterations": 10},
            exceptions=[{"kind": "room", "id": affected["room_code"], "period_id": affected["start_slot_id"]}],
        )
        self.assertEqual(repair["validation"]["hard_violation_count"], 0)
        moved = next(row for row in repair["meetings"] if row["offering_id"] == "O-LEC-A")
        self.assertNotEqual((moved["room_code"], moved["start_slot_id"]), (affected["room_code"], affected["start_slot_id"]))
        second = self.get("/api/timetable", {"label": "Room closed", "token": repair["token"]})
        self.assertEqual((second["revision"], second["parent_id"]), (2, first["id"]))
        exported = list(csv.DictReader(self.get(f"/api/export?id={second['id']}&group=GROUP-A").splitlines()))
        self.assertEqual({row["block_id"] for row in exported}, {"O-LEC-A/1", "O-LAB-A/1"})
        self.assertEqual(self.get(f"/api/timetable?id={first['id']}")["rows"], generated["rows"])

    def test_revision_isolation_and_checksum_failure_are_reported(self):
        self.import_companion()
        generated = self.generate()
        first = self.get("/api/timetable", {"label": "Saved", "token": generated["token"]})
        self.import_companion("university-c")
        self.get("/api/profiles", {"action": "activate", "profile_id": "university-c/spring-2027"})
        with self.assertRaises(HTTPError) as missing:
            self.get(f"/api/timetable?id={first['id']}")
        self.assertEqual(missing.exception.code, 404)
        self.assertFalse(self.get("/api/state")["timetables"])
        path = self.store.load(UNIVERSITY_B).directory / "timetables" / f"{first['id']}.json"
        envelope = json.loads(path.read_text(encoding="utf-8"))
        envelope["document"]["label"] = "Changed"
        path.write_text(json.dumps(envelope), encoding="utf-8")
        with self.assertRaisesRegex(ProfileCorruptError, "checksum"):
            self.app.revisions.load(UNIVERSITY_B, first["id"])

    def test_generation_mode_is_request_scoped_and_saved_with_each_revision(self):
        state = self.import_companion()
        self.assertFalse(state["active"]["has_published_timetable"])
        scratch = self.generate(algorithm="ga", config={"generation_mode": "scratch", "candidate_budget": 6})
        self.assertEqual(scratch["config"]["generation_mode"], "scratch")
        self.assertEqual(scratch["initialization"]["source"], "constructed")
        self.assertIsNone(scratch["changes"]["comparison"])
        revision = self.get("/api/timetable", {"label": "Scratch result", "token": scratch["token"]})

        baseline = [{"offering_id": "O-LEC-A", "session_index": 1, "weekday": "Thu", "start": "09:00",
                     "room_code": "HALL-1", "verification": "VERIFIED"}]
        self.import_companion("university-c", baseline=baseline)
        state = self.get("/api/profiles", {"action": "activate", "profile_id": "university-c/spring-2027"})
        self.assertTrue(state["active"]["has_published_timetable"])
        warm = self.generate(algorithm="sa", config={"generation_mode": "reference", "candidate_budget": 0})
        self.assertEqual(warm["profile_id"], "university-c/spring-2027")
        self.assertEqual(warm["config"]["generation_mode"], "reference")
        self.assertEqual(warm["initialization"]["source"], "repaired_reference")
        self.assertEqual(warm["changes"]["comparison"]["changed_meetings"], 0)
        cold = self.generate(algorithm="sa", config={"generation_mode": "scratch", "candidate_budget": 0})
        self.assertEqual(cold["initialization"]["source"], "constructed")
        self.assertEqual(cold["changes"]["comparison"]["compared_meetings"], 1)
        self.assertEqual(cold["score"]["objective"], cold["score"]["soft"])
        self.assertEqual(self.get("/api/profile?id=university-c/spring-2027")["dataset"]["baseline"], baseline)

        self.get("/api/profiles", {"action": "activate", "profile_id": UNIVERSITY_B})
        loaded = self.get(f"/api/timetable?id={revision['id']}")
        self.assertEqual(loaded["config"]["generation_mode"], "scratch")
        self.assertEqual(loaded["initialization"], scratch["initialization"])
        self.assertEqual(loaded["rows"], scratch["rows"])

    def test_staff_matrix_applies_to_term_and_explicit_programme_scope(self):
        self.import_companion()
        profile = self.store.load(UNIVERSITY_B)
        dataset = profile.dataset
        dataset["groups"][1].update(programme_id="OTHER", curriculum_version_id=None)
        dataset["room_availability_matrix"] = {"rooms": {"HALL-1": [
            {"weekday": "Mon", "start": "09:00", "end": "10:30", "status": "UNAVAILABLE", "verification": "VERIFIED"}
        ]}}
        dataset["staff_workbook_import"] = {"report": {"matrix": {"unavailable": 1}}}
        self.store.save_correction(UNIVERSITY_B, dataset=dataset, note="Programme-scope test")
        self.assertEqual(self.get(f"/api/staff-import-report?id={UNIVERSITY_B}")["matrix"]["unavailable"], 1)
        all_programmes = self.generate()
        programme = self.generate(scope="programme")
        self.assertEqual((all_programmes["scope"], len(all_programmes["meetings"])), ("term", 3))
        self.assertEqual((programme["scope"], len(programme["meetings"])), ("programme", 2))
        for result in (all_programmes, programme):
            self.assertEqual(result["validation"]["hard_violation_count"], 0)
            self.assertTrue(all((m["room_code"], m["start_slot_id"]) != ("HALL-1", "Mon-09:00")
                                for m in result["meetings"]))
        saved = self.get("/api/timetable", {"label": "Programme schedule", "token": programme["token"]})
        with self.assertRaises(HTTPError) as rejected:
            self.generate(baseline_id=saved["id"], config={"repair": True})
        self.assertIn("scheduling scope", json.load(rejected.exception)["error"])

    def test_external_bookings_are_fixed_in_both_modes_and_movable_in_full_term(self):
        self.import_companion()
        dataset = self.store.load(UNIVERSITY_B).dataset
        dataset["groups"][1].update(programme_id="OTHER", curriculum_version_id=None)
        lab = next(row for row in dataset["offerings"] if row["id"] == "O-LAB-A")
        dataset["offerings"].append({**lab, "id": "O-LAB-B", "group_id": "GROUP-B", "teacher_id": "LECT-B"})
        dataset["baseline"] = [
            dict(offering_id=offering, session_index=1, weekday="Mon", start=start, room_code=room,
                 verification="VERIFIED", source_cell=source)
            for offering, start, room, source in (("O-LEC-A", "09:00", "HALL-1", "BSIT!A3"),
                ("O-LEC-B", "09:00", "HALL-1", "OTHER!A3"),
                ("O-LAB-A", "10:40", "LAB-X", "BSIT!A4"), ("O-LAB-B", "10:40", "LAB-X", "OTHER!A4"))
        ]
        self.store.save_correction(UNIVERSITY_B, dataset=dataset, note="Overlapping published bookings")
        inputs = self.store.load(UNIVERSITY_B).scheduling_inputs()
        scoped = _programme_inputs(inputs, dataset, "BSIT")
        self.assertEqual(len(scoped.fixed_bookings), 2)
        self.assertTrue(any(issue.code == "ROOM_CLASH" and set(issue.block_ids) == {"O-LAB-A/1", "O-LAB-B/1"}
                            for issue in validate_timetable(inputs, inputs.published).hard_violations))
        for m in scoped.published:
            _, issues = check_placement(scoped, scoped.blocks[m.block_id], m)
            self.assertEqual([issue.code for issue in issues], ["EXTERNAL_ROOM_BOOKING"])
            self.assertIn("OTHER", issues[0].details["programmes"])
        for scope, expected, fixed in (("programme", 2, 2), ("term", 4, 0)):
            for method, algorithm in (("reference", "ga"), ("scratch", "sa")):
                with self.subTest(scope=scope, method=method):
                    result = self.generate(scope=scope, algorithm=algorithm,
                                           config={"generation_mode": method, "candidate_budget": 4})
                    self.assertEqual((result["status"], len(result["meetings"]), result["fixed_external_bookings"]),
                                     ("COMPLETE", expected, fixed))
                    self.assertEqual(result["validation"]["hard_violation_count"], 0)
                    self.assertEqual(result["initialization"]["source"], "constructed" if method == "scratch" else "repaired_reference")
                    if scope == "programme":
                        self.assertEqual({row["offering_id"] for row in result["meetings"]}, {"O-LEC-A", "O-LAB-A"})
                        self.assertLess(result["lab_capacity"]["possible_upper_bound"], result["lab_capacity"]["theoretical"])
                    else:
                        self.assertEqual(result["lab_capacity"]["theoretical"], result["lab_capacity"]["possible_upper_bound"])
        self.assertEqual(self.store.load(UNIVERSITY_B).dataset["baseline"], dataset["baseline"])

    def test_unconfirmed_external_bookings_and_missing_programmes_warn(self):
        self.import_companion()
        dataset = self.store.load(UNIVERSITY_B).dataset
        dataset["groups"][1].update(programme_id="OTHER", curriculum_version_id=None)
        dataset["staff_workbook_import"] = {"report": {"programmes": {"EXPECTED": {"parsed": False}}}}
        dataset["baseline"] = [
            dict(offering_id="O-LEC-B", session_index=1, weekday="Mon", start="09:00", room_code="HALL-1",
                 verification="UNKNOWN"),
        ]
        self.store.save_correction(UNIVERSITY_B, dataset=dataset, note="Unverified external evidence")
        result = self.generate(scope="programme", config={"generation_mode": "scratch"})
        self.assertEqual(result["fixed_external_bookings"], 0)
        warnings = {(row["code"], row["resource_id"]) for row in result["validation"]["warnings"]}
        self.assertIn(("PROGRAMME_DATA_INCOMPLETE", "EXPECTED"), warnings)
        self.assertIn(("EXTERNAL_BOOKINGS_UNCONFIRMED", "OTHER"), warnings)

    def test_room_only_external_booking_preserves_exact_time_without_claiming_unavailability(self):
        self.import_companion()
        dataset = self.store.load(UNIVERSITY_B).dataset
        dataset["schema_version"] = "2.2"
        dataset["published_room_bookings"] = [
            dict(id="PG-1", programme_id="POSTGRAD", section="A", teacher_label="Visiting lecturer", room_code="HALL-1",
                 weekday="Mon", start="10:32", end="10:38", verification="VERIFIED", source_cell="Postgrad!F5"),
        ]
        self.store.save_correction(UNIVERSITY_B, dataset=dataset, note="Room-only published commitment")
        inputs = self.store.load(UNIVERSITY_B).scheduling_inputs()
        meeting = Meeting("O-LEC-A", 1, "Mon-09:00", "HALL-1")
        _, issues = check_placement(inputs, inputs.blocks[meeting.block_id], meeting)
        self.assertEqual([issue.code for issue in issues], ["EXTERNAL_ROOM_BOOKING"])
        self.assertEqual(issues[0].details["booking_cells"], ("Postgrad!F5",))
        self.assertEqual(room_period_status(inputs, "HALL-1", inputs.calendar.slots["Mon-09:00"]), "AVAILABLE")
        for scope in ("term", "programme"):
            result = self.generate(scope=scope, config={"generation_mode": "scratch"})
            self.assertEqual((result["status"], result["fixed_external_bookings"], len(result["meetings"])), ("COMPLETE", 1, 3))
            self.assertTrue(any(row["resource_id"] == "POSTGRAD" for row in result["validation"]["warnings"]))

    def test_room_availability_api_shows_confidence_and_source(self):
        self.import_companion()
        dataset = self.store.load(UNIVERSITY_B).dataset
        dataset["rooms"][0]["availability"] = {"verification": "UNKNOWN", "default": "ALL_PERMITTED_SLOTS"}
        dataset["room_availability_matrix"] = {"rooms": {"HALL-1": [
            dict(weekday="Mon", start="09:00", end="10:30", status="UNAVAILABLE", verification="VERIFIED",
                 source_cell="Facilities!B4"),
            dict(weekday="Mon", start="10:40", end="12:10", status="AVAILABLE", verification="VERIFIED",
                 source_cell="Facilities!B5"),
        ]}}
        self.store.save_correction(UNIVERSITY_B, dataset=dataset, note="Explicit room availability")
        report = self.get(f"/api/room-availability?id={UNIVERSITY_B}")
        room = next(room for room in report["rooms"] if room["code"] == "HALL-1")
        periods = {row["start"]: row["status"] for row in room["periods"] if row["weekday"] == "Mon"}
        self.assertEqual(periods, {"09:00": "UNAVAILABLE", "10:40": "AVAILABLE", "13:00": "UNKNOWN"})
        self.assertTrue(any(row["source"] == "Facilities!B4" and row["verification"] == "VERIFIED" for row in room["evidence"]))

    def test_http_returns_clear_errors_and_protects_the_default_profile(self):
        self.import_companion()
        requests = (
            ("/api/profiles", {"action": "delete", "profile_id": UNIVERSITY_B}, "cannot be deleted"),
            ("/api/generate", {"programme": "BSIT", "semester": 9, "section": "GROUP-A"}, "semester"),
            ("/api/generate", {"programme": "BSIT", "semester": 3, "section": "GROUP-A", "week_of": "2027-02-02"}, "Monday"),
            ("/api/generate", {"programme": "BSIT", "semester": 3, "section": "GROUP-A",
                               "config": {"generation_mode": "scratch", "repair": True}}, "Repair needs a reference"),
        )
        for route, body, message in requests:
            with self.subTest(route=route, message=message):
                with self.assertRaises(HTTPError) as rejected:
                    self.get(route, body)
                self.assertEqual(rejected.exception.code, 400)
                self.assertIn(message, json.load(rejected.exception)["error"])

    def test_comparison_reopens_both_methods_and_exports_saved_results(self):
        baseline = [{"offering_id": "O-LEC-A", "session_index": 1, "weekday": "Thu", "start": "09:00",
                     "room_code": "HALL-1", "verification": "VERIFIED"}]
        self.import_companion(baseline=baseline)
        generated = self.generate()
        previous = self.get("/api/timetable", {"label": "Existing revision", "token": generated["token"]})
        self.import_companion("university-c")
        before = self.get("/api/profiles", {"action": "activate", "profile_id": "university-c/spring-2027"})
        experiments = [self.experiment(starting_method=mode, ga_population=4) for mode in ("reference", "scratch")]
        self.assertEqual(len({result["id"] for result in experiments}), 2)
        self.assertEqual(self.get("/api/state"), before)
        self.assertEqual(self.app.revisions.list(UNIVERSITY_B), [previous])
        self.assertEqual(self.store.load(UNIVERSITY_B).dataset["baseline"], baseline)

        reopened = ComparisonLab(TimetableApplication(ProfileStore(self.root)))
        self.assertEqual({row["id"] for row in reopened.history()}, {result["id"] for result in experiments})
        with (patch("backend.comparison_lab.PreparedSolver", side_effect=AssertionError("Export ran a solver")),
              patch("backend.comparison_lab.summarize", side_effect=AssertionError("Export recomputed statistics"))):
            for result in experiments:
                self.assertEqual(result["status"], "complete", result.get("error"))
                experiment_id = result["id"]
                self.assertEqual(reopened.view(experiment_id), result)
                self.assertEqual([pair["seed"] for pair in result["pairs"]], list(range(1, 11)))
                path = self.root / "experiments" / f"{experiment_id}.json"
                unchanged = path.read_bytes()
                rows = list(csv.DictReader(StringIO(self.get(f"/api/experiment/csv?id={experiment_id}"))))
                self.assertEqual(len(rows), 20)
                for row, (pair, run) in zip(rows, ((p, r) for p in result["pairs"] for r in p["runs"])):
                    self.assertEqual(row["algorithm"], run["algorithm"].upper())
                    self.assertEqual(row["initial_fingerprint"], pair["initial_fingerprint"])
                    self.assertEqual(row["initial_fingerprint"], run["initial_fingerprint"])
                    self.assertEqual(float(row["initial_score"]), pair["initial_score"]["soft"])
                    self.assertEqual(float(row["final_score"]), run["final_score"]["soft"])
                    self.assertEqual(float(row["runtime_seconds"]), run["runtime_seconds"])
                    self.assertEqual(json.loads(row["configuration"])["weights"], result["weights"])
                    self.assertEqual((row["feasible"], row["candidate_evaluations"], row["hard_violations"]), ("True", "12", "0"))
                chart = next(chart for chart in result["charts"] if chart["title"] == "Convergence")
                self.assertEqual(chart["categories"], list(range(1, 13)))
                for algorithm, curve in zip(("ga", "sa"), chart["series"]):
                    algorithm_stats = result["analysis"]["algorithms"][algorithm]
                    final = [float(row["final_score"]) for row in rows if row["algorithm"] == algorithm.upper()]
                    self.assertEqual((algorithm_stats["final"]["mean"], algorithm_stats["final"]["median"], algorithm_stats["final"]["stddev"]),
                                     (mean(final), median(final), stdev(final)))
                    histories = [run["convergence"] for pair in result["pairs"] for run in pair["runs"]
                                 if run["algorithm"] == algorithm]
                    self.assertEqual(curve["values"], [mean(trace[index]["soft"] for trace in histories) for index in range(12)])
                    self.assertEqual(curve["samples"], [10] * 12)
                if find_spec("docx") and find_spec("matplotlib"):
                    from docx import Document

                    binary = self.get(f"/api/experiment/report?id={experiment_id}", binary=True)
                    with ZipFile(BytesIO(binary)) as archive:
                        self.assertIsNone(archive.testzip())
                        self.assertIn(b"PAGE", archive.read("word/footer1.xml"))
                    document = Document(BytesIO(binary))
                    self.assertEqual(len(document.inline_shapes), 6)
                    self.assertTrue(any(p.text.startswith("10. Reference experiment results") for p in document.paragraphs))
                    self.assertTrue(any(p.text.startswith("11. Scratch experiment results") for p in document.paragraphs))
                    cells = [[cell.text for cell in row.cells] for grid in document.tables for row in grid.rows]
                    self.assertIn(["Mean final score", *(f"{result['analysis']['algorithms'][a]['final']['mean']:.4f}" for a in ("ga", "sa"))], cells)
                self.assertEqual(path.read_bytes(), unchanged)

        # The selected result remains available even after a configuration correction.
        self.store.save_correction(UNIVERSITY_B, note="Change profile weights", policies={
            **fixture_document("policies.json"), "soft_weights": {"gaps": 23},
        })
        reference = experiments[0]
        seed = reference["best_seeds"]["ga"]
        query = f"id={reference['id']}&seed={seed}&algorithm=ga"
        inspected = self.get(f"/api/experiment-timetable?{query}")
        self.assertEqual(len(inspected["rows"]), 3)
        self.assertEqual(self.app.revisions.list(UNIVERSITY_B), [previous])
        saved = self.get("/api/experiment-timetable", {"id": reference["id"], "seed": seed, "algorithm": "ga", "label": "Best GA"})
        self.assertEqual(saved["profile_revision"], 1)
        loaded = self.app.revisions.load(UNIVERSITY_B, saved["id"])
        self.assertEqual((loaded["meetings"], loaded["experiment_id"]), (inspected["meetings"], reference["id"]))
        self.assertEqual(set(row["id"] for row in self.app.revisions.list(UNIVERSITY_B)), {saved["id"], previous["id"]})
        self.assertEqual(self.get("/api/state")["active"]["profile"]["profile_id"], "university-c/spring-2027")

    def test_comparison_records_infeasibility_without_fake_scores(self):
        self.import_companion()
        dataset = self.store.load(UNIVERSITY_B).dataset
        dataset["room_availability_matrix"] = {"rooms": {"LAB-X": [
            {"weekday": period["weekday"], "start": period["start"], "end": period["end"], "status": "UNAVAILABLE",
             "verification": "VERIFIED"}
            for period in dataset["calendar"]["periods"]
        ]}}
        self.store.save_correction(UNIVERSITY_B, dataset=dataset, note="All lab periods closed")
        result = self.experiment(starting_method="scratch")
        self.assertEqual(result["status"], "complete", result.get("error"))
        self.assertTrue(result["constraints"]["room_matrix"])
        self.assertEqual(result["analysis"]["paired"]["comparable"], 0)
        for algorithm in result["analysis"]["algorithms"].values():
            self.assertEqual((algorithm["attempted"], algorithm["feasibility_rate"]), (10, 0))
            self.assertIsNone(algorithm["final"]["mean"])
            self.assertEqual(algorithm["convergence"], [])
        for pair in result["pairs"]:
            self.assertIn("ROOM_SLOT_UNAVAILABLE", pair["failures"][0]["reason_codes"])
            self.assertIsNone(pair["initial_score"])
            for run in pair["runs"]:
                self.assertIsNone(run["final_score"])
                self.assertFalse(run["feasible"])
                self.assertGreater(run["validation"]["hard_violation_count"], 0)
        internal = ExperimentStore(self.store).load(result["id"])
        self.assertTrue(all(run["timetable"] is None for pair in internal["pairs"] for run in pair["runs"]))

    def test_derived_study_can_be_read_but_cannot_save_into_the_source_profile(self):
        self.import_companion()
        profile = self.store.load(UNIVERSITY_B)
        data = {**profile.dataset, "quality": {"experimental": True}}
        study = {"batch_id": "test", "family": "Sensitivity", "label": "GA population 2",
                 "case": "test-ga", "scale_pct": 100, "source_label": "Derived fixture", "algorithms": ["ga"], "notes": []}
        config = ExperimentConfig(UNIVERSITY_B, starting_method="scratch", evaluation_budget=4, ga_population=2)
        run = ComparisonLab(self.app).run_study(config, profile, study, dataset=data, dataset_file="benchmarks/test.json")
        result = self.get(f"/api/experiment?id={run['id']}")
        self.assertEqual((result["status"], result["dataset"]["meetings"], result["study"]["source_label"]),
                         ("complete", 3, "Derived fixture"))
        self.assertEqual(result["dataset"]["source_sha256"], profile.profile["checksums"]["dataset"])
        self.assertEqual([series["label"] for series in result["charts"][0]["series"]], ["GA"])
        self.assertEqual(result["analysis"]["algorithms"]["sa"]["attempted"], 0)
        rows = list(csv.DictReader(StringIO(self.get(f"/api/experiment/csv?id={run['id']}"))))
        self.assertEqual({row["dataset_source"] for row in rows}, {"Derived fixture"})
        self.assertEqual(len(rows), 10)
        with self.assertRaises(HTTPError) as error:
            self.get("/api/experiment-timetable", {"id": run["id"], "seed": 1, "algorithm": "ga", "label": "Wrong profile"})
        self.assertIn("derived workload", json.load(error.exception)["error"])
        self.assertEqual(self.store.load(UNIVERSITY_B).dataset, profile.dataset)
        self.assertEqual(self.app.revisions.list(UNIVERSITY_B), [])

    def test_comparison_failed_and_interrupted_records_keep_completed_pairs(self):
        self.import_companion()
        compare = PreparedSolver.comparison_pair

        def fail_second(solver, ga, sa, budget):
            if ga.seed == 2:
                raise RuntimeError("Test worker interruption")
            return compare(solver, ga, sa, budget)

        with patch.object(PreparedSolver, "comparison_pair", fail_second), self.assertLogs("backend.comparison_lab", "ERROR"):
            failed = self.experiment(starting_method="scratch")
        self.assertEqual((failed["status"], failed["error"], len(failed["pairs"])), ("failed", "Test worker interruption", 1))
        records = ExperimentStore(self.store)
        new = records.create({**records.load(failed["id"]), "status": "running"})
        fresh = ComparisonLab(TimetableApplication(ProfileStore(self.root)))
        self.assertEqual(fresh.progress(new["id"])["status"], "incomplete")
        self.assertEqual(len(fresh.view(new["id"])["pairs"]), 1)
        self.assertEqual(records.load(new["id"])["status"], "running")  # Read-only history/status normalization.

    def test_comparison_configuration_errors_are_clear(self):
        self.import_companion()
        for values, message in (({"seed_count": 9}, "10 to 100"), ({"starting_method": "repair"}, "reference"),
                                ({"starting_method": "reference"}, "published timetable"),
                                ({"expected_profile_revision": 2}, "revision changed")):
            with self.subTest(values=values), self.assertRaises(HTTPError) as raised:
                self.get("/api/experiments", {"profile_id": UNIVERSITY_B, **values})
            self.assertEqual(raised.exception.code, 400)
            self.assertIn(message, json.load(raised.exception)["error"])

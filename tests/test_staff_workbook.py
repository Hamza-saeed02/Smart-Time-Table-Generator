"""Workbook adapter evidence and revision persistence without the private workbook."""

from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from backend.adapters.bahria_staff import Cell, _audit_occupancy, _matrix, read_staff_workbook
from backend.profiles import ProfileStore
from tests.test_profiles import fixture_document


def cells(number, **values):
    return {ord(key) - ord("A") + 1: Cell(f"{key}{number}", value) for key, value in values.items()}


class StaffWorkbookTests(unittest.TestCase):
    def test_room_aliases_require_evidence_and_totals_are_ignored(self):
        rows = {
            1: cells(1, A="MONDAY"),
            2: cells(2, A="Time Slots", B="SL22", C="Networks-Lab", D="Unsure", E="F 3"),
            3: {**cells(3, A="8:30-9:25", D="0", E=""), 2: Cell("B3", "1", 'COUNTIF(BSCS!F3:F9,"8:30-9:25(SL2)")'),
                3: Cell("C3", "0", 'COUNTIF(BSCS!F3:F9,"8:30-9:25(NW-L)")')},
            4: cells(4, A="Total", B="1", C="1", D="1", E="0"),
        }
        matrix, stats, aliases = _matrix(rows, ("SL2", "NW-L", "F3", "F2"))
        self.assertEqual((stats["matched"], stats["no_match"], stats["unknown"]), (1, 2, 1))
        self.assertEqual(stats["rooms_not_listed"], ["F2"])
        self.assertEqual({entry["label"]: entry["room"] for entry in aliases},
                         {"SL22": "SL2", "Networks-Lab": "NW-L", "Unsure": None, "F 3": "F3"})
        cells_by_room = {row["room_code"]: row for row in matrix}
        self.assertEqual(cells_by_room["SL2"]["status"], "matched")
        self.assertEqual(cells_by_room["F3"]["status"], "unknown")
        rows[3][2] = Cell("B3", "1", 'COUNTIF(BSCS!F3:F9,"8:30-9:25(SL2)")+COUNTIF(BSCS!F3:F9,"8:30-9:25(NW-L)")')
        matrix, _, aliases = _matrix(rows, ("SL2", "NW-L", "F3", "F2"))
        self.assertNotIn("SL2", {entry["room_code"] for entry in matrix})
        self.assertIsNone(next(entry["room"] for entry in aliases if entry["label"] == "SL22"))

    def test_formula_audit_identifies_omissions_wrong_day_and_blank_cache(self):
        rows = {
            1: cells(1, A="FRIDAY"), 2: cells(2, A="Time Slots", B="PL1"),
            3: {**cells(3, A="2:30-3:25"), 2: Cell("B3", "0", 'SUM(COUNTIF(BSCS!$K$3:$K$5,"2:30-5:25(PL1)"))')},
            4: {**cells(4, A="3:30-4:25"), 2: Cell("B4", "", 'COUNTIF(BSCS!J3:J5,"2:30-5:25(PL1)")')},
        }
        bookings = [dict(sheet=name, programme=name, bookings=[dict(
            weekday="Fri", start="14:30", end="17:25", room_code="PL1", cell=f"{column}5")])
            for name, column in (("BSCS", "J"), ("BSAI", "K"))]
        observations, stats, _ = _matrix(rows, ("PL1",))
        _audit_occupancy(observations, bookings, stats, {"BSCS": {}, "BSAI": {}, "MSAI": {}})
        self.assertEqual(stats["referenced_programmes"], ["BSCS"])
        self.assertEqual(stats["omitted_programmes"], ["BSAI", "MSAI"])
        self.assertEqual(observations[0]["references"], [{"sheet": "BSCS", "range": "$K$3:$K$5", "columns": ("K",)}])
        self.assertEqual(observations[0]["referenced_booking_cells"], ["BSCS!J5"])
        self.assertEqual(observations[0]["omitted_booking_cells"], ["BSAI!K5"])
        self.assertCountEqual(stats["findings"][0]["issues"], [
            "UNEXPECTED_WEEKDAY_COLUMN", "ZERO_WITH_REFERENCED_PROGRAMME_BOOKING", "BOOKINGS_FROM_OMITTED_PROGRAMMES",
        ])
        self.assertIn("BLANK_OR_UNCALCULATED", stats["findings"][1]["issues"])
        self.assertTrue(observations[1]["formula"])

    def test_persisted_import_keeps_existing_placement_and_unknown_postgrad_type(self):
        dataset = fixture_document("dataset.json")
        dataset["institution"]["id"] = "bahria-university"
        dataset["term"] = {"id": "fall-2026", "label": "Fall 2026"}
        dataset["groups"][0].update(label="Semester 3 A", programme_id="BSCS", curriculum_version_id=None)
        dataset["groups"][1]["curriculum_version_id"] = None
        original_booking = {"offering_id": "O-LEC-A", "session_index": 1, "weekday": "Mon", "start": "09:00",
                            "end": "12:10", "room_code": "HALL-1", "verification": "VERIFIED"}
        dataset["baseline"] = [original_booking]
        header = cells(2, A="Course Code", B="Course Title", C="Status", D="Cr. Hrs", E="Resource Person")
        sheets = {
            "day by day": {1: cells(1, A="MONDAY"), 2: cells(2, A="Time Slots", B="HALL-1"),
                           3: cells(3, A="09:00-10:30", B="0")},
            "BSCS": {1: cells(1, A="BSCS Timetable Fall 2026"), 2: header, 3: cells(3, B="Semester 3 A"),
                     4: cells(4, A="IT 101", B="Foundations of Computing", D="3", E="Lecturer A", F="9:00-12:10(HALL-1)", K="Course"),
                     5: cells(5, A="MTH 102", B="Calculus", D="3", E="Lecturer A", H="9:00-12:10(HALL-1)", K="Course")},
            "MSAI": {1: cells(1, A="MSAI Timetable Fall 2026"), 2: header, 3: cells(3, B="Semester 1 A"),
                     4: cells(4, A="AIT 801", B="Research Design", D="3", E="Lecturer B", F="6:00-9:00(HALL-1)")},
        }
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            workbook = root / "staff.xlsx"
            workbook.write_bytes(b"unit-test workbook")
            store = ProfileStore(root / "profiles")
            profile_id = "bahria-university/fall-2026"
            store.import_profile(profile_id, dataset=dataset, policies=fixture_document("policies.json"))
            old = store.load(profile_id)
            with patch("backend.adapters.bahria_staff._sheets", return_value=sheets):
                revised, report = read_staff_workbook(old, workbook)
            self.assertEqual(report["programmes"]["BSCS"]["duplicates"], 1)
            self.assertEqual(report["programmes"]["BSCS"]["timed_sessions"], 1)
            self.assertEqual(report["programmes"]["MSAI"]["timed_sessions"], 0)
            self.assertEqual(report["source_confirmed_room_only_bookings"], 1)
            self.assertEqual(revised["published_room_bookings"][0]["source_cell"], "MSAI!F4")
            record = next(item for item in revised["staff_workbook_import"]["programme_records"]
                          if item["programme"] == "MSAI")
            self.assertIsNone(record["component_type"])
            self.assertEqual(record["bookings"][0]["end"], "21:00")
            self.assertEqual(revised["baseline"][0], original_booking)
            self.assertFalse(report["programmes"]["BSAI"]["parsed"])
            self.assertNotIn("room_availability_matrix", revised)
            self.assertEqual(report["source_confirmed_published_bookings"], 1)
            self.assertEqual(revised["room_occupancy_evidence"]["cells"][0]["cached_value"], "0")
            legacy = deepcopy(revised)
            legacy["schema_version"] = "2.1"
            del legacy["room_occupancy_evidence"]
            del legacy["published_room_bookings"]
            del legacy["staff_workbook_import"]["confirmed_published_bookings"]
            legacy["room_availability_matrix"] = {"source": {
                "sheet": "day by day", "legend_confirmed": {"1": "AVAILABLE", "0": "UNAVAILABLE"},
                "verification": "VERIFIED",
            }, "rooms": {"HALL-1": [{"weekday": "Mon", "start": "09:00", "end": "10:30", "status": "UNAVAILABLE"}]}}
            store.save_correction(profile_id, dataset=legacy, note="Historical staff import", expected_revision=old.revision)
            old_import = store.load(profile_id)
            self.assertIsNone(old_import.scheduling_inputs().room_slot_availability)
            with patch("backend.adapters.bahria_staff._sheets", return_value=sheets):
                corrected, _ = read_staff_workbook(old_import, workbook)
            self.assertEqual(corrected["baseline"], old_import.dataset["baseline"])
            self.assertEqual(corrected["offerings"], old_import.dataset["offerings"])
            store.save_correction(profile_id, dataset=corrected, note="Audit occupancy", expected_revision=2)
            loaded = ProfileStore(root / "profiles").load(profile_id)
            self.assertEqual(loaded.revision, 3)
            self.assertEqual(loaded.dataset["baseline"][0], original_booking)
            self.assertIsNone(loaded.scheduling_inputs().room_slot_availability)
            self.assertEqual(workbook.read_bytes(), b"unit-test workbook")
            self.assertEqual(read_staff_workbook(loaded, workbook)[0], loaded.dataset)
            self.assertTrue((old.directory / "dataset.json").exists())

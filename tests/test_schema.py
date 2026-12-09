"""Canonical-schema contract tests for the engine boundary."""

from copy import deepcopy
import json
from pathlib import Path
import unittest

from backend.adapters.bahria import legacy_to_canonical
from backend.scheduler.curriculum import load_canonical_dataset, roadmap_from_document
from backend.scheduler.inputs import build_inputs_from_profile
from backend.scheduler.schema import SchemaError, validate_canonical_dataset, validate_policies
from tests._legacy_inputs import HAS_LEGACY_INPUTS, requires_legacy_inputs


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "university-b"


def fixture_document(name):
    return json.loads((FIXTURE / name).read_text(encoding="utf-8"))


class CanonicalSchemaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if HAS_LEGACY_INPUTS:
            cls.bahria = legacy_to_canonical(
                json.loads((DATA / "fall-2026.real.json").read_text(encoding="utf-8")),
                json.loads((DATA / "scheduling-assumptions.json").read_text(encoding="utf-8")),
            )
        cls.university_b = {
            "dataset": fixture_document("dataset.json"),
            "policies": fixture_document("policies.json"),
            "curriculum": fixture_document("curriculum.json"),
        }

    @requires_legacy_inputs
    def test_bahria_adapter_output_satisfies_the_canonical_schema(self):
        validate_canonical_dataset(self.bahria["dataset"])
        validate_policies(self.bahria["policies"])

    def test_second_institution_satisfies_the_same_canonical_schema(self):
        validate_canonical_dataset(self.university_b["dataset"])
        validate_policies(self.university_b["policies"])
        roadmap_from_document(self.university_b["curriculum"])

    @requires_legacy_inputs
    def test_provenance_and_verification_are_independent(self):
        # A workbook observation and an assumed group size both lack explicit
        # verification in the legacy sources. Their origins remain distinct.
        offering = next(row for row in self.bahria["dataset"]["offerings"] if row["provenance"] == "REAL")
        self.assertEqual(offering["verification"], "UNKNOWN")
        group = next(row for row in self.bahria["dataset"]["groups"] if row["provenance"] == "ASSUMED")
        self.assertEqual(group["verification"], "UNKNOWN")
        # The synthetic profile uses SYNTHETIC provenance and still records an
        # explicit verification state, independent of that source tag.
        synthetic_room = self.university_b["dataset"]["rooms"][0]
        self.assertEqual(synthetic_room["provenance"], "SYNTHETIC")
        self.assertEqual(synthetic_room["verification"], "VERIFIED")

    @requires_legacy_inputs
    def test_legacy_verification_requires_an_explicit_state_or_confirmation(self):
        legacy = json.loads((DATA / "fall-2026.real.json").read_text(encoding="utf-8"))
        settings = json.loads((DATA / "scheduling-assumptions.json").read_text(encoding="utf-8"))
        calendar = settings["calendar"]
        calendar.update({"source_classification": "REAL", "friday_prayer_window": [], "csp_event_windows": []})
        calendar["approved_teaching_slots"] = [row["id"] for row in calendar["slots"]]
        for slot in calendar["slots"]:
            slot["source_classification"] = "REAL"
        legacy["offerings"][0]["verification"] = "UNVERIFIED"
        legacy["offerings"][1].update({"source_classification": "SYNTHETIC", "verification": "VERIFIED"})
        settings["room_settings"][0]["capacity_provenance"] = "REAL"
        converted = legacy_to_canonical(legacy, settings)
        dataset = converted["dataset"]
        self.assertEqual(dataset["calendar"]["verification"], "UNKNOWN")
        self.assertEqual(dataset["calendar"]["periods"][0]["verification"], "UNKNOWN")
        self.assertEqual(dataset["offerings"][0]["verification"], "UNVERIFIED")
        self.assertEqual(dataset["offerings"][1]["verification"], "VERIFIED")
        self.assertEqual(dataset["offerings"][1]["provenance"], "SYNTHETIC")
        room = dataset["rooms"][0]
        self.assertEqual(room["kind_verification"], "VERIFIED")  # Confirmed project specification.
        self.assertEqual(room["capacity_provenance"], "REAL")
        self.assertEqual(room["capacity_verification"], "UNKNOWN")
        self.assertEqual(converted["policies"]["verification"], "VERIFIED")

    @requires_legacy_inputs
    def test_only_the_legacy_adapter_interprets_allied_only(self):
        dataset = deepcopy(self.university_b["dataset"])
        period = dataset["calendar"]["periods"][0]
        del period["allowed_group_tags"]
        period["eligibility"] = "ALLIED_ONLY"
        inputs = build_inputs_from_profile(dataset, self.university_b["policies"])
        self.assertFalse(inputs.calendar.slots[period["id"]].allowed_group_tags)
        with self.assertRaisesRegex(SchemaError, "eligibility.*allowed_group_tags"):
            validate_canonical_dataset(dataset)

        bahria = self.bahria["dataset"]
        self.assertTrue(any("ALLIED" in slot["allowed_group_tags"] for slot in bahria["calendar"]["periods"]))
        self.assertTrue(all("eligibility" not in slot for slot in bahria["calendar"]["periods"]))

    def test_missing_required_field_is_rejected(self):
        dataset = deepcopy(self.university_b["dataset"])
        del dataset["teachers"][0]["identity"]
        with self.assertRaises(SchemaError):
            validate_canonical_dataset(dataset)

    def test_invalid_verification_value_is_rejected(self):
        dataset = deepcopy(self.university_b["dataset"])
        dataset["rooms"][0]["verification"] = "REAL"
        with self.assertRaises(SchemaError):
            validate_canonical_dataset(dataset)

    def test_unknown_reference_is_rejected(self):
        dataset = deepcopy(self.university_b["dataset"])
        dataset["offerings"][0]["group_id"] = "GROUP-MISSING"
        with self.assertRaises(SchemaError):
            validate_canonical_dataset(dataset)

    def test_missing_room_policy_is_rejected(self):
        policies = deepcopy(self.university_b["policies"])
        del policies["room_type_by_component"]["LAB"]
        with self.assertRaises(SchemaError):
            validate_policies(policies, component_types={"LECTURE", "LAB"})

    def test_non_boolean_closure_flag_is_rejected(self):
        dataset = deepcopy(self.university_b["dataset"])
        dataset["calendar"]["closures"] = [{
            "id": "test-closure",
            "kind": "EVENT",
            "weekday": "Fri",
            "start": "12:00",
            "end": "13:00",
            "hard": "yes",
            "provenance": "SYNTHETIC",
            "verification": "VERIFIED",
        }]
        with self.assertRaises(SchemaError):
            validate_canonical_dataset(dataset)

    def test_canonical_curriculum_uses_explicit_semester_not_the_label(self):
        # Labels deliberately do not contain a semester word.  The loader must
        # still resolve the explicit semester value.
        dataset = deepcopy(self.university_b["dataset"])
        for group in dataset["groups"]:
            group["label"] = "Cohort Alpha"
        actual = load_canonical_dataset(dataset)
        self.assertEqual(actual.sections["GROUP-A"].semester_number, 3)
        self.assertEqual(actual.sections["GROUP-A"].programme_id, "BSIT")
        self.assertEqual(actual.sections["GROUP-A"].curriculum_version_id, "BSIT-2027")

    def test_group_without_a_curriculum_or_programme_can_omit_semester(self):
        dataset = deepcopy(self.university_b["dataset"])
        for field in ("semester", "programme_id", "curriculum_version_id"):
            del dataset["groups"][1][field]
        actual = load_canonical_dataset(dataset)
        self.assertIsNone(actual.sections["GROUP-B"].semester_number)


if __name__ == "__main__":
    unittest.main()

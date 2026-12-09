"""Persistent-profile lifecycle tests: first launch, selection, switching, repairs."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from backend.profiles import (
    ProfileCorruptError,
    ProfileError,
    ProfileStore,
    ProtectedProfileError,
)
from backend.profiles import store as profile_storage
from backend.scheduler.constraints import ValidationStatus
from backend.scheduler.curriculum import compare_semester, load_canonical_dataset
from backend.scheduler.initial_timetable import ConstructionStatus, construct_initial_timetable
from tests._legacy_inputs import HAS_LEGACY_INPUTS, requires_legacy_inputs


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "university-b"
BAHRIA = "bahria-university/fall-2026"
UNIVERSITY_B = "university-b/spring-2027"


def fixture_document(name):
    return json.loads((FIXTURE / name).read_text(encoding="utf-8"))


def run_profile(loaded):
    return construct_initial_timetable(loaded.scheduling_inputs())


class ProfileStoreTests(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.root = Path(self._temporary.name) / "profiles"
        self.store = ProfileStore(self.root)
        self.store.initialize(seed_default=HAS_LEGACY_INPUTS)

    def _import_university_b(self):
        return self.store.import_profile(
            "university-b/spring-2027",
            dataset=fixture_document("dataset.json"),
            policies=fixture_document("policies.json"),
            curriculum=fixture_document("curriculum.json"),
            import_record={
                "adapter": "university-b-fixture",
                "source_manifest": [{"id": "fixture", "sha256": "0" * 64}],
            },
            is_default=False,
        )

    def _replace_saved_payload(self, profile_id, key, document):
        loaded = self.store.load(profile_id)
        manifest = deepcopy(loaded.profile)
        data = json.dumps(document).encode("utf-8")
        (loaded.directory / manifest["files"][key]).write_bytes(data)
        manifest["checksums"][key] = sha256(data).hexdigest()
        (loaded.directory / "profile.json").write_text(json.dumps(manifest), encoding="utf-8")

    def _correct_capacity(self, new_capacity):
        dataset = deepcopy(self.store.load(BAHRIA).dataset)
        room = next(row for row in dataset["rooms"] if row["code"] == "F2")
        room["capacity"] = new_capacity
        return self.store.save_correction(BAHRIA, dataset=dataset, note=f"F2 capacity: {new_capacity}")

    @requires_legacy_inputs
    def test_first_launch_materializes_default_bahria_without_any_prompt(self):
        profiles = self.store.list_profiles()
        self.assertEqual([profile.profile_id for profile in profiles], ["bahria-university/fall-2026"])
        self.assertTrue(profiles[0].is_default)
        self.assertEqual(self.store.active_profile_id(), "bahria-university/fall-2026")

        loaded = self.store.load("bahria-university/fall-2026")
        self.assertEqual(loaded.institution["name"], "Bahria University")
        self.assertEqual(loaded.term["label"], "Fall 2026")
        self.assertEqual(loaded.programmes, ("BSCS",))
        self.assertEqual(loaded.curriculum_versions, ("BSCS-OFFICIAL-2026",))

    @requires_legacy_inputs
    def test_saved_profile_round_trip_keeps_the_132_meeting_result(self):
        before = self.store.load("bahria-university/fall-2026")
        first = run_profile(before)
        reopened = ProfileStore(self.root)
        reopened.initialize()
        after = reopened.load("bahria-university/fall-2026")
        second = run_profile(after)

        self.assertEqual(first.status, ConstructionStatus.COMPLETE)
        self.assertEqual((first.required_meetings, first.scheduled_meetings), (132, 132))
        self.assertEqual(first.validation.status, ValidationStatus.FEASIBLE_PROVISIONAL)
        self.assertFalse(first.hard_violations)
        self.assertEqual(len(first.mandatory_corrections), 2)
        self.assertEqual(first.meetings, second.meetings)
        self.assertEqual(first.mandatory_corrections, second.mandatory_corrections)
        self.assertEqual([change.after for change in second.mandatory_corrections], ["F2", "F2"])
        legacy = json.loads((ROOT / "data" / "fall-2026.real.json").read_text(encoding="utf-8"))
        sessions_per_offering = Counter(row["offering_id"] for row in legacy["observed_sessions"])
        expected = Counter(
            f"{offering_id}/{index}"
            for offering_id, count in sessions_per_offering.items() for index in range(1, count + 1)
        )
        self.assertEqual(Counter(meeting.block_id for meeting in second.meetings), expected)

    @requires_legacy_inputs
    def test_normal_run_needs_only_programme_semester_and_section(self):
        loaded, group = self.store.select_active("BSCS", 5, "SEC-059")
        self.assertEqual(group["id"], "SEC-059")
        self.assertEqual(group["semester"], 5)

        state = self.store.app_state()
        self.assertEqual(state["active_profile_id"], "bahria-university/fall-2026")
        self.assertEqual(
            state["last_selection"],
            {
                "profile_id": "bahria-university/fall-2026",
                "programme_id": "BSCS",
                "curriculum_version_id": "BSCS-OFFICIAL-2026",
                "semester": 5,
                "section_id": "SEC-059",
            },
        )
        self.assertEqual(loaded.profile_id, "bahria-university/fall-2026")

    @requires_legacy_inputs
    def test_selection_state_survives_reopening_the_application(self):
        self.store.select("bahria-university/fall-2026", "BSCS", 5, "SEC-059")
        reopened = ProfileStore(self.root)
        reopened.initialize()
        self.assertEqual(reopened.active_profile_id(), "bahria-university/fall-2026")
        self.assertEqual(reopened.last_selection()["section_id"], "SEC-059")

    @requires_legacy_inputs
    def test_select_rejects_a_section_from_another_semester(self):
        with self.assertRaises(ProfileError):
            self.store.select("bahria-university/fall-2026", "BSCS", 6, "SEC-059")

    @requires_legacy_inputs
    def test_corrections_create_a_revision_with_an_audit_note(self):
        loaded = self.store.load("bahria-university/fall-2026")
        before = loaded.revision
        corrected = deepcopy(loaded.dataset)
        summary = self.store.save_correction(
            "bahria-university/fall-2026",
            dataset=corrected,
            note="Confirmed room capacity after facilities review.",
        )
        self.assertEqual(summary.revision, before + 1)
        reloaded = self.store.load("bahria-university/fall-2026")
        self.assertEqual(reloaded.revision, before + 1)
        notes = [entry["note"] for entry in reloaded.import_record["revisions"]]
        self.assertIn("Confirmed room capacity after facilities review.", notes)

    @requires_legacy_inputs
    def test_interrupted_save_leaves_the_active_revision_and_ignores_unpublished_bundles(self):
        original = self.store.load(BAHRIA)
        pointer = original.directory / "profile.json"
        original_pointer = pointer.read_bytes()
        atomic_write = profile_storage._atomic_write
        for filename in ("policies.json", "profile.json"):
            with self.subTest(interrupted_at=filename):
                def interrupt(path, data):
                    if path.name == filename:
                        raise OSError("simulated interrupted save")
                    atomic_write(path, data)

                with patch.object(profile_storage, "_atomic_write", side_effect=interrupt):
                    with self.assertRaisesRegex(ProfileError, "simulated interrupted save"):
                        self._correct_capacity(46)
                reopened = ProfileStore(self.root)
                reopened.initialize()
                self.assertEqual(pointer.read_bytes(), original_pointer)
                self.assertEqual(reopened.load(BAHRIA).dataset, original.dataset)
                self.assertEqual(reopened.recover(BAHRIA).revision, original.revision)

        # The second failure occurred after archiving revision 1 but before
        # publishing revision 2. Even if the pointer is lost, only 1 is recoverable.
        pointer.unlink()
        reopened = ProfileStore(self.root)
        reopened.initialize()
        self.assertEqual(reopened.active_profile_id(), BAHRIA)
        self.assertEqual(reopened.recover(BAHRIA).revision, 3)
        self.assertEqual(reopened.load(BAHRIA).dataset, original.dataset)

    @requires_legacy_inputs
    def test_the_entire_staged_bundle_is_validated_before_publication(self):
        original = self.store.load(BAHRIA)
        atomic_write = profile_storage._atomic_write

        def damage_staged_policies(path, data):
            atomic_write(path, data + b"\n" if path.name == "policies.json" else data)

        with patch.object(profile_storage, "_atomic_write", side_effect=damage_staged_policies):
            with self.assertRaisesRegex(ProfileCorruptError, "policies.json: checksum mismatch"):
                self._correct_capacity(46)
        reloaded = ProfileStore(self.root).load(BAHRIA)
        self.assertEqual(reloaded.profile, original.profile)
        self.assertEqual(reloaded.import_record, original.import_record)

    @requires_legacy_inputs
    def test_recovery_restores_the_latest_valid_snapshot_and_preserves_its_audit(self):
        self._correct_capacity(46)
        revision_two = self.store.load(BAHRIA)
        self._correct_capacity(47)
        revision_three = self.store.load(BAHRIA)
        self.assertEqual((revision_two.directory / "revisions/2.json").exists(), True)
        active_dataset = revision_three.directory / revision_three.profile["files"]["dataset"]
        active_dataset.write_text("{broken", encoding="utf-8")

        reopened = ProfileStore(self.root)
        with self.assertRaises(ProfileCorruptError):
            reopened.load(BAHRIA)
        self.assertEqual(reopened.recover(BAHRIA).revision, 4)
        recovered = reopened.load(BAHRIA)
        self.assertEqual(recovered.scheduling_inputs().rooms["F2"].capacity, 46)
        self.assertEqual([row["note"] for row in recovered.import_record["revisions"]], [
            "F2 capacity: 46", "Recovered from revision 2.",
        ])
        self.assertTrue(recovered.is_default)

        # If the latest archive is also damaged, use the next valid one.
        (revision_two.directory / revision_two.profile["files"]["dataset"]).write_text("{}", encoding="utf-8")
        (recovered.directory / "profile.json").write_text("{broken", encoding="utf-8")
        self.assertEqual(ProfileStore(self.root).recover(BAHRIA).revision, 5)
        self.assertEqual(reopened.load(BAHRIA).scheduling_inputs().rooms["F2"].capacity, 45)

    @requires_legacy_inputs
    def test_concurrent_corrections_keep_each_revised_document_and_audit_note(self):
        original = self.store.load(BAHRIA)
        policies = {**original.policies, "preferred_rooms": ["B2"]}
        with ThreadPoolExecutor(max_workers=2) as workers:
            capacity = workers.submit(self._correct_capacity, 46)
            preference = workers.submit(
                ProfileStore(self.root).save_correction,
                BAHRIA, policies=policies, note="B2 preference",
            )
            self.assertEqual({capacity.result().revision, preference.result().revision}, {2, 3})
        loaded = ProfileStore(self.root).load(BAHRIA)
        self.assertEqual(loaded.scheduling_inputs().preferred_rooms, ("B2",))
        self.assertEqual(loaded.scheduling_inputs().rooms["F2"].capacity, 46)
        self.assertEqual({entry["note"] for entry in loaded.import_record["revisions"]}, {
            "F2 capacity: 46", "B2 preference",
        })

    @requires_legacy_inputs
    def test_active_default_profile_cannot_be_deleted(self):
        with self.assertRaises(ProtectedProfileError):
            self.store.delete("bahria-university/fall-2026")
        self.assertEqual(len(self.store.list_profiles()), 1)

    @requires_legacy_inputs
    def test_second_institution_switches_without_bahria_leakage(self):
        self._import_university_b()
        self.assertEqual(len(self.store.list_profiles()), 2)
        # Bahria remains the default while the second profile is activated.
        self.store.activate("university-b/spring-2027")
        self.assertEqual(self.store.active_profile_id(), "university-b/spring-2027")

        loaded, group = self.store.select("university-b/spring-2027", "BSIT", 3, "GROUP-A")
        self.assertEqual(group["label"], "Year 2 Term 1 - Section A")
        self.assertTrue(all(row["semester"] is not None for row in loaded.dataset["groups"]))
        self.assertEqual({row["programme_id"] for row in loaded.dataset["groups"]}, {"BSIT"})

        forbidden = ("bahria", "allied", "f2", "sec-", "csc ", "isl 111", "friday prayer")
        for name in ("dataset.json", "policies.json", "curriculum.json"):
            text = (loaded.directory / name).read_text(encoding="utf-8").lower()
            for token in forbidden:
                self.assertNotIn(token, text, f"{token!r} leaked into {name}")

        result = run_profile(loaded)
        self.assertEqual(result.status, ConstructionStatus.COMPLETE)
        self.assertEqual((result.required_meetings, result.scheduled_meetings), (3, 3))
        self.assertFalse(result.hard_violations)
        # The two-period lecture block is placed on the 90-minute grid.
        lecture = next(meeting for meeting in result.meetings if meeting.offering_id == "O-LEC-A")
        self.assertTrue(lecture.start_slot_id.startswith(("Mon", "Tue", "Wed", "Thu")))
        # No Bahria rooms or tags are reachable from the second profile.
        self.assertNotIn("F2", loaded.scheduling_inputs().rooms)

        roadmap = loaded.roadmap()
        comparison = compare_semester(
            roadmap, "BSIT", "BSIT-2027", 3,
            load_canonical_dataset(loaded.dataset), "GROUP-A",
        )
        self.assertEqual(len(comparison.matched), 2)
        self.assertEqual(len(comparison.missing), 1)

        # Switching back restores the untouched Bahria profile.
        self.store.activate("bahria-university/fall-2026")
        bahria = self.store.load("bahria-university/fall-2026")
        self.assertEqual(run_profile(bahria).scheduled_meetings, 132)

    def test_second_institution_restarts_without_seed_and_applies_its_room_and_calendar_rules(self):
        standalone = self.root.parent / "standalone"
        dataset = fixture_document("dataset.json")
        lecture_hall = next(room for room in dataset["rooms"] if room["code"] == "HALL-1")
        dataset["rooms"].append({**lecture_hall, "code": "A-LECTURE"})
        dataset["calendar"]["closures"].append({
            "id": "LOCAL-CLOSURE", "kind": "EVENT", "weekday": "Mon", "start": "09:00", "end": "12:10",
            "hard": True, "provenance": "SYNTHETIC", "verification": "VERIFIED",
        })
        with patch.object(profile_storage, "legacy_to_canonical", side_effect=AssertionError("seed was read")):
            store = ProfileStore(standalone)
            store.initialize(seed_default=False)
            store.import_profile(
                UNIVERSITY_B, dataset=dataset, policies=fixture_document("policies.json"),
                curriculum=fixture_document("curriculum.json"),
            )
            reopened = ProfileStore(standalone)
            reopened.initialize()
            loaded, _ = reopened.select_active("BSIT", 3, "GROUP-A")
        self.assertEqual(loaded.profile_id, UNIVERSITY_B)
        self.assertEqual([profile.profile_id for profile in reopened.list_profiles()], [UNIVERSITY_B])
        result = run_profile(loaded)
        self.assertEqual((result.scheduled_meetings, result.required_meetings), (3, 3))
        self.assertFalse(result.hard_violations)
        meetings = {meeting.offering_id: meeting for meeting in result.meetings}
        first_lecture = meetings["O-LEC-A"]
        self.assertEqual((first_lecture.start_slot_id, first_lecture.room_code), ("Tue-09:00", "HALL-1"))
        self.assertEqual(meetings["O-LEC-B"].start_slot_id, "Mon-13:00")  # Group with the EVENING tag.

    @requires_legacy_inputs
    def test_non_default_profile_can_be_deleted_and_active_moves_to_default(self):
        self._import_university_b()
        self.store.activate("university-b/spring-2027")
        self.store.delete("university-b/spring-2027")
        self.assertEqual([profile.profile_id for profile in self.store.list_profiles()], ["bahria-university/fall-2026"])
        self.assertEqual(self.store.active_profile_id(), "bahria-university/fall-2026")

    @requires_legacy_inputs
    def test_checksum_mismatch_is_refused_with_a_repair_message(self):
        directory = self.store._profile_directory("bahria-university/fall-2026")
        dataset_path = directory / "dataset.json"
        dataset_path.write_text(dataset_path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        with self.assertRaises(ProfileCorruptError) as raised:
            self.store.load("bahria-university/fall-2026")
        self.assertIn("repair", str(raised.exception).lower())

    @requires_legacy_inputs
    def test_corrupt_json_is_refused(self):
        directory = self.store._profile_directory("bahria-university/fall-2026")
        (directory / "dataset.json").write_text("{not json", encoding="utf-8")
        with self.assertRaises(ProfileCorruptError):
            self.store.load("bahria-university/fall-2026")

    @requires_legacy_inputs
    def test_seed_is_idempotent(self):
        before = self.store.list_profiles()
        self.store.seed_default_bahria()
        self.assertEqual(self.store.list_profiles(), before)

    def test_import_rejects_a_profile_id_that_disagrees_with_the_dataset(self):
        with self.assertRaises(ProfileError):
            self.store.import_profile(
                "university-b/fall-2026",
                dataset=fixture_document("dataset.json"),
                policies=fixture_document("policies.json"),
                curriculum=fixture_document("curriculum.json"),
            )

    def test_curricular_groups_require_an_explicit_semester_at_import_and_load(self):
        dataset = fixture_document("dataset.json")
        del dataset["groups"][1]["semester"]
        with self.assertRaisesRegex(ProfileError, r"dataset\.groups\[1\]\.semester"):
            self.store.import_profile(
                UNIVERSITY_B, dataset=dataset, policies=fixture_document("policies.json"),
                curriculum=fixture_document("curriculum.json"),
            )
        self._import_university_b()
        self.store.activate(UNIVERSITY_B)
        self._replace_saved_payload(UNIVERSITY_B, "dataset", dataset)
        with self.assertRaisesRegex(ProfileCorruptError, r"dataset\.groups\[1\]\.semester"):
            self.store.select_active("BSIT", 3, "GROUP-A")

    def test_import_and_correction_reject_missing_or_mismatched_curriculum_term_id(self):
        dataset = fixture_document("dataset.json")
        policies = fixture_document("policies.json")
        curriculum = fixture_document("curriculum.json")
        for term_id in (None, "other-term"):
            with self.subTest(term_id=term_id):
                invalid = {**curriculum, "term_id": term_id}
                with self.assertRaisesRegex(ProfileError, r"curriculum\.term_id.*spring-2027"):
                    self.store.import_profile(UNIVERSITY_B, dataset=dataset, policies=policies, curriculum=invalid)
        self._import_university_b()
        invalid = {**curriculum, "term_id": "other-term"}
        with self.assertRaisesRegex(ProfileError, r"curriculum\.term_id"):
            self.store.save_correction(UNIVERSITY_B, curriculum=invalid, note="Wrong curriculum term")
        dataset["term"]["id"] = "other-term"
        with self.assertRaisesRegex(ProfileError, r"dataset\.term\.id"):
            self.store.save_correction(UNIVERSITY_B, dataset=dataset, note="Wrong dataset term")
        self.assertEqual(self.store.load(UNIVERSITY_B).revision, 1)

    def test_saved_curriculum_and_manifest_term_mismatches_are_rejected_on_load(self):
        self._import_university_b()
        loaded = self.store.load(UNIVERSITY_B)
        self._replace_saved_payload(UNIVERSITY_B, "curriculum", {**loaded.curriculum, "term_id": "wrong-term"})
        with self.assertRaisesRegex(ProfileCorruptError, r"curriculum\.term_id"):
            self.store.load(UNIVERSITY_B)
        manifest = self.store.get_profile(UNIVERSITY_B)
        manifest["term"]["id"] = "wrong-term"
        (loaded.directory / "profile.json").write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(ProfileCorruptError, r"profile\.term\.id"):
            self.store.load(UNIVERSITY_B)

    def test_missing_curriculum_semester_or_invalid_calendar_fails_before_scheduling(self):
        self._import_university_b()
        loaded = self.store.load(UNIVERSITY_B)
        dataset = deepcopy(loaded.dataset)
        dataset["groups"][1]["semester"] = 9
        with self.assertRaisesRegex(ProfileError, "Semester 9 is not in BSIT-2027"):
            self.store.save_correction(UNIVERSITY_B, dataset=dataset, note="Invalid curriculum semester")
        dataset = deepcopy(loaded.dataset)
        dataset["calendar"]["periods"][0]["start"] = "bad time"
        with self.assertRaisesRegex(ProfileError, "scheduling inputs"):
            self.store.save_correction(UNIVERSITY_B, dataset=dataset, note="Invalid time")
        self.assertEqual(self.store.load(UNIVERSITY_B).revision, 1)

    @requires_legacy_inputs
    def test_older_flat_profile_is_read_and_archived_without_changing_its_original_files(self):
        loaded = self.store.load(BAHRIA)
        dataset = deepcopy(loaded.dataset)
        allied = next(group for group in dataset["groups"] if "ALLIED" in group["tags"])
        allied["curriculum_version_id"] = "BSCS-OFFICIAL-2026"
        curriculum = {key: value for key, value in loaded.curriculum.items() if key not in {"term_id", "institution_id"}}
        manifest = deepcopy(loaded.profile)
        manifest["schema_version"] = "1.0"
        for key, document in (("dataset", dataset), ("curriculum", curriculum)):
            data = json.dumps(document).encode("utf-8")
            (loaded.directory / manifest["files"][key]).write_bytes(data)
            manifest["checksums"][key] = sha256(data).hexdigest()
        (loaded.directory / "profile.json").write_text(json.dumps(manifest), encoding="utf-8")

        reopened = ProfileStore(self.root)
        legacy = reopened.load(BAHRIA)
        self.assertEqual(legacy.curriculum["term_id"], "fall-2026")
        self.assertEqual(run_profile(legacy).scheduled_meetings, 132)
        reopened.save_correction(BAHRIA, note="Upgrade storage")
        newest = reopened.load(BAHRIA)
        self.assertEqual(newest.profile["schema_version"], "1.1")
        self.assertEqual(newest.curriculum["term_id"], "fall-2026")
        self.assertEqual(json.loads((loaded.directory / "revisions/1.json").read_text(encoding="utf-8")), manifest)
        for key in ("dataset", "curriculum"):
            original_data = (loaded.directory / manifest["files"][key]).read_bytes()
            self.assertEqual(sha256(original_data).hexdigest(), manifest["checksums"][key])

    def test_unknown_profile_is_reported_clearly(self):
        with self.assertRaises(ProfileError):
            self.store.load("missing-university/fall-2026")

    @requires_legacy_inputs
    def test_set_default_moves_the_protection_to_the_new_profile(self):
        self._import_university_b()
        self.store.set_default("university-b/spring-2027")
        defaults = [profile.profile_id for profile in self.store.list_profiles() if profile.is_default]
        self.assertEqual(defaults, ["university-b/spring-2027"])
        self.assertEqual(self.store.active_profile_id(), "university-b/spring-2027")
        # The old default is no longer protected.
        self.store.delete("bahria-university/fall-2026")
        self.assertEqual(len(self.store.list_profiles()), 1)
        with self.assertRaises(ProtectedProfileError):
            self.store.delete("university-b/spring-2027")


if __name__ == "__main__":
    unittest.main()

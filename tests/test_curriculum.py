"""Tests for the permanent curriculum roadmap and its offering comparison."""

from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from backend.adapters.bahria import legacy_to_canonical
from backend.scheduler.curriculum import (
    ActualOffering,
    ActualSemesterData,
    compare_semester,
    get_semester,
    load_actual_dataset,
    load_canonical_dataset,
    load_roadmap,
    normalize_course_code,
)
from tests._legacy_inputs import requires_legacy_inputs


DATA = Path(__file__).resolve().parents[1] / "data"
ROADMAP = DATA / "curriculum" / "bscs-roadmap.official-2026.json"
REAL = DATA / "fall-2026.real.json"


@requires_legacy_inputs
class CurriculumRoadmapTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.roadmap = load_roadmap(ROADMAP)
        cls.actual = load_actual_dataset(REAL)
        cls.version_id = "BSCS-OFFICIAL-2026"

    def comparison(self, semester, section):
        return compare_semester(
            self.roadmap, "BSCS", self.version_id, semester, self.actual, section,
        )

    def test_source_metadata_and_versioned_programme_are_present(self):
        source = self.roadmap.source
        self.assertEqual(source["retrieved_at"], "2026-12-08")
        self.assertIn("pageContentId=4688", source["url"])
        version = self.roadmap.programmes["BSCS"].versions[self.version_id]
        self.assertEqual(version.total_credit_hours, 133)
        self.assertEqual(len(version.semesters), 8)
        self.assertEqual(sum(s.credit_hours for s in version.semesters.values()), 133)

    def test_fifth_semester_components_are_separate_and_complete(self):
        semester = get_semester(self.roadmap, "BSCS", self.version_id, 5)
        self.assertEqual(semester.credit_hours, 17)
        courses = {course.course_code: course for course in semester.courses}
        self.assertEqual(set(courses), {
            "CSC 320", "CSL 320", "CSC 315", "CSC 321", "CSC 327",
            "CSL 327", "CSC 412", "CSL 411", "ISL 111",
        })
        self.assertEqual(
            (courses["CSC 320"].component_type, courses["CSC 320"].theory_credit_hours,
             courses["CSC 320"].lab_credit_hours, courses["CSC 320"].credit_hours),
            ("LECTURE", 3, 0, 3),
        )
        self.assertEqual(
            (courses["CSL 320"].component_type, courses["CSL 320"].theory_credit_hours,
             courses["CSL 320"].lab_credit_hours, courses["CSL 320"].credit_hours),
            ("LAB", 0, 1, 1),
        )
        self.assertEqual(
            (courses["ISL 111"].component_type, courses["ISL 111"].contact_hours,
             courses["ISL 111"].credit_hours, courses["ISL 111"].prerequisites),
            ("CONTACT", 1, 0, ("ISL 110",)),
        )
        self.assertEqual(
            sum(course.credit_hours for course in semester.courses), 17,
        )

    def test_fifth_semester_actual_offerings_match_except_islamiyat(self):
        for section_id in ("SEC-059", "SEC-068"):
            with self.subTest(section_id=section_id):
                result = self.comparison(5, section_id)
                self.assertEqual(len(result.matched), 8)
                self.assertEqual([row.course_code for row in result.missing], ["ISL 111"])
                self.assertFalse(result.additional)
                self.assertFalse(result.elective_resolved)
                self.assertFalse(result.elective_unresolved)
                self.assertFalse(result.reviews)
                self.assertEqual(
                    {row.actual_course_code for row in result.matched},
                    {"CSC 320", "CSL 320", "CSC 315", "CSC 321",
                     "CSC 327", "CSL 327", "CSC 412", "CSL 411"},
                )

    def test_unknown_actual_offering_is_flagged_for_review(self):
        extra = ActualOffering(
            "X-999", "SEC-059", "CSC 999", "Unlisted Course", "LECTURE", 3, "T999",
        )
        modified = ActualSemesterData(self.actual.sections, (*self.actual.offerings, extra))
        result = compare_semester(
            self.roadmap, "BSCS", self.version_id, 5, modified, "SEC-059",
        )
        self.assertEqual([row.actual_offering_id for row in result.additional], ["X-999"])
        self.assertEqual(len(result.matched), 8)

    def test_component_mismatch_is_reported(self):
        modified = ActualSemesterData(
            self.actual.sections,
            tuple(
                replace(row, component_type="LAB") if row.id == "O-066" else row
                for row in self.actual.offerings
            ),
        )
        result = compare_semester(
            self.roadmap, "BSCS", self.version_id, 5, modified, "SEC-059",
        )
        self.assertIn("COMPONENT_MISMATCH", {row.status for row in result.reviews})

    def test_credit_mismatch_is_reported(self):
        modified = ActualSemesterData(
            self.actual.sections,
            tuple(
                replace(row, credit_hours=4) if row.id == "O-066" else row
                for row in self.actual.offerings
            ),
        )
        result = compare_semester(
            self.roadmap, "BSCS", self.version_id, 5, modified, "SEC-059",
        )
        self.assertIn("CREDIT_MISMATCH", {row.status for row in result.reviews})

    def test_contact_requires_its_own_component_type_and_matching_credits(self):
        for component, credit_hours, mismatch in (
            ("LECTURE", 0, "COMPONENT_MISMATCH"),
            ("CONTACT", 1, "CREDIT_MISMATCH"),
            ("CONTACT", 0, None),
        ):
            with self.subTest(component=component, credit_hours=credit_hours):
                offering = ActualOffering(
                    "CONTACT-TEST", "SEC-059", "ISL 111", "Understanding Quran – IV",
                    component, credit_hours, "T001",
                )
                actual = ActualSemesterData(self.actual.sections, (*self.actual.offerings, offering))
                result = compare_semester(self.roadmap, "BSCS", self.version_id, 5, actual, "SEC-059")
                if mismatch is not None:
                    self.assertEqual([row.status for row in result.reviews], [mismatch])
                    self.assertEqual([row.course_code for row in result.missing], ["ISL 111"])
                    self.assertEqual([row.actual_offering_id for row in result.additional], [offering.id])
                else:
                    self.assertFalse(result.missing or result.additional or result.reviews)
                    self.assertIn(offering.id, {row.actual_offering_id for row in result.matched})

    def test_bahria_adapter_maps_legacy_contact_labels_and_lecture_rooms(self):
        dataset = json.loads(REAL.read_text(encoding="utf-8"))
        settings = json.loads((DATA / "scheduling-assumptions.json").read_text(encoding="utf-8"))
        dataset["course_variants"].append({
            "id": "CONTACT-COMPONENT", "code": "ISL-111", "title": "Understanding Quran – IV",
            "type": "LECTURE", "credit_hours": 1,
        })
        dataset["offerings"].append({
            "id": "CONTACT-OFFERING", "course_variant_id": "CONTACT-COMPONENT",
            "attendance_group_id": "SEC-059", "teacher_label_id": "T001",
        })
        settings["contact_requirements"].append({"offering_id": "CONTACT-OFFERING", "session_lengths_periods": [1]})
        converted = legacy_to_canonical(dataset, settings)
        canonical = load_canonical_dataset(converted["dataset"])
        with TemporaryDirectory() as temporary:
            source = Path(temporary) / "legacy.json"
            source.write_text(json.dumps(dataset), encoding="utf-8")
            legacy = load_actual_dataset(source)
        for actual in (canonical, legacy):
            offering = next(row for row in actual.offerings if row.id == "CONTACT-OFFERING")
            self.assertEqual((offering.component_type, offering.credit_hours), ("CONTACT", 0))
            result = compare_semester(self.roadmap, "BSCS", self.version_id, 5, actual, "SEC-059")
            self.assertFalse(result.missing or result.reviews)
        self.assertEqual(converted["policies"]["room_type_by_component"]["CONTACT"], ["LECTURE"])

    def test_elective_placeholder_resolves_from_actual_offering(self):
        result = self.comparison(4, "SEC-050")
        self.assertEqual(len(result.elective_resolved), 1)
        resolved, = result.elective_resolved
        self.assertEqual(resolved.actual_course_code, "BES 103")
        self.assertEqual([row.course_code for row in result.missing], ["ISL 110"])
        self.assertFalse(result.additional)

    def test_ambiguous_elective_is_reported_not_guessed(self):
        result = self.comparison(8, "SEC-105")
        ambiguous = [row for row in result.elective_unresolved if row.status == "ELECTIVE_AMBIGUOUS"]
        self.assertEqual(len(ambiguous), 1)
        self.assertEqual(ambiguous[0].title, "Elective 7")
        self.assertEqual(ambiguous[0].actual_offering_id, "O-111, O-112")


class CourseCodeTests(unittest.TestCase):
    def test_course_code_normalization_handles_workbook_punctuation(self):
        self.assertEqual(normalize_course_code("CEN-122"), normalize_course_code("CEN 122"))
        self.assertEqual(normalize_course_code("GSC-121"), "GSC121")


if __name__ == "__main__":
    unittest.main()

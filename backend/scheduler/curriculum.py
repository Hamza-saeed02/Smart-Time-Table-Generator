"""Read-only curriculum roadmap loading and semester-offering comparison.

The roadmap is a permanent project dataset.  The workbook-derived dataset remains
the source of actual sections, offerings, teachers, rooms, and observed sessions.
No timetable placement or teacher assignment is created here.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
import json
from pathlib import Path
import re
from types import MappingProxyType

from .schema import offering_members, validate_canonical_dataset


_CODE_STRIP = re.compile(r"[^A-Z0-9]+")


@dataclass(frozen=True)
class RoadmapCourse:
    id: str
    source_order: int
    course_code: str | None
    title: str
    component_type: str
    theory_credit_hours: int | None
    lab_credit_hours: int
    contact_hours: int | None
    credit_hours: int
    prerequisites: tuple[str, ...]
    is_elective: bool
    elective_placeholder_id: str | None
    elective_pool: str | None
    alternative_components: tuple[Mapping[str, int], ...]
    notes: tuple[str, ...]


@dataclass(frozen=True)
class SemesterRoadmap:
    number: int
    label: str
    credit_hours: int
    courses: tuple[RoadmapCourse, ...]

    @property
    def fixed_courses(self) -> tuple[RoadmapCourse, ...]:
        return tuple(course for course in self.courses if not course.is_elective)

    @property
    def elective_courses(self) -> tuple[RoadmapCourse, ...]:
        return tuple(course for course in self.courses if course.is_elective)


@dataclass(frozen=True)
class CurriculumVersion:
    id: str
    programme_id: str
    label: str
    status: str
    source_url: str
    retrieved_at: str
    total_credit_hours: int
    semesters: Mapping[int, SemesterRoadmap]
    elective_pools: Mapping[str, Mapping[str, object]]
    unresolved_differences: tuple[Mapping[str, object], ...]


@dataclass(frozen=True)
class Programme:
    id: str
    name: str
    versions: Mapping[str, CurriculumVersion]


@dataclass(frozen=True)
class CurriculumRoadmap:
    schema_version: str
    dataset: str
    source: Mapping[str, object]
    programmes: Mapping[str, Programme]


@dataclass(frozen=True)
class ActualSection:
    id: str
    label: str
    semester_number: int | None
    programme_id: str | None = None
    curriculum_version_id: str | None = None


@dataclass(frozen=True)
class ActualOffering:
    id: str
    section_id: str
    course_code: str
    title: str
    component_type: str
    credit_hours: int
    teacher_label_id: str
    component_id: str | None = None
    elective_placeholder_id: str | None = None
    elective_pool: str | None = None
    teacher_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class ActualSemesterData:
    sections: Mapping[str, ActualSection]
    offerings: tuple[ActualOffering, ...]


@dataclass(frozen=True)
class CourseComparison:
    status: str
    roadmap_course_id: str | None
    course_code: str | None
    title: str
    component_type: str | None
    credit_hours: int | None
    actual_offering_id: str | None = None
    actual_course_code: str | None = None
    actual_title: str | None = None
    detail: str | None = None


@dataclass(frozen=True)
class CurriculumComparison:
    programme_id: str
    version_id: str
    semester_number: int
    section_id: str
    section_label: str
    matched: tuple[CourseComparison, ...]
    missing: tuple[CourseComparison, ...]
    additional: tuple[CourseComparison, ...]
    elective_resolved: tuple[CourseComparison, ...]
    elective_unresolved: tuple[CourseComparison, ...]
    reviews: tuple[CourseComparison, ...]
    title_variants: tuple[CourseComparison, ...]

    @property
    def missing_count(self) -> int:
        return len(self.missing)

    @property
    def additional_count(self) -> int:
        return len(self.additional)


def _course(record):
    course_id = record["id"]
    for key in ("title", "component_type"):
        if not isinstance(record[key], str) or not record[key]:
            raise ValueError(f"Curriculum course {course_id!r}: {key} must be a non-empty string")
    code = record.get("course_code")
    if code is not None and not isinstance(code, str):
        raise ValueError(f"Curriculum course {course_id!r}: course_code must be a string or null")
    credits = record["credit_hours"]
    if type(credits) is not int or credits < 0:
        raise ValueError(f"Curriculum course {course_id!r}: credit_hours must be a non-negative integer")
    alternatives = tuple(record.get("alternative_components", ()))
    for alternative in alternatives:
        allowed_credits = alternative.get("credit_hours") if isinstance(alternative, Mapping) else None
        if type(allowed_credits) is not int or allowed_credits < 0:
            raise ValueError(f"Curriculum course {course_id!r}: each alternative requires non-negative credit_hours")
    is_elective = record["is_elective"]
    placeholder = record.get("elective_placeholder_id")
    if type(is_elective) is not bool or (is_elective and (not isinstance(placeholder, str) or not placeholder)):
        raise ValueError(f"Curriculum course {course_id!r}: electives require an explicit placeholder ID")
    return RoadmapCourse(
        course_id,
        record["source_order"],
        code,
        record["title"],
        record["component_type"],
        record.get("theory_credit_hours"),
        record["lab_credit_hours"],
        record.get("contact_hours"),
        credits,
        tuple(record.get("prerequisites", ())),
        is_elective,
        placeholder,
        record.get("elective_pool"),
        alternatives,
        tuple(record.get("notes", ())),
    )


def roadmap_from_document(document: Mapping) -> CurriculumRoadmap:
    """Build a roadmap from an already-loaded JSON document."""
    programmes = {}
    for programme_record in document["programmes"]:
        programme_id = programme_record["id"]
        if not isinstance(programme_id, str) or not programme_id or programme_id in programmes:
            raise ValueError(f"Invalid or duplicate curriculum programme ID {programme_id!r}")
        versions = {}
        for version_record in programme_record["versions"]:
            version_id = version_record["id"]
            if not isinstance(version_id, str) or not version_id or version_id in versions:
                raise ValueError(f"Invalid or duplicate curriculum version ID {version_id!r} in {programme_id}")
            semesters = {}
            for semester_record in version_record["semesters"]:
                courses = tuple(_course(row) for row in semester_record["courses"])
                semester = SemesterRoadmap(
                    semester_record["number"], semester_record["label"],
                    semester_record["credit_hours"], courses,
                )
                if type(semester.number) is not int or semester.number < 0:
                    raise ValueError(f"Invalid semester number {semester.number!r} in {version_id}")
                if semester.number in semesters:
                    raise ValueError(f"Duplicate semester {semester.number} in {version_record['id']}")
                semesters[semester.number] = semester
            version = CurriculumVersion(
                version_id, programme_id, version_record["label"],
                version_record["status"], version_record["source_url"], version_record["retrieved_at"],
                version_record["total_credit_hours"], MappingProxyType(semesters),
                MappingProxyType(version_record.get("elective_pools", {})),
                tuple(version_record.get("unresolved_differences", ())),
            )
            versions[version.id] = version
        programmes[programme_id] = Programme(
            programme_id, programme_record["name"], MappingProxyType(versions),
        )
    return CurriculumRoadmap(
        document["schema_version"], document["dataset"], MappingProxyType(document["source"]),
        MappingProxyType(programmes),
    )


def load_roadmap(path: str | Path) -> CurriculumRoadmap:
    return roadmap_from_document(json.loads(Path(path).read_text(encoding="utf-8")))


def load_canonical_dataset(document: Mapping) -> ActualSemesterData:
    """Read explicit sections and offerings without interpreting labels or titles."""
    validate_canonical_dataset(document)
    return _actual_from_records(document)


def _actual_from_records(document: Mapping) -> ActualSemesterData:
    sections = {}
    for record in document["groups"]:
        sections[record["id"]] = ActualSection(
            record["id"], record.get("label", record["id"]), record.get("semester"),
            record.get("programme_id"), record.get("curriculum_version_id"),
        )
    offerings = []
    for record in document["offerings"]:
        elective = record.get("elective") or {}
        teachers = offering_members(record, "teacher")
        for group_id in offering_members(record, "group"):
            offerings.append(ActualOffering(
                record["id"], group_id, record["course_code"], record["title"],
                record["component_type"], record["credit_hours"], teachers[0],
                record.get("component_id"), elective.get("placeholder_id"), elective.get("pool"), teachers,
            ))
    return ActualSemesterData(MappingProxyType(sections), tuple(offerings))


def load_actual_dataset(path: str | Path) -> ActualSemesterData:
    """Compatibility loader for a legacy workbook-derived dataset."""
    from backend.adapters.bahria import legacy_curriculum_records

    document = json.loads(Path(path).read_text(encoding="utf-8"))
    return _actual_from_records(legacy_curriculum_records(document))


def get_version(roadmap: CurriculumRoadmap, programme_id: str, version_id: str) -> CurriculumVersion:
    try:
        return roadmap.programmes[programme_id].versions[version_id]
    except KeyError as error:
        raise ValueError(f"Unknown programme or curriculum version: {programme_id}/{version_id}") from error


def get_semester(
    roadmap: CurriculumRoadmap, programme_id: str, version_id: str, semester_number: int,
) -> SemesterRoadmap:
    version = get_version(roadmap, programme_id, version_id)
    try:
        return version.semesters[semester_number]
    except KeyError as error:
        raise ValueError(f"Semester {semester_number} is not in {version_id}") from error


def normalize_course_code(code: str | None) -> str:
    return _CODE_STRIP.sub("", (code or "").upper())


def _normalized_title(title: str) -> str:
    return " ".join(_CODE_STRIP.sub(" ", title.upper()).split())


def _component_compatible(roadmap_course: RoadmapCourse, offering: ActualOffering) -> bool:
    return roadmap_course.component_type == offering.component_type


def _credit_compatible(roadmap_course: RoadmapCourse, offering: ActualOffering) -> bool:
    allowed = {roadmap_course.credit_hours}
    for alternative in roadmap_course.alternative_components:
        allowed.add(alternative["credit_hours"])
    return offering.credit_hours in allowed


def _elective_candidates(
    placeholder_id: str,
    courses: tuple[RoadmapCourse, ...],
    offering: ActualOffering,
) -> bool:
    """Match an explicit elective placeholder; never infer from title text."""
    if offering.elective_placeholder_id != placeholder_id:
        return False
    return any(
        _component_compatible(course, offering) and _credit_compatible(course, offering)
        for course in courses
    )


def compare_semester(
    roadmap: CurriculumRoadmap,
    programme_id: str,
    version_id: str,
    semester_number: int,
    actual: ActualSemesterData,
    section_id: str,
) -> CurriculumComparison:
    """Compare one section's offerings with the stored roadmap for its semester."""
    version = get_version(roadmap, programme_id, version_id)
    semester = get_semester(roadmap, programme_id, version_id, semester_number)
    try:
        section = actual.sections[section_id]
    except KeyError as error:
        raise ValueError(f"Unknown section: {section_id}") from error
    if section.semester_number != semester_number:
        raise ValueError(
            f"Section {section_id} is Semester {section.semester_number}, not {semester_number}"
        )
    if section.programme_id is not None and section.programme_id != programme_id:
        raise ValueError(f"Section {section_id} belongs to {section.programme_id}, not {programme_id}")
    if (
        section.curriculum_version_id is not None
        and section.curriculum_version_id != version_id
    ):
        raise ValueError(
            f"Section {section_id} uses {section.curriculum_version_id}, not {version_id}"
        )

    section_offerings = [row for row in actual.offerings if row.section_id == section_id]
    used = set()
    matched = []
    missing = []
    reviews = []
    title_variants = []

    by_code = defaultdict(list)
    for offering in section_offerings:
        by_code[normalize_course_code(offering.course_code)].append(offering)

    for course in semester.fixed_courses:
        candidates = [
            offering for offering in by_code.get(normalize_course_code(course.course_code), [])
            if offering.id not in used
        ]
        compatible = [
            offering for offering in candidates
            if _component_compatible(course, offering) and _credit_compatible(course, offering)
        ]
        if not compatible:
            missing.append(CourseComparison(
                "MISSING", course.id, course.course_code, course.title,
                course.component_type, course.credit_hours,
                detail="No offering in this section matches the course code, component and credits.",
            ))
            for offering in candidates:
                if not _component_compatible(course, offering):
                    reviews.append(CourseComparison(
                        "COMPONENT_MISMATCH", course.id, course.course_code, course.title,
                        course.component_type, course.credit_hours,
                        offering.id, offering.course_code, offering.title,
                        f"Roadmap component {course.component_type} does not match actual {offering.component_type}.",
                    ))
                if not _credit_compatible(course, offering):
                    reviews.append(CourseComparison(
                        "CREDIT_MISMATCH", course.id, course.course_code, course.title,
                        course.component_type, course.credit_hours,
                        offering.id, offering.course_code, offering.title,
                        f"Roadmap credit hours {course.credit_hours} do not match actual {offering.credit_hours}.",
                    ))
            continue
        if len(compatible) > 1:
            reviews.append(CourseComparison(
                "MULTIPLE_OFFERINGS_FOR_CODE", course.id, course.course_code, course.title,
                course.component_type, course.credit_hours,
                actual_offering_id=", ".join(offering.id for offering in compatible),
                detail="More than one actual offering matches this code, component and credits.",
            ))
        offering = compatible[0]
        used.add(offering.id)
        if _normalized_title(course.title) != _normalized_title(offering.title):
            title_variants.append(CourseComparison(
                "TITLE_VARIANT", course.id, course.course_code, course.title,
                course.component_type, course.credit_hours,
                offering.id, offering.course_code, offering.title,
                "Course codes match; titles differ in wording or punctuation.",
            ))
        matched.append(CourseComparison(
            "MATCHED", course.id, course.course_code, course.title,
            course.component_type, course.credit_hours,
            offering.id, offering.course_code, offering.title,
        ))

    elective_groups = defaultdict(list)
    for course in semester.elective_courses:
        elective_groups[course.elective_placeholder_id].append(course)

    elective_resolved = []
    elective_unresolved = []
    for placeholder_id, courses in sorted(elective_groups.items()):
        courses = tuple(courses)
        candidates = [
            offering for offering in section_offerings
            if offering.id not in used and _elective_candidates(placeholder_id, courses, offering)
        ]
        # Prefer a single actual component for each roadmap component.
        for course in courses:
            component_candidates = [
                offering for offering in candidates
                if _component_compatible(course, offering) and _credit_compatible(course, offering)
            ]
            if len(component_candidates) == 1:
                offering = component_candidates[0]
                used.add(offering.id)
                elective_resolved.append(CourseComparison(
                    "ELECTIVE_RESOLVED", course.id, course.course_code, course.title,
                    course.component_type, course.credit_hours,
                    offering.id, offering.course_code, offering.title,
                    f"Resolved elective placeholder {placeholder_id} from actual offering.",
                ))
            elif not component_candidates:
                elective_unresolved.append(CourseComparison(
                    "ELECTIVE_UNRESOLVED", course.id, course.course_code, course.title,
                    course.component_type, course.credit_hours,
                    detail=f"No actual elective offering matches placeholder {placeholder_id}.",
                ))
            else:
                elective_unresolved.append(CourseComparison(
                    "ELECTIVE_AMBIGUOUS", course.id, course.course_code, course.title,
                    course.component_type, course.credit_hours,
                    actual_offering_id=", ".join(offering.id for offering in component_candidates),
                    detail=(
                        f"Placeholder {placeholder_id} has multiple actual elective candidates; "
                        "review the selection instead of guessing."
                    ),
                ))
                # Keep ambiguous candidates out of the additional list; they are
                # already reported for review.
                used.update(offering.id for offering in component_candidates)

    additional = []
    for offering in section_offerings:
        if offering.id in used:
            continue
        additional.append(CourseComparison(
            "ADDITIONAL_OFFERING", None, None, offering.title,
            offering.component_type, offering.credit_hours,
            offering.id, offering.course_code, offering.title,
            "Actual offering is not found in the roadmap for this semester.",
        ))

    return CurriculumComparison(
        programme_id, version_id, semester_number, section.id, section.label,
        tuple(matched), tuple(missing), tuple(additional),
        tuple(elective_resolved), tuple(elective_unresolved),
        tuple(reviews), tuple(title_variants),
    )


def compare_section(
    roadmap_path: str | Path,
    dataset_path: str | Path,
    programme_id: str,
    version_id: str,
    semester_number: int,
    section_id: str,
) -> CurriculumComparison:
    """Runtime convenience API for the future application selection flow."""
    return compare_semester(
        load_roadmap(roadmap_path), programme_id, version_id,
        semester_number, load_actual_dataset(dataset_path), section_id,
    )

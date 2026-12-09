"""Print a curriculum roadmap and its comparison with the saved Fall 2026 data."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.scheduler.curriculum import (
    load_actual_dataset,
    load_roadmap,
    get_semester,
    compare_semester,
)

ROADMAP = ROOT / "data" / "curriculum" / "bscs-roadmap.official-2026.json"
DATASET = ROOT / "data" / "fall-2026.real.json"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--programme", default="BSCS")
    parser.add_argument("--version", default="BSCS-OFFICIAL-2026")
    parser.add_argument("--semester", type=int, default=5)
    parser.add_argument("--section", default="all", help="Section ID or 'all'")
    args = parser.parse_args()

    roadmap = load_roadmap(ROADMAP)
    actual = load_actual_dataset(DATASET)
    semester = get_semester(roadmap, args.programme, args.version, args.semester)
    source = roadmap.source
    print(f"Source: {source['url']}")
    print(f"Retrieved: {source['retrieved_at']}")
    print(f"Programme: {args.programme}   Version: {args.version}   Semester: {args.semester}")
    print()
    print("ROADMAP")
    print(f"{'Code':<10} {'Title':<55} {'Comp':<9} {'Th':>3} {'Lab':>3} {'Contact':>7} {'CR':>3}  Prerequisite")
    for course in semester.courses:
        theory = "" if course.theory_credit_hours is None else course.theory_credit_hours
        contact = "" if course.contact_hours is None else course.contact_hours
        print(
            f"{(course.course_code or '(elective)'):<10} {course.title[:55]:<55} "
            f"{course.component_type:<9} {theory:>3} {course.lab_credit_hours:>3} {contact:>7} "
            f"{course.credit_hours:>3}  {', '.join(course.prerequisites) or '-'}"
        )
    print()

    sections = [
        section for section in actual.sections.values()
        if section.semester_number == args.semester
        and (args.section == "all" or section.id == args.section)
    ]
    if not sections:
        raise SystemExit("No matching section found")
    for section in sections:
        comparison = compare_semester(
            roadmap, args.programme, args.version, args.semester, actual, section.id,
        )
        print(f"=== {section.id}: {section.label} ===")
        print("Actual offerings:")
        for offering in actual.offerings:
            if offering.section_id != section.id:
                continue
            print(
                f"  {offering.id:<8} {offering.course_code:<10} {offering.title[:55]:<55} "
                f"{offering.component_type:<9} cr={offering.credit_hours} teacher={offering.teacher_label_id}"
            )
        print(f"Matched: {len(comparison.matched)}  Missing: {len(comparison.missing)}  "
              f"Additional: {len(comparison.additional)}  "
              f"Electives resolved: {len(comparison.elective_resolved)}  "
              f"Electives unresolved: {len(comparison.elective_unresolved)}")
        if comparison.missing:
            print("Missing roadmap courses:")
            for row in comparison.missing:
                print(f"  {row.course_code or '(elective)'} {row.title} ({row.component_type})")
        if comparison.additional:
            print("Actual offerings not in roadmap:")
            for row in comparison.additional:
                print(f"  {row.actual_offering_id} {row.actual_course_code} {row.actual_title}")
        if comparison.elective_resolved:
            print("Elective placeholders resolved from actual offerings:")
            for row in comparison.elective_resolved:
                print(f"  {row.title} -> {row.actual_course_code} {row.actual_title} ({row.actual_offering_id})")
        if comparison.elective_unresolved:
            print("Elective placeholders needing review:")
            for row in comparison.elective_unresolved:
                print(f"  {row.status}: {row.title} [{row.actual_offering_id}] {row.detail}")
        if comparison.reviews:
            print("Reviews:")
            for row in comparison.reviews:
                print(f"  {row.status}: {row.course_code} {row.detail}")
        if comparison.title_variants:
            print("Title variants (code matched):")
            for row in comparison.title_variants:
                print(f"  {row.course_code}: {row.title!r} vs {row.actual_title!r}")
        print()


if __name__ == "__main__":
    main()

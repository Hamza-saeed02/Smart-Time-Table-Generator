"""Build the normalized, versioned BSCS curriculum roadmap dataset.

The source is the official Bahria University BS (Computer Science) Road Map.
This script stores a curated extraction; it never requires a runtime upload and
does not create timetable offerings. Run with ``--check`` to verify the saved
file matches the extraction.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "data" / "curriculum" / "bscs-roadmap.official-2026.json"
VERSION_ID = "BSCS-OFFICIAL-2026"
SOURCE_URL = "https://www.bahria.edu.pk/page/PageTemplate4?pageContentId=4688&WebsiteID=2"
RETRIEVED_AT = "2026-12-08"


def _row(prereq, code, title, theory, lab, **extra):
    return {"prereq": prereq, "code": code, "title": title, "theory": theory, "lab": lab, **extra}


SEMESTERS = [
    (1, 17, [
        _row([], "GSC 114", "Applied Physics", 2, 0),
        _row([], "GSL 113", "Applied Physics Lab", 0, 1),
        _row([], "CSC 114", "Introduction to Information & Communication Technology", 2, 0),
        _row([], "CSL 114", "Introduction to Information & Communication Technology Lab", 0, 1),
        _row([], "CSC 113", "Computer Programming", 3, 0),
        _row([], "CSL 113", "Computer Programming Lab", 0, 1),
        _row([], "GSC 221", "Discrete Mathematics", 3, 0),
        _row([], "ISL 101", "Islamic Studies/Ethics", 2, 0),
        _row([], "CSC 308", "Professional Practices & Ethics", 2, 0),
        _row([], "ISL 107", "Tajweed", "CONTACT", 0),
    ]),
    (2, 18, [
        _row([], "GSC 122", "Probability and Statistics", 3, 0),
        _row(["CSC 113"], "CSC 210", "Object Oriented Programming", 3, 0),
        _row(["CSC 113"], "CSL 210", "Object Oriented Programming Lab", 0, 1),
        _row(["CSC 113"], "CEN 122", "Digital Design", 2, 0),
        _row(["GSC 114"], "CEL 122", "Digital Design Lab", 0, 1),
        _row([], "GSC 110", "Applied Calculus and Analytical Geometry", 3, 0),
        _row([], "ENG 101", "Functional English", 3, 0),
        _row([], "PAK 103", "Pakistan Studies & Global Perspective", 2, 0),
        _row(["ISL 107"], "ISL 108", "Understanding Quran-I", "CONTACT", 0),
    ]),
    (3, 18, [
        _row([], "HSS 219", "Civic and Community Engagement", 2, 0),
        _row([], "GSC 121", "Linear Algebra", 3, 0),
        _row(["GSC 110"], "GSC 211", "Multivariable Calculus", 3, 0),
        _row([], "CEN 223", "Computer Communication & Networks", 3, 0),
        _row([], "CEL 223", "Computer Communication & Networks Lab", 0, 1),
        _row(["CSC 113"], "CSC 221", "Data Structure & Algorithm", 3, 0),
        _row(["CSC 113"], "CSL 221", "Data Structure & Algorithm Lab", 0, 1),
        _row([], "ENG 134", "Communication Skills", 2, 0),
        _row(["ISL 108"], "ISL 109", "Understanding Quran-II", "CONTACT", 0),
    ]),
    (4, 18, [
        _row([], None, "Social Sciences Elective", 3, 0,
             elective={"placeholder_id": "S4-SOCIAL-SCIENCES-ELECTIVE", "pool": "SOCIAL_SCIENCES_ELECTIVES"}),
        _row(["CEN 122"], "CEN 323", "Computer Organization and Assembly Language", 2, 0),
        _row(["CEN 122"], "CEL 323", "Computer Organization & Assembly Language Lab", 0, 1),
        _row([], "ENG 123", "Expository Writing", 3, 0),
        _row([], "CSC 220", "Database Management Systems", 3, 0),
        _row([], "CSL 220", "Database Management Systems Lab", 0, 1),
        _row([], "HSS 423", "Entrepreneurship", 2, 0),
        _row([], "SEN 220", "Software Engineering", 3, 0),
        _row(["ISL 109"], "ISL 110", "Understanding Quran – III", "CONTACT", 0),
    ]),
    (5, 17, [
        _row(["CSC 221"], "CSC 320", "Operating Systems", 3, 0),
        _row(["CSC 221"], "CSL 320", "Operating Systems Lab", 0, 1),
        _row([], "CSC 315", "Theory of Automata", 3, 0),
        _row(["CSC 221"], "CSC 321", "Design and Analysis of Algorithms", 3, 0),
        _row(["CEN 323"], "CSC 327", "Computer Architecture", 2, 0),
        _row(["CEN 323"], "CSL 327", "Computer Architecture Lab", 0, 1),
        _row([], "CSC 412", "Artificial Intelligence", 3, 0),
        _row([], "CSL 411", "Artificial Intelligence Lab", 0, 1),
        _row(["ISL 110"], "ISL 111", "Understanding Quran – IV", "CONTACT", 0),
    ]),
    (6, 15, [
        _row(["CSC 315"], "CSC 323", "Compiler Construction", 2, 0),
        _row(["CSC 315"], "CSL 323", "Compiler Construction Lab", 0, 1),
        _row([], None, "Elective 1", 2, 0,
             elective={"placeholder_id": "S6-ELECTIVE-1"}),
        _row([], None, "Elective 1 Lab", 0, 1,
             elective={"placeholder_id": "S6-ELECTIVE-1"}),
        _row([], None, "Elective 2", 2, 0,
             elective={"placeholder_id": "S6-ELECTIVE-2"}),
        _row([], None, "Elective 2 Lab", 0, 1,
             elective={"placeholder_id": "S6-ELECTIVE-2"}),
        _row([], None, "Elective 3", 3, 0,
             elective={"placeholder_id": "S6-ELECTIVE-3", "alternatives": [{"theory": 2, "lab": 1, "credit_hours": 3}]}),
        _row(["SEN 220"], "SEN 321", "Human Computer Interaction", 2, 0),
        _row(["SEN 220"], "SEN 320", "Human Computer Interaction Lab", 0, 1),
        _row(["ISL 111"], "ISL 112", "Understanding Quran – V", "CONTACT", 0),
    ]),
    (7, 15, [
        _row([], "FYP 400", "Final Year Project", 3, 0, component="PROJECT"),
        _row(["CSC 220"], "CSC 470", "Advanced Databases", 2, 0),
        _row(["CSC 220"], "CSL 470", "Advanced Databases Lab", 0, 1),
        _row([], None, "Elective Supporting Course", 3, 0,
             elective={"placeholder_id": "S7-ELECTIVE-SUPPORTING", "pool": "ELECTIVE_SUPPORTING_COURSES"}),
        _row([], None, "Elective 4", 2, 0,
             elective={"placeholder_id": "S7-ELECTIVE-4"}),
        _row([], None, "Elective 4 Lab", 0, 1,
             elective={"placeholder_id": "S7-ELECTIVE-4"}),
        _row([], None, "Elective 5", 2, 0,
             elective={"placeholder_id": "S7-ELECTIVE-5"}),
        _row([], None, "Elective 5 Lab", 0, 1,
             elective={"placeholder_id": "S7-ELECTIVE-5"}),
        _row(["ISL 112"], "ISL 113", "Seerah-I", "CONTACT", 0),
    ]),
    (8, 15, [
        _row([], "FYP 400", "Final Year Project", 3, 0, component="PROJECT"),
        _row([], "CSC 407", "Information Security", 3, 0),
        _row(["CSC 320"], "AIC 302", "Parallel & Distributed Computing", 2, 0),
        _row(["CSC 320"], "AIL 302", "Parallel & Distributed Computing Lab", 0, 1),
        _row([], None, "Elective 6", 2, 0,
             elective={"placeholder_id": "S8-ELECTIVE-6"}),
        _row([], None, "Elective 6 Lab", 0, 1,
             elective={"placeholder_id": "S8-ELECTIVE-6"}),
        _row([], None, "Elective 7", 3, 0,
             elective={"placeholder_id": "S8-ELECTIVE-7", "alternatives": [{"theory": 2, "lab": 1, "credit_hours": 3}]}),
        _row(["ISL 113"], "ISL 114", "Seerah – II", "CONTACT", 0),
    ]),
]

UNRESOLVED = [
    {
        "id": "FYP-400-REPRESENTATION",
        "scope": "Semesters 7 and 8",
        "summary": "The roadmap table lists FYP 400 as 3 theory credits in both Semesters 7 and 8, while the course list gives FYP 400 as 0+6. The Fall 2026 workbook uses FYP 400 PROJECT in Semester 7 and ESC 499 PROJECT in Semester 8.",
        "status": "UNRESOLVED",
    },
    {
        "id": "AI-COURSE-CODE",
        "scope": "Semester 5",
        "summary": "The roadmap table uses CSC 412 / CSL 411 for Artificial Intelligence, while the Computing Core course list uses CSC 325. Fall 2026 uses CSC 412 / CSL 411.",
        "status": "ROADMAP_INTERNAL_DISCREPANCY",
    },
    {
        "id": "ADVANCED-DATABASES-CODE",
        "scope": "Semester 7",
        "summary": "The roadmap table uses CSC 470 / CSL 470 for Advanced Databases, while the Computer Science Core list uses CSC 468. Fall 2026 uses CSC 470 / CSL 470.",
        "status": "ROADMAP_INTERNAL_DISCREPANCY",
    },
    {
        "id": "HCI-CODE-ROLES",
        "scope": "Semester 6 and Semester 8",
        "summary": "The roadmap table uses SEN 321 for Human Computer Interaction theory and SEN 320 for its lab, while the CS Core list labels SEN 320 as the 2+1 HCI course. The Fall 2026 workbook uses SEN 321 as the Semester 6 lecture, SEN 320 as its lab, and SEN 320 again as a Semester 8 elective lecture.",
        "status": "UNRESOLVED",
    },
    {
        "id": "PAKISTAN-STUDIES-CODE",
        "scope": "Semester 2",
        "summary": "The roadmap table uses PAK 103, while the General Education list uses PAK 101. Fall 2026 uses PAK 103.",
        "status": "ROADMAP_INTERNAL_DISCREPANCY",
    },
    {
        "id": "MATHEMATICS-SUPPORTING-MAPPING",
        "scope": "Semesters 1–3",
        "summary": "The Mathematics & Supporting Courses list contains GSC 211, GSC 121, GSC 122 and ENG 320, while the semester tables also place GSC 221 Discrete Mathematics and GSC 110 Applied Calculus under general education. The category-level mapping is not explicit.",
        "status": "UNRESOLVED",
    },
    {
        "id": "ELECTIVE-ALTERNATIVES",
        "scope": "Semesters 6 and 8",
        "summary": "Elective 3 and Elective 7 permit either 3+0 or 2+1. The selected component pattern must come from the actual semester offering, not from an assumption.",
        "status": "REQUIRES_ACTUAL_OFFERING",
    },
    {
        "id": "CONTACT-HOUR-QURAN-COURSES",
        "scope": "Semesters 1–8",
        "summary": "The Quran and Tajweed rows are marked '1 Contact Hour' rather than a credit hour. They are stored with contact_hours=1 and credit_hours=0.",
        "status": "RECORDED_AS_CONTACT_HOURS",
    },
]


def _slug(code, title):
    value = code if code else title
    return re.sub(r"[^A-Z0-9]", "", value.upper())


def _course(semester_number, order, row):
    code = row["code"]
    title = row["title"]
    theory = row["theory"]
    lab = row["lab"]
    elective = row.get("elective")

    if row.get("component"):
        component = row["component"]
    elif code and code.upper().startswith(("CSL", "CEL", "GSL", "SEL", "AIL")):
        component = "LAB"
    elif code and code.upper().startswith("FYP"):
        component = "PROJECT"
    elif theory == "CONTACT":
        component = "CONTACT"
    elif lab and not theory:
        component = "LAB"
    else:
        component = "LECTURE"

    contact_hours = 1 if theory == "CONTACT" else None
    theory_hours = None if theory == "CONTACT" else theory
    credit_hours = 0 if theory == "CONTACT" else theory_hours + lab

    return {
        "id": f"{VERSION_ID}-S{semester_number}-{_slug(code, title)}",
        "source_order": order,
        "course_code": code,
        "title": title,
        "component_type": component,
        "theory_credit_hours": theory_hours,
        "lab_credit_hours": lab,
        "contact_hours": contact_hours,
        "credit_hours": credit_hours,
        "prerequisites": list(row["prereq"]),
        "is_elective": elective is not None,
        "elective_placeholder_id": elective.get("placeholder_id") if elective else None,
        "elective_pool": elective.get("pool") if elective else None,
        "alternative_components": list(elective.get("alternatives", [])) if elective else [],
        "notes": list(row.get("notes", [])),
    }


def build():
    semesters = []
    for number, expected_credits, rows in SEMESTERS:
        courses = [_course(number, order, row) for order, row in enumerate(rows, 1)]
        actual_credits = sum(course["credit_hours"] for course in courses)
        if actual_credits != expected_credits:
            raise ValueError(
                f"Semester {number} has {actual_credits} credits, expected {expected_credits}"
            )
        semesters.append({
            "number": number,
            "label": f"Semester {number}",
            "credit_hours": expected_credits,
            "courses": courses,
        })

    total = sum(semester["credit_hours"] for semester in semesters)
    if total != 133:
        raise ValueError(f"Roadmap total is {total}, expected 133")

    return {
        "schema_version": "1.0",
        "dataset": "curriculum_roadmaps",
        "source": {
            "source_classification": "OFFICIAL_PUBLIC_WEB",
            "institution": "Bahria University",
            "programme_name": "BS Computer Science",
            "page_title": "Bachelor of Computer Science",
            "url": SOURCE_URL,
            "retrieved_at": RETRIEVED_AT,
            "extraction_method": "MANUAL_EXTRACTION_FROM_RENDERED_PAGE",
            "notes": [
                "The official page contains the semester tables, course lists, and course descriptions.",
                "Only the roadmap tables and elective placeholders are encoded here; no timetable offerings are created.",
                "Lab rows are stored separately from theory rows to preserve component identity.",
            ],
        },
        "programmes": [
            {
                "id": "BSCS",
                "name": "BS Computer Science",
                "versions": [
                    {
                        "id": VERSION_ID,
                        "label": "Official BS (Computer Science) Road Map",
                        "status": "OFFICIAL_PUBLISHED",
                        "effective_from": None,
                        "source_url": SOURCE_URL,
                        "retrieved_at": RETRIEVED_AT,
                        "total_credit_hours": total,
                        "semesters": semesters,
                        "elective_pools": {
                            "SOCIAL_SCIENCES_ELECTIVES": {
                                "label": "Social Sciences Electives",
                                "examples": ["HSS 107", "HSS 115", "BES 103"],
                            },
                            "ELECTIVE_SUPPORTING_COURSES": {
                                "label": "Elective Supporting Courses",
                                "examples": ["MKT 110", "FIN 201", "MGT 111", "MGT 242"],
                            },
                            "COMPUTER_SCIENCE_ELECTIVES": {
                                "label": "Computer Science Elective Courses",
                                "credit_hours_required": 21,
                                "note": "The source lists the elective catalogue separately. Actual selected electives must come from the semester offering data.",
                            },
                        },
                        "unresolved_differences": UNRESOLVED,
                    }
                ],
            }
        ],
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()

    document = build()
    text = json.dumps(document, indent=2, ensure_ascii=False) + "\n"
    if args.check:
        if not OUTPUT.exists() or OUTPUT.read_text(encoding="utf-8") != text:
            raise SystemExit(f"{OUTPUT} is out of date; rerun without --check")
        print(f"{OUTPUT} matches the reviewed official roadmap extraction.")
        return
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(text, encoding="utf-8")
    print(f"Wrote {OUTPUT}")


if __name__ == "__main__":
    main()

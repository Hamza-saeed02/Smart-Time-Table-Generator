"""Bahria University legacy-v1 adapter.

This module is the only place that knows the workbook-derived JSON layout,
Bahria section labels, the Allied group convention, and the legacy calendar
keys.  It converts those records into the institution-neutral canonical
profile schema.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping

VERIFIED = "VERIFIED"
UNVERIFIED = "UNVERIFIED"
UNKNOWN = "UNKNOWN"
SCHEMA_VERSION = "2.0"

_SEMESTER_LABEL = re.compile(r"semester\s*[- ]?\s*(\d+)", re.IGNORECASE)
_ELECTIVE_NUMBER = re.compile(r"elective\s*(\d+)", re.IGNORECASE)
_CONTACT_COURSE_CODES = frozenset(f"ISL{number}" for number in range(107, 115))
_CONFIRMED_SPECIFICATION = "CONFIRMED_PROJECT_SPECIFICATION"

_IDENTITY_STATUS = {
    "WORKBOOK_LABEL": "CONFIRMED",
    "CONFIRMED": "CONFIRMED",
    "PROVISIONAL_ALIAS_GROUP": "PROVISIONAL_ALIAS",
    "PROVISIONAL_ALIAS": "PROVISIONAL_ALIAS",
    "UNRESOLVED_COMPOSITE_LABEL": "UNRESOLVED",
    "UNRESOLVED": "UNRESOLVED",
    "SYNTHETIC": "SYNTHETIC",
}


def section_semester(label: str | None) -> int | None:
    """Extract a semester number from a Bahria section label.

    Deliberately kept in the adapter: the scheduling engine must receive an
    explicit semester and must not parse presentation text.
    """
    if not label:
        return None
    match = _SEMESTER_LABEL.search(label)
    return int(match.group(1)) if match else None


def elective_placeholder(semester: int | None, title: str | None):
    """Map a Bahria elective title to an explicit roadmap placeholder."""
    if not semester or not title:
        return None
    lowered = title.lower()
    if "social sciences elective" in lowered:
        return {
            "placeholder_id": "S4-SOCIAL-SCIENCES-ELECTIVE",
            "pool": "SOCIAL_SCIENCES_ELECTIVES",
        }
    if "elective supporting course" in lowered:
        return {
            "placeholder_id": "S7-ELECTIVE-SUPPORTING",
            "pool": "ELECTIVE_SUPPORTING_COURSES",
        }
    match = _ELECTIVE_NUMBER.search(title)
    if match:
        return {
            "placeholder_id": f"S{semester}-ELECTIVE-{int(match.group(1))}",
            "pool": "COMPUTER_SCIENCE_ELECTIVES",
        }
    return None


def _source(record, default=UNKNOWN):
    if record is None:
        return default
    value = record.get("provenance", record.get("source_classification"))
    return value if value is not None else default


def _verification(record, field="verification", *, confirmed=False):
    explicit = record.get(field) if record is not None else None
    if explicit in (VERIFIED, UNVERIFIED, UNKNOWN):
        return explicit
    return VERIFIED if confirmed else UNKNOWN


def _count(value, label):
    if value is not None and (type(value) is not int or value < 0):
        raise ValueError(f"Invalid count for {label}: {value!r}")
    return value


def _availability(record):
    if record is None:
        return None
    return {
        "provenance": _source(record),
        "verification": _verification(record),
        "default": record.get("default", "ALL_PERMITTED_SLOTS"),
        "unavailable_period_ids": list(record.get("unavailable_slot_ids", record.get("unavailable_period_ids", []))),
        "unavailable_windows": list(record.get("unavailable_windows", [])),
    }


def _calendar(record):
    slots = []
    for row in record["slots"]:
        eligibility = row.get("eligibility", "ALL_GROUPS")
        tags = row.get("allowed_group_tags")
        if tags is None:
            if eligibility in ("ALL_GROUPS", "ALL", "OPEN"):
                tags = []
            elif eligibility == "ALLIED_ONLY":
                tags = ["ALLIED"]
            else:
                tags = [eligibility]
        slots.append({
            "id": row["id"],
            "weekday": row["weekday"],
            "start": row["start"],
            "end": row["end"],
            "allowed_group_tags": list(tags),
            "provenance": _source(row),
            "verification": _verification(row),
        })

    closures = []
    for row in record.get("closed_windows") or ():
        closures.append({
            "id": f"closed-{len(closures) + 1}",
            "kind": "CLOSED",
            "weekday": row["weekday"],
            "start": row["start"],
            "end": row["end"],
            "hard": True,
            "provenance": _source(record),
            "verification": _verification(record),
        })
    friday = record.get("friday_prayer_window")
    if isinstance(friday, Mapping):
        closures.append({
            "id": "friday-prayer",
            "kind": "PRAYER",
            "weekday": "Fri",
            "start": friday["start"],
            "end": friday["end"],
            "hard": True,
            "provenance": _source(record),
            "verification": _verification(record),
        })
    events = record.get("csp_event_windows") or ()
    for row in events:
        if row.get("hard") is True:
            closures.append({
                "id": f"event-{len(closures) + 1}",
                "kind": "EVENT",
                "weekday": row["weekday"],
                "start": row["start"],
                "end": row["end"],
                "hard": True,
                "provenance": _source(record),
                "verification": _verification(record),
            })
    for row in record.get("closures") or ():
        closures.append({
            "id": row.get("id", f"closure-{len(closures) + 1}"),
            "kind": row.get("kind", "CLOSED"),
            "weekday": row["weekday"],
            "start": row["start"],
            "end": row["end"],
            "hard": bool(row.get("hard", True)),
            "provenance": _source(row),
            "verification": _verification(row),
        })

    verification = _verification(record)
    return {
        "period_start_spacing_minutes": record["period_start_spacing_minutes"],
        "single_period_elapsed_minutes": record["single_period_elapsed_minutes"],
        "teaching_period_ids": record.get("approved_teaching_slots"),
        "periods": slots,
        "closures": closures,
        "provenance": _source(record),
        "verification": verification,
        "quality": {"verification": verification},
    }


def _identity_status(profile):
    if profile is None:
        return "UNKNOWN"
    return _IDENTITY_STATUS.get(profile.get("identity_status"), "UNKNOWN")


def _teachers(dataset, profiles):
    profiles_by_label = {}
    for profile in profiles:
        for label in profile.get("label_ids", []):
            profiles_by_label[label] = profile

    records = []
    for row in dataset["teacher_labels"]:
        profile = profiles_by_label.get(row["id"])
        status = _identity_status(profile)
        availability = None
        if status != "PROVISIONAL_ALIAS":
            availability = _availability(profile.get("availability")) if profile else None
        record = {
            "id": row["id"],
            "label": row.get("label", row["id"]),
            "source_cells": list(row.get("source_cells", [])),
            "identity": {
                "group_id": profile.get("id") if profile else row["id"],
                "status": status,
                "note": profile.get("identity_note") if profile else None,
            },
            "availability": availability,
            "preferences": profile.get("preferences") if profile else None,
            "provenance": _source(profile, _source(row)),
            "verification": _verification(profile) if profile else _verification(row),
        }
        records.append(record)
    return records


def _groups(dataset, settings):
    sizes = {row["attendance_group_id"]: row for row in settings.get("group_sizes", [])}
    allied_ids = {row["id"] for row in dataset.get("allied_groups", [])}
    records = []
    for row in [*dataset["sections"], *dataset.get("allied_groups", [])]:
        group_id = row["id"]
        label = row.get("label", group_id)
        size = sizes.get(group_id)
        semester = section_semester(label)
        in_roadmap = semester is not None and semester > 0
        records.append({
            "id": group_id,
            "label": label,
            "source_cell": row.get("source_cell"),
            "semester": semester,
            "programme_id": "BSCS" if semester is not None else None,
            "curriculum_version_id": "BSCS-OFFICIAL-2026" if in_roadmap else None,
            "size": _count(size.get("student_count") if size else None, group_id),
            "tags": ["ALLIED"] if group_id in allied_ids else [],
            "provenance": _source(size, _source(row)),
            "verification": _verification(size) if size else _verification(row),
        })
    return records


def _rooms(dataset, settings):
    settings_by_code = {row["room_code"]: row for row in settings.get("room_settings", [])}
    records = []
    for row in dataset["rooms"]:
        code = row["code"]
        config = settings_by_code.get(code, {})
        room_types = config.get("room_types") or [config.get("room_type")]
        room_types = [kind for kind in room_types if kind]
        if not room_types:
            raise ValueError(f"Room {code} has no configured room type")
        kind_verification = _verification(
            config, "kind_verification",
            confirmed=config.get("classification_basis") == _CONFIRMED_SPECIFICATION
            or config.get("kind_confirmed") is True,
        )
        records.append({
            "code": code,
            "kind": room_types[0],
            "room_types": room_types,
            "kind_confirmed": kind_verification == VERIFIED,
            "kind_verification": kind_verification,
            "capacity": _count(config.get("capacity"), code),
            "capacity_provenance": config.get("capacity_provenance"),
            "capacity_verification": _verification(config, "capacity_verification"),
            "availability": _availability(config.get("availability")),
            "location": config.get("location"),
            "building": config.get("building"),
            "lab_label": config.get("lab_label"),
            "provenance": _source(config, _source(row)),
            "verification": _verification(config) if config else _verification(row),
        })
    return records


def _component_and_credits(variant):
    code = re.sub(r"[^A-Z0-9]+", "", variant["code"].upper())
    if variant["type"] == "LECTURE" and code in _CONTACT_COURSE_CODES:
        # These roadmap courses are explicitly non-credit contact courses. The
        # legacy workbook could describe them using its lecture type column.
        return "CONTACT", 0
    return variant["type"], variant.get("credit_hours", 0)


def _courses(dataset):
    courses = {}
    for variant in dataset["course_variants"]:
        code = variant["code"]
        course = courses.setdefault(code, {
            "id": code.replace(" ", "").upper(),
            "code": code,
            "title": variant.get("title", code),
            "provenance": _source(variant),
            "verification": _verification(variant),
            "components": [],
        })
        component_type, credit_hours = _component_and_credits(variant)
        course["components"].append({
            "id": variant["id"],
            "type": component_type,
            "title": variant.get("title", code),
            "credit_hours": credit_hours,
            "provenance": _source(variant),
            "verification": _verification(variant),
        })
    return list(courses.values())


def _curriculum_fields(row, variant, semester):
    component_type, credit_hours = _component_and_credits(variant)
    return {
        "id": row["id"],
        "course_code": variant["code"],
        "title": variant.get("title", variant["code"]),
        "component_id": variant["id"],
        "component_type": component_type,
        "credit_hours": credit_hours,
        "group_id": row["attendance_group_id"],
        "teacher_id": row["teacher_label_id"],
        "elective": elective_placeholder(semester, variant.get("title")),
    }


def legacy_curriculum_records(dataset):
    """Convert the workbook records needed for curriculum comparison alone."""
    groups = [
        {key: group[key] for key in ("id", "label", "semester")}
        for group in _groups(dataset, {})
    ]
    semesters = {group["id"]: group["semester"] for group in groups}
    variants = {row["id"]: row for row in dataset["course_variants"]}
    return {
        "groups": groups,
        "offerings": [
            _curriculum_fields(row, variants[row["course_variant_id"]], semesters[row["attendance_group_id"]])
            for row in dataset["offerings"]
        ],
    }


def upgrade_saved_dataset(dataset):
    """Remove the roadmap link that the first seed assigned to Allied semester zero."""
    groups = [
        {**group, "curriculum_version_id": None}
        if group.get("semester") == 0 and "ALLIED" in group.get("tags", ()) else group
        for group in dataset["groups"]
    ]
    return {**dataset, "groups": groups}


def _offerings(dataset, settings, sections_by_id, variants, courses_by_code):
    plans = {row["offering_id"]: row for row in settings.get("contact_requirements", [])}
    records = []
    for row in dataset["offerings"]:
        variant = variants[row["course_variant_id"]]
        plan = plans.get(row["id"])
        semester = sections_by_id.get(row["attendance_group_id"], {}).get("semester")
        sessions = plan.get("session_lengths_periods") if plan else None
        course_id = courses_by_code[variant["code"]]["id"]
        records.append({
            **_curriculum_fields(row, variant, semester),
            "course_id": course_id,
            "sessions": sessions,
            "unresolved_reason": (
                "AWAITING_CONTACT_PLAN" if sessions is None and variant["type"] == "PROJECT" else None
            ),
            "contact_provenance": _source(plan) if plan else None,
            "contact_verification": _verification(plan),
            "status_raw": row.get("status_raw"),
            "source_row": row.get("source_row"),
            "provenance": _source(row),
            "verification": _verification(row),
        })
    return records


def _baseline(dataset, settings, calendar):
    timing = {row["session_id"]: row for row in settings.get("observed_timing", [])}
    slots = {(row["weekday"], row["start"]): row["id"] for row in calendar["periods"]}
    indices = Counter()
    records = []
    for row in dataset.get("observed_sessions", ()):
        session = timing.get(row["id"], {})
        indices[row["offering_id"]] += 1
        start = session.get("start", row.get("start_raw"))
        records.append({
            "offering_id": row["offering_id"],
            "session_index": indices[row["offering_id"]],
            "period_id": slots.get((row["weekday"], start)),
            "weekday": row["weekday"],
            "start": start,
            "end": session.get("end", row.get("end_raw")),
            "room_code": row["room_code"],
            "source_cell": row.get("source_cell"),
            "provenance": _source(row),
            "verification": _verification(row),
        })
    return records


def legacy_to_canonical(
    dataset: Mapping,
    settings: Mapping,
    *,
    institution: Mapping | None = None,
    term: Mapping | None = None,
):
    """Convert a Bahria legacy dataset/settings pair into canonical profile data."""
    source_hash = dataset.get("source", {}).get("sha256")
    if source_hash and source_hash != settings.get("workbook_sha256"):
        raise ValueError("Dataset and settings refer to different workbook snapshots")

    synthetic = dataset.get("synthetic_scheduling", {})
    profiles = list(settings.get("teacher_profiles", [])) + list(synthetic.get("teacher_profiles", []))
    merged_settings = dict(settings)
    merged_settings["group_sizes"] = list(settings.get("group_sizes", [])) + list(synthetic.get("group_sizes", []))
    merged_settings["contact_requirements"] = (
        list(settings.get("contact_requirements", [])) + list(synthetic.get("contact_requirements", []))
    )

    calendar = _calendar(settings["calendar"])
    groups = _groups(dataset, merged_settings)
    sections_by_id = {row["id"]: row for row in groups}
    courses = _courses(dataset)
    courses_by_code = {course["code"]: course for course in courses}
    variants = {row["id"]: row for row in dataset["course_variants"]}
    offerings = _offerings(dataset, merged_settings, sections_by_id, variants, courses_by_code)
    baseline = _baseline(dataset, merged_settings, calendar)

    room_policy = settings.get("room_compatibility", {})
    allowed = {
        kind: [value] if isinstance(value, str) else list(value)
        for kind, value in room_policy.get("room_type_by_session_type", {}).items()
    }
    if "LECTURE" in allowed and any(row["component_type"] == "CONTACT" for row in offerings):
        allowed.setdefault("CONTACT", allowed["LECTURE"])
    policies = {
        "schema_version": "1.0",
        "room_type_by_component": allowed,
        "preferred_rooms": settings.get("preferred_rooms", ["F2"]),
        "provenance": _source(room_policy),
        "verification": _verification(
            room_policy, confirmed=room_policy.get("classification_basis") == _CONFIRMED_SPECIFICATION,
        ),
        "quality": {
            "warnings": "PROFILE_POLICY",
            "experimental": bool(synthetic),
        },
    }

    document = {
        "schema_version": SCHEMA_VERSION,
        "institution": dict(institution or {
            "id": "bahria-university",
            "name": "Bahria University",
            "timezone": "Asia/Karachi",
        }),
        "term": dict(term or {
            "id": "fall-2026",
            "label": "Fall 2026",
        }),
        "calendar": calendar,
        "rooms": _rooms(dataset, merged_settings),
        "groups": groups,
        "teachers": _teachers(dataset, profiles),
        "courses": courses,
        "offerings": offerings,
        "baseline": baseline,
        "provenance": {
            "source_classification": dataset.get("source", {}).get("source_classification", "REAL"),
            "dataset": dataset.get("dataset"),
            "source_file": dataset.get("source", {}).get("file"),
            "source_sha256": dataset.get("source", {}).get("sha256"),
            "settings_sha256": settings.get("workbook_sha256"),
        },
        "quality": {
            "experimental": bool(synthetic),
            "calendar_verification": calendar["verification"],
        },
    }
    return {"dataset": document, "policies": policies}

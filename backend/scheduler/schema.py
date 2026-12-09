"""Validation for the canonical profile dataset and policy documents.

The canonical schema is the contract between institution adapters and the
scheduling engine.  It keeps provenance (where a value came from) separate from
verification (whether that value has been confirmed).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from math import isfinite

SCHEMA_VERSION = "2.0"
ROOM_MATRIX_SCHEMA_VERSION = "2.1"
ROOM_OCCUPANCY_SCHEMA_VERSION = "2.2"
POLICY_SCHEMA_VERSION = "1.0"
VERIFICATION_VALUES = frozenset({"VERIFIED", "UNVERIFIED", "UNKNOWN"})
IDENTITY_VALUES = frozenset({"CONFIRMED", "PROVISIONAL_ALIAS", "UNRESOLVED", "SYNTHETIC", "UNKNOWN"})
DEFAULT_SOFT_WEIGHTS = {
    "gaps": 25, "consecutive_periods": 16, "attendance_days": 16,
    "student_workload": 10, "preferred_hours": 8, "teacher_preferences": 8,
    "spread": 5, "teacher_workload": 7, "room_changes": 5,
}
_LEGACY_WEIGHT_NAMES = {"consecutive_lectures": "consecutive_periods", "late_lectures": "preferred_hours"}
ROOM_SLOT_STATUSES = ("AVAILABLE", "UNAVAILABLE", "UNKNOWN")


def legacy_staff_matrix(dataset):
    """Identify the historical booking counts that older staff imports labeled as availability."""
    matrix = dataset.get("room_availability_matrix") or {}
    source = matrix.get("source") or {}
    return isinstance(source, Mapping) and source.get("sheet") == "day by day" and source.get("legend_confirmed") == {
        "1": "AVAILABLE", "0": "UNAVAILABLE",
    }


@dataclass(frozen=True)
class StudentConveniencePolicy:
    earliest_start: int | None = None
    latest_finish: int | None = None
    max_daily_contact_minutes: int | None = None
    enforce_time_window: bool = False

    def outside_window_parts(self, start, end):
        early = max(0, self.earliest_start - start) if self.earliest_start is not None else 0
        late = max(0, end - self.latest_finish) if self.latest_finish is not None else 0
        return early, late

    def outside_window_minutes(self, start, end):
        return sum(self.outside_window_parts(start, end))


class SchemaError(ValueError):
    """A canonical profile document is structurally invalid."""


def _fail(path, message):
    raise SchemaError(f"{path}: {message}")


def _require(record, key, path):
    if key not in record:
        _fail(path, f"missing required field {key!r}")
    return record[key]


def _mapping(value, path):
    if not isinstance(value, Mapping):
        _fail(path, "must be an object")
    return value


def _list(value, path):
    if not isinstance(value, list):
        _fail(path, "must be an array")
    return value


def _required_string(record, key, path):
    value = _require(record, key, path)
    if not isinstance(value, str) or not value:
        _fail(f"{path}.{key}", "must be a non-empty string")
    return value


def _optional_int(record, key, path, minimum=0):
    value = record.get(key)
    if value is None:
        return None
    if type(value) is not int or value < minimum:
        _fail(f"{path}.{key}", f"must be an integer >= {minimum} or null")
    return value


def _required_int(record, key, path, minimum=0):
    value = _optional_int(record, key, path, minimum)
    if value is None:
        _fail(f"{path}.{key}", f"must be an integer >= {minimum}")
    return value


def clock_minutes(clock):
    try:
        hour, minute = map(int, clock.split(":"))
    except (AttributeError, ValueError) as error:
        raise ValueError(f"Invalid calendar time: {clock!r}") from error
    if not (0 <= hour <= 24 and 0 <= minute < 60 and (hour < 24 or minute == 0)):
        raise ValueError(f"Invalid calendar time: {clock!r}")
    return hour * 60 + minute


def _verification(record, path, field="verification"):
    value = _require(record, field, path)
    if not isinstance(value, str) or value not in VERIFICATION_VALUES:
        _fail(f"{path}.{field}", f"must be one of {sorted(VERIFICATION_VALUES)}")
    return value


def _provenance(record, path):
    value = record.get("provenance")
    if value is not None and not isinstance(value, str):
        _fail(f"{path}.provenance", "must be a string or null")
    return value


def _verify_record(record, path):
    _mapping(record, path)
    _provenance(record, path)
    _verification(record, path)


def _unique(records, key, path):
    seen = set()
    for index, record in enumerate(records):
        item_path = f"{path}[{index}]"
        value = _required_string(_mapping(record, item_path), key, item_path)
        if value in seen:
            _fail(f"{path}[{index}].{key}", f"duplicate value {value!r}")
        seen.add(value)
    return seen


def _ids(values, path):
    values = _list(values, path)
    if any(not isinstance(value, str) or not value for value in values):
        _fail(path, "must contain non-empty IDs")
    if len(set(values)) != len(values):
        _fail(path, "must not contain duplicate IDs")
    return values


def offering_members(offering, field, path="offering"):
    """Return the canonical member list, also accepting older singular fields."""
    plural = f"{field}_ids"
    singular = f"{field}_id"
    if plural not in offering:
        return (_required_string(offering, singular, path),)
    members = _ids(offering[plural], f"{path}.{plural}")
    if not members:
        _fail(f"{path}.{plural}", "must contain at least one ID")
    if singular in offering and offering[singular] != members[0]:
        _fail(f"{path}.{singular}", f"must match the first ID in {plural}")
    return tuple(members)


def session_length(session, path):
    if type(session) is int and session > 0:
        return session, None
    if isinstance(session, Mapping):
        if "periods" in session and "duration_minutes" not in session:
            return _required_int(session, "periods", path, minimum=1), None
        if "duration_minutes" in session and "periods" not in session:
            return 0, _required_int(session, "duration_minutes", path, minimum=1)
    _fail(path, "specify a positive period count or an object with periods or duration_minutes")


def validate_soft_weights(weights):
    _mapping(weights, "soft_weights")
    for name, value in weights.items():
        if name not in DEFAULT_SOFT_WEIGHTS and name not in _LEGACY_WEIGHT_NAMES:
            _fail("soft_weights", f"unknown penalty {name!r}")
        if type(value) not in (float, int) or not 0 <= value <= 10000 or not isfinite(value):
            _fail(f"soft_weights.{name}", "must be a finite number from 0 to 10000")


def resolve_soft_weights(*sources):
    weights = DEFAULT_SOFT_WEIGHTS.copy()
    for source in sources:
        validate_soft_weights(source)
        for name, value in source.items():
            replacement = _LEGACY_WEIGHT_NAMES.get(name)
            if replacement is None:
                weights[name] = value
            elif replacement not in source:
                weights[replacement] = value
    return weights


def student_convenience_policy(policies):
    path = "policies.student_convenience"
    record = _mapping(policies.get("student_convenience", {}), path)
    unknown = record.keys() - {
        "preferred_earliest_start", "preferred_latest_finish", "preferred_max_daily_contact_minutes", "enforce_time_window",
    }
    if unknown:
        _fail(path, f"unknown setting: {next(iter(unknown))!r}")
    hours = []
    for field in ("preferred_earliest_start", "preferred_latest_finish"):
        value = record.get(field)
        try:
            hours.append(clock_minutes(value) if value is not None else None)
        except ValueError:
            _fail(f"{path}.{field}", "must be a valid HH:MM time or null")
    start, finish = hours
    if start is not None and finish is not None and start >= finish:
        _fail(path, "preferred_earliest_start must be before preferred_latest_finish")
    maximum = _optional_int(record, "preferred_max_daily_contact_minutes", path, minimum=1)
    if maximum is not None and maximum > 24 * 60:
        _fail(f"{path}.preferred_max_daily_contact_minutes", "must not exceed 1440")
    enforce = record.get("enforce_time_window", False)
    if type(enforce) is not bool or (enforce and start is None and finish is None):
        _fail(f"{path}.enforce_time_window", "must be boolean and requires a preferred time when true")
    return StudentConveniencePolicy(start, finish, maximum, enforce)


def validate_policies(policies: Mapping, *, component_types: set[str] | None = None) -> None:
    _mapping(policies, "policies")
    if policies.get("schema_version") != POLICY_SCHEMA_VERSION:
        _fail("policies.schema_version", f"must be {POLICY_SCHEMA_VERSION!r}")
    rules = _mapping(_require(policies, "room_type_by_component", "policies"), "policies.room_type_by_component")
    if not rules:
        _fail("policies.room_type_by_component", "must define at least one component type")
    for kind, allowed in rules.items():
        if not isinstance(kind, str) or not kind:
            _fail("policies.room_type_by_component", "component keys must be non-empty strings")
        if isinstance(allowed, str):
            allowed = [allowed]
        if not isinstance(allowed, list) or not allowed or any(not isinstance(item, str) or not item for item in allowed):
            _fail(f"policies.room_type_by_component.{kind}", "must be a string or a non-empty array of strings")
    if component_types:
        missing = component_types - set(rules)
        if missing:
            _fail("policies.room_type_by_component", f"missing component types {sorted(missing)}")
    preferred = policies.get("preferred_rooms", [])
    if not isinstance(preferred, list) or any(not isinstance(item, str) or not item for item in preferred):
        _fail("policies.preferred_rooms", "must be an array of non-empty room codes")
    if "verification" in policies:
        _verification(policies, "policies")
    validate_soft_weights(policies.get("soft_weights", {}))
    student_convenience_policy(policies)


def validate_canonical_dataset(document: Mapping) -> None:
    """Validate a canonical profile dataset without mutating it."""
    _mapping(document, "dataset")
    versions = (SCHEMA_VERSION, ROOM_MATRIX_SCHEMA_VERSION, ROOM_OCCUPANCY_SCHEMA_VERSION)
    if document.get("schema_version") not in versions:
        _fail("dataset.schema_version", f"must be one of {versions}")

    institution = _mapping(_require(document, "institution", "dataset"), "dataset.institution")
    _required_string(institution, "id", "dataset.institution")
    _required_string(institution, "name", "dataset.institution")
    term = _mapping(_require(document, "term", "dataset"), "dataset.term")
    _required_string(term, "id", "dataset.term")
    _required_string(term, "label", "dataset.term")

    calendar = _mapping(_require(document, "calendar", "dataset"), "dataset.calendar")
    spacing = _optional_int(calendar, "period_start_spacing_minutes", "dataset.calendar", minimum=1)
    length = _optional_int(calendar, "single_period_elapsed_minutes", "dataset.calendar", minimum=1)
    if (spacing is None) != (length is None) or (length is not None and length > spacing):
        _fail("dataset.calendar", "set both uniform grid fields with length <= spacing, or omit both for a mixed grid")
    periods = _list(_require(calendar, "periods", "dataset.calendar"), "dataset.calendar.periods")
    if not periods:
        _fail("dataset.calendar.periods", "must not be empty")
    period_ids = _unique(periods, "id", "dataset.calendar.periods")
    if calendar.get("teaching_period_ids") is not None:
        teaching = _list(calendar["teaching_period_ids"], "dataset.calendar.teaching_period_ids")
        if any(not isinstance(period_id, str) or period_id not in period_ids for period_id in teaching):
            _fail("dataset.calendar.teaching_period_ids", "references an unknown period")
    for index, period in enumerate(periods):
        path = f"dataset.calendar.periods[{index}]"
        _verify_record(period, path)
        _required_string(period, "weekday", path)
        _required_string(period, "start", path)
        _required_string(period, "end", path)
        if "next_period_id" in period:
            _required_string(period, "next_period_id", path)
        if "eligibility" in period:
            _fail(f"{path}.eligibility", "use allowed_group_tags in a canonical calendar")
        tags = _list(period.get("allowed_group_tags", []), f"{path}.allowed_group_tags")
        if any(not isinstance(tag, str) or not tag for tag in tags):
            _fail(f"{path}.allowed_group_tags", "must contain non-empty strings")
    closures = _list(calendar.get("closures", []), "dataset.calendar.closures")
    for index, closure in enumerate(closures):
        path = f"dataset.calendar.closures[{index}]"
        _verify_record(closure, path)
        if "date" in closure:
            value = _required_string(closure, "date", path)
            try:
                day = date.fromisoformat(value)
            except ValueError:
                _fail(f"{path}.date", "must be a date in YYYY-MM-DD format")
            if day.isoformat() != value or "weekday" in closure:
                _fail(f"{path}.date", "use YYYY-MM-DD without weekday for one-off closures")
            if ("start" in closure) != ("end" in closure):
                _fail(path, "set both times or omit both for a full-day closure")
        else:
            _required_string(closure, "weekday", path)
        if "date" not in closure or "start" in closure:
            _required_string(closure, "start", path)
            _required_string(closure, "end", path)
        if "room_code" in closure:
            _required_string(closure, "room_code", path)
        if "hard" in closure and not isinstance(closure["hard"], bool):
            _fail(f"{path}.hard", "must be a boolean")
    _verification(calendar, "dataset.calendar")

    rooms = _list(_require(document, "rooms", "dataset"), "dataset.rooms")
    room_codes = _unique(rooms, "code", "dataset.rooms")
    if "room_availability_matrix" in document:
        path = "dataset.room_availability_matrix"
        matrix = _mapping(document["room_availability_matrix"], path)
        if matrix.get("source") is not None:
            source = _mapping(matrix["source"], f"{path}.source")
            if "verification" in source:
                _verification(source, f"{path}.source")
        observations = _mapping(_require(matrix, "rooms", path), f"{path}.rooms")
        if observations.keys() - room_codes:
            _fail(f"{path}.rooms", "references an unknown room")
        for code, entries in observations.items():
            room_path = f"{path}.rooms.{code}"
            for index, entry in enumerate(_list(entries, room_path)):
                entry_path = f"{room_path}[{index}]"
                _mapping(entry, entry_path)
                for key in ("weekday", "start", "end"):
                    _required_string(entry, key, entry_path)
                if entry.get("status") not in ROOM_SLOT_STATUSES:
                    _fail(f"{entry_path}.status", f"must be one of {', '.join(ROOM_SLOT_STATUSES)}")
                if "source_cell" in entry:
                    _required_string(entry, "source_cell", entry_path)
                if "verification" in entry:
                    _verification(entry, entry_path)
    if "room_occupancy_evidence" in document:
        path = "dataset.room_occupancy_evidence"
        evidence = _mapping(document["room_occupancy_evidence"], path)
        if document["schema_version"] != ROOM_OCCUPANCY_SCHEMA_VERSION:
            _fail(path, f"requires dataset schema {ROOM_OCCUPANCY_SCHEMA_VERSION}")
        _mapping(_require(evidence, "source", path), f"{path}.source")
        _list(_require(evidence, "cells", path), f"{path}.cells")
    for index, closure in enumerate(closures):
        if "room_code" in closure and closure["room_code"] not in room_codes:
            _fail(f"dataset.calendar.closures[{index}].room_code", "references an unknown room")
    for index, room in enumerate(rooms):
        path = f"dataset.rooms[{index}]"
        _verify_record(room, path)
        room_types = _list(room.get("room_types") or [room.get("kind")], f"{path}.room_types")
        if not room_types or any(not isinstance(kind, str) or not kind for kind in room_types):
            _fail(f"{path}.room_types", "must contain at least one non-empty room type")
        _optional_int(room, "capacity", path)
        for field in ("kind_verification", "capacity_verification"):
            if room.get(field) is not None:
                _verification(room, path, field)
        if room.get("availability") is not None:
            availability = room["availability"]
            _verify_record(availability, f"{path}.availability")
            if "authorized_windows" in availability:
                windows_path = f"{path}.availability.authorized_windows"
                for index, window in enumerate(_list(availability["authorized_windows"], windows_path)):
                    window_path = f"{windows_path}[{index}]"
                    _mapping(window, window_path)
                    for key in ("weekday", "start", "end"):
                        _required_string(window, key, window_path)

    groups = _list(_require(document, "groups", "dataset"), "dataset.groups")
    group_ids = _unique(groups, "id", "dataset.groups")
    for index, group in enumerate(groups):
        path = f"dataset.groups[{index}]"
        _verify_record(group, path)
        _required_string(group, "label", path)
        _optional_int(group, "size", path)
        for key in ("programme_id", "curriculum_version_id"):
            if group.get(key) is not None:
                _required_string(group, key, path)
        if group.get("programme_id") or group.get("curriculum_version_id"):
            _required_int(group, "semester", path)
        else:
            _optional_int(group, "semester", path)
        tags = _list(group.get("tags", []), f"{path}.tags")
        if any(not isinstance(tag, str) or not tag for tag in tags):
            _fail(f"{path}.tags", "must contain non-empty strings")

    teachers = _list(_require(document, "teachers", "dataset"), "dataset.teachers")
    teacher_ids = _unique(teachers, "id", "dataset.teachers")
    for index, teacher in enumerate(teachers):
        path = f"dataset.teachers[{index}]"
        _verify_record(teacher, path)
        _required_string(teacher, "label", path)
        identity = _mapping(_require(teacher, "identity", path), f"{path}.identity")
        status = _required_string(identity, "status", f"{path}.identity")
        if status not in IDENTITY_VALUES:
            _fail(f"{path}.identity.status", f"must be one of {sorted(IDENTITY_VALUES)}")
        if teacher.get("availability") is not None:
            availability = _mapping(teacher["availability"], f"{path}.availability")
            _verify_record(availability, f"{path}.availability")
            _list(availability.get("unavailable_period_ids", []), f"{path}.availability.unavailable_period_ids")
        if teacher.get("preferences") is not None:
            preferences = _mapping(teacher["preferences"], f"{path}.preferences")
            avoided = _ids(preferences.get("avoid_period_ids", preferences.get("avoid_slot_ids", [])), f"{path}.preferences.avoid_period_ids")
            if set(avoided) - period_ids:
                _fail(f"{path}.preferences.avoid_period_ids", "references an unknown period")

    resources = _list(document.get("resources", []), "dataset.resources")
    resource_ids = _unique(resources, "id", "dataset.resources")
    for index, resource in enumerate(resources):
        _required_string(resource, "kind", f"dataset.resources[{index}]")

    courses = _list(_require(document, "courses", "dataset"), "dataset.courses")
    course_ids = _unique(courses, "id", "dataset.courses")
    components_by_id = {}
    for index, course in enumerate(courses):
        path = f"dataset.courses[{index}]"
        _verify_record(course, path)
        _required_string(course, "code", path)
        components = _list(_require(course, "components", path), f"{path}.components")
        if not components:
            _fail(f"{path}.components", "must not be empty")
        for cindex, component in enumerate(components):
            cpath = f"{path}.components[{cindex}]"
            _verify_record(component, cpath)
            component_id = _required_string(component, "id", cpath)
            if component_id in components_by_id:
                _fail(f"{cpath}.id", f"duplicate component ID {component_id!r}")
            component_type = _required_string(component, "type", cpath)
            components_by_id[component_id] = (course["id"], component_type)
            _optional_int(component, "credit_hours", cpath)

    offerings = _list(_require(document, "offerings", "dataset"), "dataset.offerings")
    _unique(offerings, "id", "dataset.offerings")
    session_counts = {}
    scheduled_types = set()
    for index, offering in enumerate(offerings):
        path = f"dataset.offerings[{index}]"
        _verify_record(offering, path)
        if set(offering_members(offering, "group", path)) - group_ids:
            _fail(f"{path}.group_ids", "references an unknown group")
        if set(offering_members(offering, "teacher", path)) - teacher_ids:
            _fail(f"{path}.teacher_ids", "references an unknown teacher")
        required_resources = _ids(offering.get("resource_ids", []), f"{path}.resource_ids")
        if set(required_resources) - resource_ids:
            _fail(f"{path}.resource_ids", "references an unknown exclusive resource")
        course_id = _required_string(offering, "course_id", path)
        if course_id not in course_ids:
            _fail(f"{path}.course_id", "references an unknown course")
        component_id = _required_string(offering, "component_id", path)
        component_type = _required_string(offering, "component_type", path)
        if component_id not in components_by_id or components_by_id[component_id][0] != course_id:
            _fail(f"{path}.component_id", "references an unknown component of this course")
        if components_by_id[component_id][1] != component_type:
            _fail(f"{path}.component_type", "does not match the referenced component's type")
        _required_string(offering, "course_code", path)
        _required_string(offering, "title", path)
        _required_int(offering, "credit_hours", path)
        if offering.get("contact_verification") is not None:
            _verification(offering, path, "contact_verification")
        sessions = offering.get("sessions")
        reason = offering.get("unresolved_reason")
        if reason is not None:
            _required_string(offering, "unresolved_reason", path)
        if sessions is not None:
            sessions = _list(sessions, f"{path}.sessions")
            if not sessions:
                _fail(f"{path}.sessions", "must be null or a non-empty array")
            for session_index, session in enumerate(sessions):
                session_length(session, f"{path}.sessions[{session_index}]")
            if not reason:
                scheduled_types.add(component_type)
        elif not reason:
            _fail(f"{path}.sessions", "null sessions require an unresolved_reason")
        session_counts[offering["id"]] = len(sessions) if sessions and not reason else 0
        elective = offering.get("elective")
        if elective is not None:
            elective = _mapping(elective, f"{path}.elective")
            _required_string(elective, "placeholder_id", f"{path}.elective")

    baseline = _list(_require(document, "baseline", "dataset"), "dataset.baseline")
    seen_meetings = set()
    for index, meeting in enumerate(baseline):
        path = f"dataset.baseline[{index}]"
        _verify_record(meeting, path)
        if "occupancy_verification" in meeting:
            if document["schema_version"] != ROOM_OCCUPANCY_SCHEMA_VERSION:
                _fail(path, f"occupancy_verification requires dataset schema {ROOM_OCCUPANCY_SCHEMA_VERSION}")
            _verification(meeting, path, "occupancy_verification")
        offering_id = _required_string(meeting, "offering_id", path)
        if offering_id not in session_counts:
            _fail(f"{path}.offering_id", "references an unknown offering")
        if _required_string(meeting, "room_code", path) not in room_codes:
            _fail(f"{path}.room_code", "references an unknown room")
        session_index = _required_int(meeting, "session_index", path, minimum=1)
        if session_index > session_counts[offering_id]:
            _fail(f"{path}.session_index", "does not refer to a scheduled session of this offering")
        key = (offering_id, session_index)
        if key in seen_meetings:
            _fail(f"{path}.session_index", f"duplicate baseline session {offering_id}/{session_index}")
        seen_meetings.add(key)
        _required_string(meeting, "weekday", path)
        _required_string(meeting, "start", path)

    if "published_room_bookings" in document:
        path = "dataset.published_room_bookings"
        if document["schema_version"] != ROOM_OCCUPANCY_SCHEMA_VERSION:
            _fail(path, f"requires dataset schema {ROOM_OCCUPANCY_SCHEMA_VERSION}")
        bookings = _list(document["published_room_bookings"], path)
        _unique(bookings, "id", path)
        for index, booking in enumerate(bookings):
            entry = f"{path}[{index}]"
            _verify_record(booking, entry)
            for key in ("programme_id", "section", "weekday", "start", "end"):
                _required_string(booking, key, entry)
            if _required_string(booking, "room_code", entry) not in room_codes:
                _fail(f"{entry}.room_code", "references an unknown room")
            for key in ("teacher_label", "source_cell"):
                if key in booking:
                    _required_string(booking, key, entry)

    policies = document.get("policies")
    if policies is not None:
        validate_policies(policies, component_types=scheduled_types)

"""The profile-based generation, repair, revision and export workflow."""

from collections import Counter, defaultdict
from collections.abc import Mapping
import csv
from dataclasses import asdict, replace
from datetime import timedelta
from io import StringIO
from types import MappingProxyType

from backend.profiles import ProfileError
from backend.profiles.timetables import TimetableStore
from backend.scheduler.constraints import check_placement
from backend.scheduler.curriculum import compare_semester, load_canonical_dataset
from backend.scheduler.inputs import VERIFIED, WEEKDAYS, Meeting, ProgrammeCoverage, room_period_status
from backend.scheduler.objective import BALANCED_WEEK_FITNESS_MODEL, BALANCED_WEEK_WEIGHTS
from backend.scheduler.optimizer import PreparedSolver, SearchConfig
from backend.scheduler.schema import legacy_staff_matrix, resolve_soft_weights, student_convenience_policy
from backend.scheduler.student_convenience import balanced_week_policy


def _summary(summary):
    record = asdict(summary)
    del record["directory"]
    return record


def _active_details(loaded):
    return {
        "profile": _summary(loaded.summary()),
        "has_published_timetable": bool(loaded.dataset.get("baseline")),
        "groups": loaded.dataset["groups"],
        "teachers": [{key: row[key] for key in ("id", "label")} for row in loaded.dataset["teachers"]],
        "rooms": [row["code"] for row in loaded.dataset["rooms"]],
        "periods": loaded.dataset["calendar"]["periods"],
        "weights": resolve_soft_weights(BALANCED_WEEK_WEIGHTS, loaded.policies.get("soft_weights", {})),
        "student_convenience": loaded.policies.get("student_convenience", {}),
        "generation_preferences": _generation_preferences(student_convenience_policy(loaded.policies)),
    }


def _clock(minutes):
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _generation_preferences(policy):
    policy = balanced_week_policy(policy)
    return {
        "preferred_latest_finish": _clock(policy.latest_finish) if policy.latest_finish is not None else None,
        "preferred_max_daily_contact_minutes": policy.max_daily_contact_minutes,
    }


def _schedule_rows(profile, inputs, meetings):
    groups = {row["id"]: row["label"] for row in profile.dataset["groups"]}
    labels = {row["id"]: row["label"] for row in profile.dataset["teachers"]}
    titles = {row["id"]: row["title"] for row in profile.dataset["offerings"]}
    rows = []
    for meeting in meetings:
        block = inputs.blocks[meeting.block_id]
        checked, issues = check_placement(inputs, block, meeting)
        if issues:
            raise RuntimeError(f"Invalid placement for {meeting.block_id} after final validation")
        interval = checked.assignment.time
        day = WEEKDAYS.index(interval.weekday)
        calendar_date = inputs.calendar.week_of + timedelta(days=day) if inputs.calendar.week_of else None
        rows.append({
            "block_id": block.id, "course_code": block.offering.course_code, "title": titles[block.offering.id],
            "component": block.offering.kind, "weekday": interval.weekday,
            "date": calendar_date.isoformat() if calendar_date else None,
            "start": _clock(interval.start), "end": _clock(interval.end), "room": meeting.room_code,
            "group_ids": block.offering.group_ids, "groups": [groups[group] for group in block.offering.group_ids],
            "teacher_ids": checked.assignment.teacher_label_ids,
            "teachers": [labels[teacher] for teacher in checked.assignment.teacher_label_ids],
            "resource_ids": block.offering.resource_ids,
        })
    return sorted(rows, key=lambda row: (WEEKDAYS.index(row["weekday"]), row["start"], row["room"], row["block_id"]))


def _apply_exceptions(inputs, exceptions):
    teachers, rooms = dict(inputs.teachers), dict(inputs.rooms)
    if not isinstance(exceptions, list):
        raise ProfileError("exceptions must be a list")
    for entry in exceptions:
        if not isinstance(entry, Mapping):
            raise ProfileError("Each exception must identify a teacher or room and a period")
        kind, resource, period = (entry.get(key) for key in ("kind", "id", "period_id"))
        by_id = teachers if kind == "teacher" else rooms if kind == "room" else {}
        if not isinstance(resource, str) or resource not in by_id:
            raise ProfileError("Choose a known teacher or room for the exception.")
        if not isinstance(period, str) or period not in inputs.calendar.slots:
            raise ProfileError("Choose a known period for the exception.")
        if kind == "teacher":
            availability = teachers[resource]
            teachers[resource] = replace(availability, unavailable_slot_ids=availability.unavailable_slot_ids | {period})
        else:
            room = rooms[resource]
            availability = replace(room.availability, unavailable_slot_ids=room.availability.unavailable_slot_ids | {period})
            rooms[resource] = replace(room, availability=availability)
    return replace(inputs, teachers=MappingProxyType(teachers), rooms=MappingProxyType(rooms))


def _programme_inputs(inputs, dataset, programme=None):
    group_programmes = {row["id"]: row.get("programme_id") for row in dataset["groups"]}
    groups = {group for group, member in group_programmes.items() if member == programme}
    blocks = {key: block for key, block in inputs.blocks.items()
              if programme is None or groups.intersection(block.offering.group_ids)}
    unresolved = {key: offering for key, offering in inputs.unresolved_projects.items()
                  if programme is None or groups.intersection(offering.group_ids)}
    included_programmes = {group_programmes[group] for block in blocks.values() for group in block.offering.group_ids}
    # A shared offering participates in scope if any of its groups is selected.
    fixed = []
    for booking in inputs.published_bookings:
        included = (not included_programmes.isdisjoint(booking.programme_ids) if booking.room_only
                    else booking.block_id in blocks)
        if booking.verification == VERIFIED and not included:
            fixed.append(booking)
    fixed_ids = {booking.block_id for booking in fixed if not booking.room_only}
    fixed_rooms = Counter(booking.programme_ids[0] for booking in fixed if booking.room_only)
    room_evidence = Counter(booking.programme_ids[0] for booking in inputs.published_bookings if booking.room_only)
    required, unresolved_by_programme = defaultdict(set), defaultdict(set)
    for block in inputs.blocks.values():
        for group in block.offering.group_ids:
            required[group_programmes[group]].add(block.id)
    for offering in inputs.unresolved_projects.values():
        for group in offering.group_ids:
            unresolved_by_programme[group_programmes[group]].add(offering.id)
    sheets = dataset.get("staff_workbook_import", {}).get("report", {}).get("programmes", {})
    programmes = (set(group_programmes.values()) | sheets.keys()
                  | {name for row in inputs.published_bookings for name in row.programme_ids}) - {None}
    coverage = tuple(ProgrammeCoverage(
        member, len(required[member]), len(required[member] & blocks.keys()),
        len(required[member] & fixed_ids), len(unresolved_by_programme[member]), sheets.get(member, {}).get("parsed"),
        fixed_room_only=fixed_rooms[member], unlinked_room_bookings=room_evidence[member] - fixed_rooms[member],
    ) for member in sorted(programmes))
    return replace(
        inputs, blocks=MappingProxyType(blocks), unresolved_projects=MappingProxyType(unresolved),
        published=tuple(meeting for meeting in inputs.published if meeting.block_id in blocks),
        locks=MappingProxyType({key: lock for key, lock in inputs.locks.items() if key in blocks}),
        fixed_bookings=tuple(fixed), programme_coverage=coverage,
    )


def _availability_evidence(profile, inputs, room):
    dataset = profile.dataset
    record = room.get("availability") or {}
    by_id = inputs.calendar.slots
    matrix = {} if inputs.legacy_staff_occupancy else dataset.get("room_availability_matrix") or {}
    matrix_source = matrix.get("source") or {}

    def item(kind, span, evidence, fallback, verification=None):
        source = evidence.get("source_cell") or evidence.get("source") or evidence.get("provenance") or fallback
        return {"kind": kind, "when": span, "source": source, "verification": verification or evidence.get("verification", "UNKNOWN")}

    def interval(row):
        day = row.get("date") or row.get("weekday")
        return f"{day} {row['start']}–{row['end']}" if "start" in row else day

    if record.get("default") == "ALL_PERMITTED_SLOTS":
        yield item("Available by default", "Teaching grid", record, "Room policy")
    for period in record.get("unavailable_period_ids") or ():
        slot = by_id.get(period)
        span = f"{slot.time.weekday} {_clock(slot.time.start)}–{_clock(slot.time.end)}" if slot else period
        yield item("Unavailable", span, record, "Room policy")
    for key, label in (("unavailable_windows", "Unavailable"), ("authorized_windows", "Authorized scheduling window")):
        for row in record.get(key, ()):
            yield item(label, interval(row), row, record.get("source") or record.get("provenance") or "Room policy",
                       record.get("verification"))
    for row in dataset["calendar"].get("closures", ()):
        if row.get("room_code") == room["code"]:
            kind = "Closure" if row.get("hard", True) else "Descriptive closure"
            yield item(kind, interval(row), row, "Calendar closure")
    for row in matrix.get("rooms", {}).get(room["code"], ()):
        yield item(row["status"].title(), interval(row), row, matrix_source.get("file", "Room availability observations"),
                   row.get("verification", matrix_source.get("verification")))


class TimetableApplication:
    def __init__(self, profiles):
        self.profiles = profiles
        self.revisions = TimetableStore(profiles)

    def state(self):
        profiles = [_summary(summary) for summary in self.profiles.list_profiles()]
        active = self.profiles.active_profile_id()
        return {
            "profiles": profiles,
            "active": _active_details(self.profiles.load(active)) if active else None,
            "selection": self.profiles.last_selection(active),
            "timetables": self.revisions.list(active) if active else [],
        }

    def profile_documents(self, profile_id):
        loaded = self.profiles.load(profile_id)
        return {key: getattr(loaded, key) for key in ("dataset", "policies", "curriculum")}

    def staff_import_report(self, profile_id, *, evidence=False):
        loaded = self.profiles.load(profile_id)
        report = loaded.dataset.get("staff_workbook_import", {}).get("report")
        if report and legacy_staff_matrix(loaded.dataset):
            return {"status": "Legacy import: reimport the workbook to view the occupancy audit. The booking-count matrix is not enforced.",
                    "source": report.get("source")}
        if report and evidence and "room_occupancy_evidence" in loaded.dataset:
            return {**report, "occupancy_evidence": loaded.dataset["room_occupancy_evidence"]}
        return report

    def room_availability(self, profile_id):
        profile = self.profiles.load(profile_id)
        inputs = profile.scheduling_inputs()
        slots = [slot for day in WEEKDAYS for slot in inputs.calendar.slots_by_day[day]
                 if slot.id in inputs.calendar.teaching_slot_ids]
        rooms = []
        for room in profile.dataset["rooms"]:
            code = room["code"]
            rooms.append({"code": code, "evidence": list(_availability_evidence(profile, inputs, room)), "periods": [
                dict(weekday=slot.time.weekday, start=_clock(slot.time.start), end=_clock(slot.time.end),
                     status=room_period_status(inputs, code, slot)) for slot in slots
            ]})
        return {"profile_revision": profile.revision, "rooms": rooms,
                "occupancy_audit": "room_occupancy_evidence" in profile.dataset or inputs.legacy_staff_occupancy}

    def manage_profile(self, body):
        action, profile_id = body.get("action"), body.get("profile_id")
        operations = {
            "activate": self.profiles.activate, "default": self.profiles.set_default,
            "delete": self.profiles.delete, "recover": self.profiles.recover,
        }
        if action in operations:
            operations[action](profile_id)
        elif action in ("import", "edit"):
            documents = {key: body[key] for key in ("dataset", "policies", "curriculum") if key in body}
            if action == "import":
                if "dataset" not in documents or "policies" not in documents:
                    raise ProfileError("Import a dataset and a room policy document.")
                self.profiles.import_profile(profile_id, **documents)
            else:
                self.profiles.save_correction(profile_id, note=body.get("note"), **documents)
        else:
            raise ProfileError("Unknown profile operation")
        return self.state()

    def active_revision(self, timetable_id):
        active = self.profiles.active_profile_id()
        if active is None:
            raise ProfileError("No active profile is selected.")
        return self.revisions.load(active, timetable_id)

    def generate(self, body):
        programme, semester, section = (body.get(key) for key in ("programme", "semester", "section"))
        if not isinstance(programme, str) or type(semester) is not int or not isinstance(section, str):
            raise ProfileError("Choose a programme, semester and section.")
        settings = {"fitness_model": BALANCED_WEEK_FITNESS_MODEL, **body.get("config", {})}
        if settings["fitness_model"] == BALANCED_WEEK_FITNESS_MODEL:
            settings.setdefault("temperature", 0.22)
            if settings.get("candidate_budget") is None and settings.get("iterations") is None:
                settings["candidate_budget"] = 240
        config = SearchConfig(**settings)
        scope = body.get("scope", "term")
        if scope not in ("term", "programme"):
            raise ProfileError("Scheduling scope must be term or programme.")
        profile, group = self.profiles.select_active(programme, semester, section)
        # Reject a stale browser selection before running another institution's data.
        if body.get("expected_profile_id", profile.profile_id) != profile.profile_id:
            raise ProfileError("The active profile changed. Reload the profile before generating.")
        parent_id = body.get("baseline_id")
        exceptions = body.get("exceptions", [])
        if not config.repair and (exceptions or parent_id is not None):
            raise ProfileError("Choose the repair workflow for closures or a saved baseline.")
        week_of = body.get("week_of")
        parent = self.revisions.load(profile.profile_id, parent_id) if parent_id is not None else None
        if parent is not None:
            if profile.revision != parent["profile_revision"]:
                raise ProfileError("The baseline was saved with another profile revision. Load it for viewing or repair the current published baseline.")
            if "week_of" not in body:
                week_of = parent["week_of"]
            if parent.get("scope", "term") != scope or (
                scope == "programme" and parent["selection"]["programme"] != programme
            ):
                raise ProfileError("Select the scheduling scope and programme used by the saved repair baseline.")
            if week_of == parent["week_of"] and isinstance(exceptions, list):
                exceptions = [*parent["exceptions"], *exceptions]
        inputs = _programme_inputs(profile.scheduling_inputs(week_of=week_of), profile.dataset,
                                   programme if scope == "programme" else None)
        if config.repair and parent is None and not inputs.published:
            raise ProfileError("This profile has no published timetable. Generate and save a baseline first.")
        inputs = _apply_exceptions(inputs, exceptions)
        if parent is not None:
            published = tuple(Meeting(**row) for row in parent["meetings"])
            inputs = replace(inputs, published=published)

        solver = PreparedSolver(inputs)
        result = solver.solve(body.get("algorithm", "initial"), config)
        document = asdict(result)
        document.update(
            profile_id=profile.profile_id, profile_revision=profile.revision,
            institution=profile.institution, term=profile.term, parent_id=parent_id,
            selection={"programme": programme, "semester": semester, "section": section},
            week_of=inputs.calendar.week_of.isoformat() if inputs.calendar.week_of else None,
            exceptions=exceptions, rows=_schedule_rows(profile, inputs, result.meetings), scope=scope,
            lab_capacity=solver.space.lab_capacity, fixed_external_bookings=len(inputs.fixed_bookings),
            programme_coverage=[asdict(row) for row in inputs.programme_coverage],
        )
        if config.fitness_model == BALANCED_WEEK_FITNESS_MODEL:
            document["generation_preferences"] = _generation_preferences(inputs.student_convenience)
        version = group.get("curriculum_version_id")
        if version and profile.curriculum_versions:
            document["curriculum"] = asdict(compare_semester(
                profile.roadmap(), programme, version, semester, load_canonical_dataset(profile.dataset), section,
            ))
        return document


def timetable_csv(result, *, group_id=None, teacher_id=None):
    if result["status"] != "COMPLETE":
        raise ProfileError("Generate a feasible timetable before exporting.")
    output = StringIO(newline="")
    writer = csv.writer(output)
    keys = ("date", "weekday", "start", "end", "course_code", "title", "component", "room", "groups", "teachers", "block_id")
    writer.writerow(keys)
    for row in result["rows"]:
        if group_id and group_id not in row["group_ids"]:
            continue
        if teacher_id and teacher_id not in row["teacher_ids"]:
            continue
        values = []
        for key in keys:
            value = "; ".join(row[key]) if key in ("groups", "teachers") else row[key]
            if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
                value = "'" + value
            values.append(value)
        writer.writerow(values)
    return output.getvalue()

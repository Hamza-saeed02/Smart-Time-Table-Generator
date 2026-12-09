"""Shared hard-constraint validation for complete candidate timetables.

Load the existing JSON files with ``inputs.load_inputs`` and pass a sequence of
``Meeting`` placements to ``validate_timetable``. ``inputs.published`` contains
the read-only conversion of the workbook bookings for baseline validation.
"""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum
from itertools import combinations

from .inputs import (
    Assignment,
    Availability,
    Meeting,
    MeetingBlock,
    SchedulingInputs,
    TimeWindow,
    VERIFIED,
    assignment_resources,
    covered_by_windows,
    room_period_status,
)


class ValidationStatus(StrEnum):
    INVALID = "INVALID"
    FEASIBLE_PROVISIONAL = "FEASIBLE_PROVISIONAL"
    VERIFIED_FEASIBLE = "VERIFIED_FEASIBLE"


@dataclass(frozen=True)
class Finding:
    code: str
    message: str
    block_ids: tuple[str, ...] = ()
    source_cells: tuple[str, ...] = ()
    resource_id: str | None = None
    details: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class ValidationResult:
    status: ValidationStatus
    hard_violation_count: int
    hard_violations: tuple[Finding, ...]
    warnings: tuple[Finding, ...]


@dataclass(frozen=True)
class CheckedMeeting:
    block: MeetingBlock
    assignment: Assignment
    occupied_slot_ids: tuple[str, ...]


def _finding(code, message, *blocks, resource_id=None, **details):
    return Finding(
        code, message, tuple(block.id for block in blocks),
        tuple(block.source_cell for block in blocks if block.source_cell is not None),
        resource_id, details,
    )


def _block_finding(code, message, block, resource_id=None, **details):
    return _finding(
        code, message, block, resource_id=resource_id,
        offering_id=block.offering.id, course_code=block.offering.course_code, **details,
    )


def slot_allowed_for_group(calendar, slot, group):
    return slot.id in calendar.teaching_slot_ids and (
        not slot.allowed_group_tags or bool(slot.allowed_group_tags & group.tags)
    )


def _meeting_time(inputs, block, meeting):
    calendar = inputs.calendar
    start = calendar.slots.get(meeting.start_slot_id)
    if start is None:
        return None, _block_finding(
            "INVALID_CALENDAR_SLOT", "Start slot does not exist in the configured calendar.",
            block, slot_id=meeting.start_slot_id,
        )
    claimed = meeting.occupied_slot_ids
    if claimed is not None:
        if block.duration_minutes is None and len(claimed) != block.periods:
            return None, _block_finding(
                "INVALID_DURATION", "Claimed period count differs from the required block length.",
                block, required_periods=block.periods, actual_periods=len(claimed),
            )
        if set(claimed) - calendar.slots.keys():
            return None, _block_finding(
                "INVALID_CALENDAR_SLOT", "Claimed occupied slots include an unknown slot.",
                block, slot_ids=tuple(claimed),
            )
    span = calendar.block_span(start, block)
    if span and block.duration_minutes is not None and claimed is not None and len(claimed) != len(span):
        return None, _block_finding(
            "INVALID_DURATION", "Claimed periods do not cover the required elapsed duration.",
            block, required_minutes=block.duration_minutes, actual_periods=len(claimed),
        )
    if not span or (claimed is not None and tuple(claimed) != tuple(slot.id for slot in span)):
        code = "NON_CONSECUTIVE_LAB" if block.offering.kind == "LAB" else "INVALID_CALENDAR_SLOT"
        return None, _block_finding(
            code, "The block must cover consecutive periods from its start on the same day.",
            block, slot_id=start.id, required_periods=block.periods, duration_minutes=block.duration_minutes,
        )

    end = span[-1].time.end
    if meeting.end_minute is not None and meeting.end_minute != end:
        return None, _block_finding(
            "INVALID_DURATION", "Claimed end time differs from the end required by the contact plan.",
            block, expected_end_minute=end, actual_end_minute=meeting.end_minute,
            required_minutes=end - start.time.start,
        )
    time = TimeWindow(start.time.weekday, start.time.start, end)
    # Reserve the full elapsed interval, including time between its periods.
    occupied = calendar.covered_slots(time)
    groups = tuple(inputs.attendance_groups[group_id] for group_id in block.offering.group_ids)
    forbidden_slots = tuple(
        slot.id for slot in occupied
        if not all(slot_allowed_for_group(calendar, slot, group) for group in groups)
    )
    if forbidden_slots:
        return None, _block_finding(
            "INVALID_CALENDAR_SLOT", "The block occupies slots closed to this attendance group.",
            block, slot_ids=forbidden_slots,
        )
    for closure in calendar.closures:
        if time.overlaps(closure):
            return None, _block_finding(
                "INVALID_CALENDAR_SLOT", "The block overlaps a configured no-teaching window.",
                block, weekday=time.weekday, closure_start=closure.start, closure_end=closure.end,
            )
    return (time, tuple(slot.id for slot in occupied)), None


def _unavailability(inputs, block, time, availability: Availability, code, resource):
    slots = tuple(sorted(
        slot_id for slot_id in availability.unavailable_slot_ids
        if time.overlaps(inputs.calendar.slots[slot_id].time)
    ))
    windows = tuple(
        (window.weekday, window.start, window.end)
        for window in availability.unavailable_windows if time.overlaps(window)
    )
    if slots or windows:
        return _block_finding(
            code, "The block overlaps explicitly configured unavailability.", block,
            resource, slot_ids=slots, windows=windows,
        )
    return None


def _fixed_booking_conflicts(inputs, block, assignment):
    time = assignment.time
    offering = block.offering
    for kind, ident in assignment_resources(assignment, offering.group_ids, offering.resource_ids):
        overlapping = [booking for booking in inputs.fixed_occupancy.get((kind, ident, time.weekday), ())
                       if time.overlaps(booking.assignment.time)]
        if overlapping:
            yield _block_finding(
                f"EXTERNAL_{kind}_BOOKING", f"The meeting overlaps a fixed external {kind.lower()} booking.",
                block, ident, external_block_ids=tuple(row.block_id for row in overlapping),
                booking_cells=tuple(row.source_cell for row in overlapping if row.source_cell),
                programmes=tuple(sorted({programme for row in overlapping for programme in row.programme_ids})),
            )


def check_placement(
    inputs: SchedulingInputs, block: MeetingBlock, meeting: Meeting,
) -> tuple[CheckedMeeting | None, tuple[Finding, ...]]:
    """Check one known block against local rules, without checking timetable clashes.

    A well-formed interval may be returned alongside violations, for diagnostics.
    A placement is individually legal only when the findings tuple is empty.
    """
    offering = block.offering
    teachers = inputs.teachers_for(offering)
    teacher = teachers[0]
    findings = []
    if (
        (meeting.teacher_label_id is not None and meeting.teacher_label_id != teacher)
        or (meeting.teacher_label_ids is not None and tuple(meeting.teacher_label_ids) != teachers)
    ):
        findings.append(_block_finding(
            "UNAPPROVED_TEACHER_SUBSTITUTION", "The claimed teacher is not the fixed teacher for the offering.",
            block, teacher, expected_teacher_label_id=teacher, actual_teacher_label_id=meeting.teacher_label_id,
            expected_teacher_label_ids=teachers, actual_teacher_label_ids=meeting.teacher_label_ids,
        ))

    room = inputs.rooms.get(meeting.room_code)
    if room is None:
        findings.append(_block_finding(
            "UNKNOWN_ROOM", "The room is not in the configured inventory.", block, meeting.room_code,
        ))
    else:
        required_kinds = inputs.allowed_room_types_by_kind.get(offering.kind, frozenset())
        if not (room.kinds & required_kinds):
            required_label = (
                next(iter(required_kinds)) if len(required_kinds) == 1
                else tuple(sorted(required_kinds))
            )
            actual_label = room.kind if len(room.kinds) == 1 else tuple(sorted(room.kinds))
            findings.append(_block_finding(
                "ROOM_TYPE_MISMATCH",
                f"{offering.kind} requires {sorted(required_kinds)}; {meeting.room_code} is {sorted(room.kinds)}.",
                block, meeting.room_code, room_code=meeting.room_code,
                required_room_type=required_label, actual_room_type=actual_label,
            ))
        enrollments = [inputs.attendance_groups[group_id].enrollment for group_id in offering.group_ids]
        enrollment = sum(size for size in enrollments if size is not None)
        if room.capacity is not None and enrollment > room.capacity:
            findings.append(_block_finding(
                "ROOM_OVER_CAPACITY", "Configured enrollment exceeds the configured room capacity.",
                block, meeting.room_code, capacity=room.capacity, enrollment=enrollment,
                capacity_provenance=room.capacity_provenance,
            ))

    coverage, timing_issue = _meeting_time(inputs, block, meeting)
    if timing_issue is not None:
        return None, (*findings, timing_issue)

    time, occupied_slot_ids = coverage
    policy = inputs.student_convenience
    if policy.enforce_time_window and policy.outside_window_minutes(time.start, time.end):
        findings.append(_block_finding(
            "STUDENT_TIME_WINDOW", "The meeting is outside the institution's required student teaching hours.",
            block, start_minute=time.start, end_minute=time.end,
            earliest_start_minute=policy.earliest_start, latest_finish_minute=policy.latest_finish,
        ))
    for teacher_id in teachers:
        issue = _unavailability(inputs, block, time, inputs.teachers[teacher_id], "TEACHER_UNAVAILABLE", teacher_id)
        if issue is not None:
            findings.append(issue)
    if room is not None:
        issue = _unavailability(inputs, block, time, room.availability, "ROOM_UNAVAILABLE", meeting.room_code)
        if issue is not None:
            findings.append(issue)
        authorized = room.availability.authorized_windows
        if authorized and not covered_by_windows(time, authorized):
            findings.append(_block_finding(
                "ROOM_OUTSIDE_AUTHORIZED_WINDOW", "The meeting does not fit within the room's authorized scheduling windows.",
                block, meeting.room_code,
            ))
        if inputs.room_slot_availability is not None:
            statuses = inputs.room_slot_availability.get(meeting.room_code, {})
            denied = tuple(slot_id for slot_id in occupied_slot_ids
                           if slot_id in statuses and statuses[slot_id].status == "UNAVAILABLE")
            windows = [(window, cell) for window, cell in inputs.room_matrix_closures.get((meeting.room_code, time.weekday), ())
                       if time.overlaps(window)]
            if denied or windows:
                cells = [cell for slot_id in denied for cell in statuses[slot_id].source_cells]
                cells.extend(cell for _, cell in windows if cell)
                findings.append(_block_finding(
                    "ROOM_SLOT_UNAVAILABLE", "The meeting overlaps a confirmed room availability restriction.",
                    block, meeting.room_code, slot_ids=denied,
                    availability_cells=tuple(dict.fromkeys(cells)),
                ))
    assignment = Assignment(time, teacher, meeting.room_code, teachers)
    if inputs.fixed_bookings:
        findings.extend(_fixed_booking_conflicts(inputs, block, assignment))
    lock = inputs.locks.get(block.id)
    if lock is not None and assignment != lock:
        findings.append(_block_finding("LOCKED_MEETING_CHANGED", "The placement differs from its required lock.", block))
    return CheckedMeeting(block, assignment, occupied_slot_ids), tuple(findings)


def occupied_resource_keys(placement: CheckedMeeting):
    """The shared occupancy representation used by validation and every search."""
    offering = placement.block.offering
    resources = assignment_resources(placement.assignment, offering.group_ids, offering.resource_ids)
    return ((f"{kind}_CLASH", resource, slot) for slot in placement.occupied_slot_ids for kind, resource in resources)


def _clashes(inputs, placements):
    occupancy = defaultdict(list)
    for placement in placements:
        for key in occupied_resource_keys(placement):
            occupancy[key].append(placement.block)

    findings = []
    for (code, resource, slot_id), blocks in occupancy.items():
        if len(blocks) > 1:
            time = inputs.calendar.slots[slot_id].time
            details = {"resource_kind": inputs.resources[resource]} if code == "RESOURCE_CLASH" else {}
            findings.append(_finding(
                code, "Multiple meetings overlap for the same resource.", *blocks,
                resource_id=resource, slot_id=slot_id, weekday=time.weekday,
                start_minute=time.start, end_minute=time.end, excess=len(blocks) - 1, **details,
            ))
    return findings


def _alias_warnings(inputs, placements):
    by_label = defaultdict(list)
    for placement in placements:
        for teacher in placement.assignment.teacher_label_ids:
            by_label[teacher].append(placement)
    for group_id, labels in inputs.alias_groups.items():
        for first, second in combinations(labels, 2):
            for left in by_label[first]:
                for right in by_label[second]:
                    a, b = left.assignment.time, right.assignment.time
                    if left.block.id != right.block.id and a.overlaps(b):
                        yield _finding(
                            "POTENTIAL_ALIAS_CLASH", "Simultaneous meetings use distinct labels that may be aliases.",
                            left.block, right.block, resource_id=group_id, teacher_label_ids=(first, second),
                            weekday=a.weekday, overlap_start_minute=max(a.start, b.start),
                            overlap_end_minute=min(a.end, b.end),
                        )


def _input_warnings(inputs, room_codes):
    if inputs.calendar.provisional:
        yield Finding("CALENDAR_PROVISIONAL", "Calendar or blackout rules are provisional; only supplied rules are checked.")
    if inputs.calendar.week_of is None and inputs.calendar.dated_closures_exist:
        yield Finding("DATED_CLOSURES_NOT_APPLIED", "Choose a week to apply date-specific holidays and room closures.")
    if inputs.experimental:
        yield Finding("SYNTHETIC_INPUTS", "Synthetic inputs are configured for experiments only.")
    if inputs.legacy_staff_occupancy:
        yield Finding("LEGACY_OCCUPANCY_EVIDENCE", "The previous staff import stored booking counts as room availability. "
                      "Those counts are excluded from room rules; reimport the workbook for the occupancy audit.")
    for programme in inputs.programme_coverage:
        missing = programme.required - programme.included - programme.fixed
        if not programme.required or programme.sheet_parsed is False or (not programme.included and programme.unresolved_offerings):
            yield Finding("PROGRAMME_DATA_INCOMPLETE", f"Scheduling data for {programme.programme} is missing or incomplete. "
                          "Only the recorded timed requirements or confirmed bookings can be checked.",
                          resource_id=programme.programme)
        if missing:
            yield Finding("EXTERNAL_BOOKINGS_UNCONFIRMED", f"{programme.programme} has {missing} out-of-scope meeting(s) "
                          "without confirmed published placements. Those resources have not been reserved.",
                          resource_id=programme.programme, details={"unconfirmed_bookings": missing})
        if programme.unlinked_room_bookings:
            yield Finding("UNLINKED_PUBLISHED_BOOKINGS", f"{programme.programme} has {programme.unlinked_room_bookings} "
                          "published room booking(s) without linked requirements or confirmed holds for this scope.",
                          resource_id=programme.programme)
    for offering in inputs.unresolved_projects.values():
        if offering.kind == "PROJECT":
            yield Finding("PROJECT_REQUIREMENTS_UNRESOLVED", "The project remains outside the required meeting list.",
                          resource_id=offering.id, details={"course_code": offering.course_code})
        else:
            yield Finding("CONTACT_PLAN_UNRESOLVED", "The offering has no confirmed schedulable contact plan.",
                          resource_id=offering.id, details={"course_code": offering.course_code})

    teachers = {teacher for block in inputs.blocks.values() for teacher in inputs.teachers_for(block.offering)}
    for teacher in sorted(teachers):
        if not inputs.teachers[teacher].is_verified:
            yield Finding(
                "AVAILABILITY_UNVERIFIED", "Teacher availability is unverified; only explicit exceptions are enforced.",
                resource_id=teacher,
            )
    uncertain = teachers & inputs.unresolved_labels
    for labels in inputs.alias_groups.values():
        uncertain.update(teachers.intersection(labels))
    if uncertain:
        yield Finding(
            "TEACHER_IDENTITY_UNVERIFIED", "These teacher labels have unresolved identities and remain distinct.",
            details={"teacher_label_ids": tuple(sorted(uncertain))},
        )

    groups = {group for block in inputs.blocks.values() for group in block.offering.group_ids}
    for group_id in sorted(groups):
        group = inputs.attendance_groups[group_id]
        if group.enrollment is None or not group.is_verified:
            yield Finding(
                "ENROLLMENT_UNVERIFIED", "Group enrollment is missing or unverified.", resource_id=group_id,
                details={"enrollment": group.enrollment, "provenance": group.provenance},
            )
    unverified_plans = sorted({
        block.offering.id for block in inputs.blocks.values()
        if block.offering.contact_verification != VERIFIED
    })
    if unverified_plans:
        yield Finding(
            "CONTACT_REQUIREMENTS_UNVERIFIED", "Contact plans are inferred or unverified; the configured lengths are enforced.",
            details={"offering_ids": tuple(unverified_plans)},
        )
    for code in sorted(room_codes):
        room = inputs.rooms[code]
        if not room.kind_confirmed:
            yield Finding("ROOM_TYPE_UNVERIFIED", "The configured room type is unverified.", resource_id=code)
        if room.capacity is None:
            yield Finding("CAPACITY_UNKNOWN", "Room capacity is missing; no numeric capacity is inferred.", resource_id=code)
        elif room.capacity_verification != VERIFIED:
            yield Finding(
                "CAPACITY_ASSUMED", "The configured room capacity is unverified.", resource_id=code,
                details={"capacity": room.capacity, "provenance": room.capacity_provenance},
            )


def _room_coverage_warnings(inputs, placements):
    affected = []
    rooms = set()
    unknown_periods = 0
    for placement in placements:
        room = placement.assignment.room_code
        if room not in inputs.rooms:
            continue
        missing = sum(room_period_status(inputs, room, inputs.calendar.slots[slot_id]) == "UNKNOWN"
                      for slot_id in placement.occupied_slot_ids)
        if missing:
            affected.append(placement.block.id)
            rooms.add(room)
            unknown_periods += missing
    if affected:
        yield Finding(
            "ROOM_AVAILABILITY_UNKNOWN",
            f"Room availability is unknown for {unknown_periods} occupied room periods across {len(affected)} meetings; "
            "unknown availability does not restrict scheduling.",
            tuple(affected), details={"unknown_room_periods": unknown_periods, "room_codes": tuple(sorted(rooms))},
        )


def validate_timetable(inputs: SchedulingInputs, meetings: Iterable[Meeting]) -> ValidationResult:
    """Validate a complete candidate and distinguish hard failures from uncertainty.

    The hard count charges one per invalid placement or structural error, plus
    excess bookings per resource and occupied period. Findings retain each cause.
    """
    hard = []
    placed = []
    legal = []
    seen = set()
    rooms_used = set()
    extra_diagnostics = 0
    for meeting in meetings:
        unresolved = inputs.unresolved_projects.get(meeting.offering_id)
        if unresolved is not None:
            code = "UNRESOLVED_PROJECT" if unresolved.kind == "PROJECT" else "UNRESOLVED_CONTACT_PLAN"
            hard.append(Finding(
                code, "This offering has no confirmed scheduling requirements.",
                (meeting.block_id,), resource_id=unresolved.id, details={"course_code": unresolved.course_code},
            ))
            continue
        block = inputs.blocks.get(meeting.block_id)
        if block is None:
            hard.append(Finding(
                "UNEXPECTED_MEETING_BLOCK", "The placement does not refer to a required block.", (meeting.block_id,),
            ))
            continue
        if block.id in seen:
            hard.append(_block_finding("DUPLICATE_MEETING_BLOCK", "The block has more than one placement.", block))
            continue
        seen.add(block.id)
        if meeting.room_code in inputs.rooms:
            rooms_used.add(meeting.room_code)
        placement, issues = check_placement(inputs, block, meeting)
        if placement is not None:
            placed.append(placement)
        if issues:
            extra_diagnostics += len(issues) - 1
            hard.extend(issues)
        else:
            legal.append(placement)

    for block_id in sorted(inputs.blocks.keys() - seen):
        hard.append(_block_finding("MISSING_MEETING_BLOCK", "The required block has no placement.", inputs.blocks[block_id]))
    # Count one per illegal placement even if several rules explain the failure.
    hard_count = len(hard) - extra_diagnostics
    clashes = _clashes(inputs, legal)
    hard.extend(clashes)
    hard_count += sum(len(clash.block_ids) - 1 for clash in clashes)
    warnings = (*_input_warnings(inputs, rooms_used), *_room_coverage_warnings(inputs, placed), *_alias_warnings(inputs, placed))
    status = ValidationStatus.VERIFIED_FEASIBLE
    if hard:
        status = ValidationStatus.INVALID
    elif warnings:
        status = ValidationStatus.FEASIBLE_PROVISIONAL
    return ValidationResult(status, hard_count, tuple(hard), warnings)

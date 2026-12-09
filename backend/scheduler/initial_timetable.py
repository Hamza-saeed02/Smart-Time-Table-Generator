"""Construct an initial feasible timetable from the published baseline.

The constructor is deliberately conservative: it keeps every published placement
that is already legal and non-conflicting, then repairs only the blocks that the
shared validator rejects (or that have no published observation) by searching
nearby times and compatible rooms.  It never drops a required block silently.
"""

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from time import perf_counter

from .constraints import (
    CheckedMeeting,
    Finding,
    ValidationResult,
    ValidationStatus,
    check_placement,
    occupied_resource_keys,
    validate_timetable,
)
from .inputs import WEEKDAYS, Meeting, MeetingBlock, SchedulingInputs
from .rescheduling import FieldChange, ReschedulingChanges, compare_rescheduling


GENERATION_MODES = ("reference", "scratch")


class ConstructionStatus(StrEnum):
    """A complete result passed the shared validator; a failed one did not."""

    COMPLETE = "COMPLETE"
    FAILED = "FAILED"


@dataclass(frozen=True)
class PlacementFailure:
    """Why a required block could not be given a legal placement."""

    block_id: str
    source_cell: str | None
    reason_codes: tuple[str, ...]
    message: str


@dataclass(frozen=True)
class InitialTimetable:
    """The constructor's candidate plus the reporting requested for rescheduling."""

    status: ConstructionStatus
    required_meetings: int
    scheduled_meetings: int
    excluded_unresolved_projects: int
    meetings: tuple[Meeting, ...]
    failures: tuple[PlacementFailure, ...]
    mandatory_corrections: tuple[FieldChange, ...]
    optional_changes: tuple[FieldChange, ...]
    optional_changed_meetings: int
    optional_time_changes: int
    optional_room_changes: int
    total_changed_meetings: int
    hard_violations: tuple[Finding, ...]
    warnings: tuple[Finding, ...]
    validation: ValidationResult
    rescheduling: ReschedulingChanges | None
    runtime_seconds: float


def _conflict_codes(occupancy: set[tuple[str, str, str]], placement: CheckedMeeting) -> tuple[str, ...]:
    codes = {key[0] for key in occupied_resource_keys(placement) if key in occupancy}
    return tuple(sorted(codes))


def _reserve(occupancy: set[tuple[str, str, str]], placement: CheckedMeeting) -> None:
    occupancy.update(occupied_resource_keys(placement))


def _room_candidates(
    inputs: SchedulingInputs,
    block: MeetingBlock,
    baseline: Meeting | None,
    preferred_rooms: Sequence[str],
) -> tuple[str, ...]:
    required_kinds = inputs.allowed_room_types_by_kind[block.offering.kind]
    compatible = sorted(code for code, room in inputs.rooms.items() if room.kinds & required_kinds)
    ordered: list[str] = []
    if baseline is not None and baseline.room_code in compatible:
        ordered.append(baseline.room_code)
    for code in preferred_rooms:
        if code in compatible and code not in ordered:
            ordered.append(code)
    ordered.extend(code for code in compatible if code not in ordered)
    return tuple(ordered)


def _weekday_distance(origin: str, candidate: str) -> int:
    return abs(WEEKDAYS.index(origin) - WEEKDAYS.index(candidate))


def _slot_candidates(inputs: SchedulingInputs, baseline: Meeting | None) -> tuple:
    ordered_slots = tuple(sorted(
        inputs.calendar.slots.values(),
        key=lambda slot: (WEEKDAYS.index(slot.time.weekday), slot.time.start),
    ))
    if baseline is None:
        return ordered_slots
    start = inputs.calendar.slots.get(baseline.start_slot_id)
    if start is None:
        return ordered_slots

    # First keep the original period, then nearby periods on the same day, then
    # the nearest days.  `check_placement` still rejects missing spans etc.
    same_day = tuple(sorted(
        (slot for slot in ordered_slots if slot.time.weekday == start.time.weekday),
        key=lambda slot: (slot.id != start.id, abs(slot.time.start - start.time.start), slot.time.start),
    ))
    other_days = tuple(sorted(
        (slot for slot in ordered_slots if slot.time.weekday != start.time.weekday),
        key=lambda slot: (_weekday_distance(start.time.weekday, slot.time.weekday), slot.time.start),
    ))
    return (*same_day, *other_days)


def _place_block(
    inputs: SchedulingInputs,
    block: MeetingBlock,
    baseline: Meeting | None,
    occupancy: set[tuple[str, str, str]],
    preferred_rooms: Sequence[str],
) -> tuple[Meeting | None, PlacementFailure | None]:
    rooms = _room_candidates(inputs, block, baseline, preferred_rooms)
    slots = _slot_candidates(inputs, baseline)
    teachers = inputs.teachers_for(block.offering)
    local_reasons: Counter[str] = Counter()
    clash_reasons: Counter[str] = Counter()

    for slot in slots:
        for room_code in rooms:
            meeting = Meeting(
                block.offering.id, block.index, slot.id, room_code, teacher_label_id=teachers[0],
                teacher_label_ids=teachers if len(teachers) > 1 else None,
            )
            placement, issues = check_placement(inputs, block, meeting)
            if issues:
                local_reasons.update(issue.code for issue in issues)
                continue
            if placement is None:  # Defensive: a clean check always has interval data.
                local_reasons["INVALID_CALENDAR_SLOT"] += 1
                continue
            conflicts = _conflict_codes(occupancy, placement)
            if conflicts:
                clash_reasons.update(conflicts)
                continue
            _reserve(occupancy, placement)
            return meeting, None

    reason_codes = set(local_reasons) | set(clash_reasons)
    if not rooms:
        reason_codes.add("NO_COMPATIBLE_ROOM")
    elif not reason_codes:
        reason_codes.add("NO_FEASIBLE_SLOT")
    ordered_reasons = tuple(sorted(reason_codes))
    return None, PlacementFailure(
        block.id,
        block.source_cell,
        ordered_reasons,
        f"No legal placement found for {block.id} after checking {len(slots)} slots and "
        f"{len(rooms)} compatible rooms: {', '.join(ordered_reasons)}.",
    )


def construct_initial_timetable(
    inputs: SchedulingInputs,
    *,
    preferred_rooms: Sequence[str] | None = None,
    generation_mode: str = "reference",
) -> InitialTimetable:
    """Repair the published baseline and validate the complete candidate.

    Valid published placements are reserved first, so repairs avoid creating
    avoidable changes for blocks that were already legal. The configured room
    preferences are tried first at a new placement unless explicitly overridden.
    Every placement must still pass the full placement check.
    """
    if generation_mode not in GENERATION_MODES:
        raise ValueError(f"Unknown generation mode {generation_mode!r}")
    if generation_mode == "scratch":
        inputs = replace(inputs, published=())
    started = perf_counter()
    if preferred_rooms is None:
        preferred_rooms = inputs.preferred_rooms
    published = {meeting.block_id: meeting for meeting in inputs.published}
    occupancy: set[tuple[str, str, str]] = set()
    accepted: dict[str, Meeting] = {}
    pending: list[MeetingBlock] = []

    # Pass 1: preserve every legal, non-conflicting published placement.
    for block_id, block in inputs.blocks.items():
        baseline = published.get(block_id)
        if baseline is None:
            pending.append(block)
            continue
        placement, issues = check_placement(inputs, block, baseline)
        if issues or placement is None or _conflict_codes(occupancy, placement):
            pending.append(block)
            continue
        _reserve(occupancy, placement)
        accepted[block_id] = baseline

    # Pass 2: place missing or rejected blocks without dropping any of them.
    failures = []
    for block in pending:
        meeting, failure = _place_block(
            inputs, block, published.get(block.id), occupancy, preferred_rooms,
        )
        if failure is not None:
            failures.append(failure)
        else:
            accepted[block.id] = meeting

    meetings = tuple(accepted[block_id] for block_id in inputs.blocks if block_id in accepted)
    validation = validate_timetable(inputs, meetings)
    status = ConstructionStatus.FAILED
    if not failures and validation.status is not ValidationStatus.INVALID:
        status = ConstructionStatus.COMPLETE

    rescheduling = None
    if status is ConstructionStatus.COMPLETE:
        rescheduling = compare_rescheduling(inputs, meetings)

    if rescheduling is None:
        mandatory: tuple[FieldChange, ...] = ()
        optional: tuple[FieldChange, ...] = ()
        optional_changed = optional_time = optional_room = total_changed = 0
    else:
        mandatory = rescheduling.mandatory_corrections
        optional = rescheduling.optional_changes
        optional_changed = rescheduling.optional_changed_meetings
        optional_time = rescheduling.optional_time_changes
        optional_room = rescheduling.optional_room_changes
        total_changed = rescheduling.total_changed_meetings

    return InitialTimetable(
        status,
        len(inputs.blocks),
        len(meetings),
        len(inputs.unresolved_projects),
        meetings,
        tuple(failures),
        mandatory,
        optional,
        optional_changed,
        optional_time,
        optional_room,
        total_changed,
        validation.hard_violations,
        validation.warnings,
        validation,
        rescheduling,
        perf_counter() - started,
    )


def construct_real_timetable(
    dataset_path, settings_path, *, generation_mode="reference", **overrides,
) -> InitialTimetable:
    """Convenience wrapper for CLI/UI use with the normalized JSON files."""
    from .inputs import load_inputs

    return construct_initial_timetable(
        load_inputs(dataset_path, settings_path, **overrides), generation_mode=generation_mode,
    )

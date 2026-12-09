"""Measure changes from a baseline without repairing or generating a timetable."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from .constraints import ValidationStatus, check_placement, validate_timetable
from .inputs import Assignment, Meeting, SchedulingInputs, TimeWindow


@dataclass(frozen=True)
class FieldChange:
    block_id: str
    baseline_block_id: str
    source_cell: str | None
    field: str
    before: str | int | tuple[str, int]
    after: str | int | tuple[str, int]
    reason_codes: tuple[str, ...] = ()


@dataclass(frozen=True)
class PlacementComparison:
    compared_meetings: int
    changed_meetings: int
    day_changes: int
    time_changes: int
    room_changes: int


@dataclass(frozen=True)
class ReschedulingChanges:
    mandatory_corrections: tuple[FieldChange, ...]
    optional_changes: tuple[FieldChange, ...]
    optional_changed_meetings: int
    optional_time_changes: int
    optional_room_changes: int
    total_changed_meetings: int
    added_blocks: tuple[str, ...]
    removed_blocks: tuple[str, ...]
    comparison: PlacementComparison | None = None


def _snapshot(inputs, meetings):
    assignments = {}
    for meeting in meetings:
        block = inputs.blocks.get(meeting.block_id)
        start = inputs.calendar.slots.get(meeting.start_slot_id)
        if block is None or start is None or meeting.block_id in assignments:
            raise ValueError(f"Cannot compare a placement without a unique known block and start: {meeting.block_id}")
        end = meeting.end_minute
        if end is None:
            if meeting.occupied_slot_ids is not None:
                claimed = meeting.occupied_slot_ids
                last = inputs.calendar.slots.get(claimed[-1]) if claimed else None
            else:
                span = inputs.calendar.block_span(start, block)
                last = span[-1] if span else None
            if last is None or last.time.weekday != start.time.weekday:
                raise ValueError(f"Cannot resolve the end of {block.id} for comparison")
            end = last.time.end
        teachers = meeting.teacher_label_ids
        if teachers is None:
            teachers = inputs.teachers_for(block.offering)
            if meeting.teacher_label_id is not None:
                teachers = (meeting.teacher_label_id, *teachers[1:])
        assignments[block.id] = Assignment(
            TimeWindow(start.time.weekday, start.time.start, end),
            teachers[0], meeting.room_code, tuple(teachers),
        )
    return assignments


def _attributes(assignment):
    time = assignment.time
    return {
        "weekly_start": (time.weekday, time.start),
        "duration": time.end - time.start,
        "teacher": ", ".join(assignment.teacher_label_ids),
        "room": assignment.room_code,
    }


def _mandatory_reasons(inputs, block, field, original):
    """Check whether any individually legal placement retains one baseline value."""
    if field == "duration":
        return ("REQUIRED_DURATION",)
    if field == "teacher":
        code = "APPROVED_TEACHER_SUBSTITUTION" if block.offering.id in inputs.approved_substitutions else "FIXED_TEACHER_ASSIGNMENT"
        return (code,)
    if field == "weekly_start":
        slot = inputs.calendar.slots_by_start.get(original)
        if slot is None:
            return ("INVALID_CALENDAR_SLOT",)
        choices = ((slot.id, room) for room in inputs.rooms)
    else:
        choices = ((slot_id, original) for slot_id in inputs.calendar.slots)

    common_reasons = None
    all_reasons = set()
    for slot_id, room in choices:
        _, issues = check_placement(inputs, block, Meeting(block.offering.id, block.index, slot_id, room))
        if not issues:
            return ()
        codes = {issue.code for issue in issues}
        all_reasons.update(codes)
        common_reasons = codes if common_reasons is None else common_reasons & codes
    return tuple(sorted(common_reasons or all_reasons))


def compare_rescheduling(
    inputs: SchedulingInputs,
    meetings: Iterable[Meeting],
    *,
    baseline: Iterable[Meeting] | None = None,
    baseline_inputs: SchedulingInputs | None = None,
    block_matches: Mapping[str, str] | None = None,
) -> ReschedulingChanges:
    """Compare a validated candidate with the published or supplied baseline.

    Pass the old inputs if the calendar or contact plan changed. By default, match
    shared block IDs. An explicit ``block_matches`` is the complete one-to-one
    mapping from old IDs to new IDs. Added and removed blocks are separate counts.
    """
    meetings = tuple(meetings)
    result = validate_timetable(inputs, meetings)
    if result.status is ValidationStatus.INVALID:
        codes = ", ".join(sorted({issue.code for issue in result.hard_violations}))
        raise ValueError(f"Rescheduling comparison requires a feasible candidate: {codes}")

    old_inputs = baseline_inputs if baseline_inputs is not None else inputs
    before = _snapshot(old_inputs, old_inputs.published if baseline is None else baseline)
    after = _snapshot(inputs, meetings)
    matches = {key: key for key in before.keys() & after.keys()} if block_matches is None else dict(block_matches)
    matched_new = set(matches.values())
    if matches.keys() - before.keys() or matched_new - after.keys() or len(matched_new) != len(matches):
        raise ValueError("Block matches must be one-to-one between existing baseline and candidate blocks")

    mandatory = []
    optional = []
    changed = set()
    day_changes = time_changes = room_changes = 0
    for old_id, new_id in sorted(matches.items()):
        original_assignment, new_assignment = before[old_id], after[new_id]
        day_changes += original_assignment.time.weekday != new_assignment.time.weekday
        time_changes += original_assignment.time.start != new_assignment.time.start
        room_changes += original_assignment.room_code != new_assignment.room_code
        old, new = _attributes(original_assignment), _attributes(new_assignment)
        for name, original in old.items():
            if original == new[name]:
                continue
            reasons = _mandatory_reasons(inputs, inputs.blocks[new_id], name, original)
            change = FieldChange(new_id, old_id, old_inputs.blocks[old_id].source_cell, name, original, new[name], reasons)
            changed.add(new_id)
            (mandatory if reasons else optional).append(change)
    comparison = PlacementComparison(len(matches), len(changed), day_changes, time_changes, room_changes) if matches else None
    return ReschedulingChanges(
        tuple(mandatory), tuple(optional), len({change.block_id for change in optional}),
        sum(change.field == "weekly_start" for change in optional),
        sum(change.field == "room" for change in optional), len(changed),
        tuple(sorted(after.keys() - matched_new)), tuple(sorted(before.keys() - matches.keys())), comparison,
    )

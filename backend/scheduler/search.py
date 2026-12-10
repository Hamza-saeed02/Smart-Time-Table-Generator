"""Individually legal placements and shared, bounded whole-block moves."""

from collections import defaultdict
from dataclasses import dataclass, replace
from random import Random

from .constraints import CheckedMeeting, check_placement, occupied_resource_keys
from .initial_timetable import PlacementFailure, _room_candidates
from .inputs import Meeting, SchedulingInputs, room_period_status


@dataclass(frozen=True, slots=True)
class Placement:
    meeting: Meeting
    checked: CheckedMeeting
    occupancy: frozenset[tuple[str, str, str]]


Schedule = tuple[Placement, ...]


def _nonoverlapping_count(windows):
    """Earliest finish maximizes the number of disjoint intervals in one room/day."""
    end = count = 0
    for start, finish in sorted(windows, key=lambda window: (window[1], window[0])):
        if start >= end:
            count += 1
            end = finish
    return count


class _LabCapacity:
    def __init__(self, inputs):
        self.inputs = inputs
        self.required = sum(block.offering.kind == "LAB" for block in inputs.blocks.values())
        self.windows = defaultdict(lambda: (set(), set(), set(), set()))
        self.confirmed_slots = {}

    def observe(self, checked, issues):
        codes = {issue.code for issue in issues}
        if codes & {"ROOM_TYPE_MISMATCH", "ROOM_OVER_CAPACITY", "UNKNOWN_ROOM"}:
            return
        room, time = checked.assignment.room_code, checked.assignment.time
        theoretical, restricted, usable, confirmed = self.windows[room, time.weekday]
        interval = (time.start, time.end)
        theoretical.add(interval)
        if codes & {"ROOM_UNAVAILABLE", "ROOM_SLOT_UNAVAILABLE", "ROOM_OUTSIDE_AUTHORIZED_WINDOW"}:
            return
        restricted.add(interval)
        if "EXTERNAL_ROOM_BOOKING" in codes:
            return
        usable.add(interval)
        if room not in self.confirmed_slots:
            self.confirmed_slots[room] = {slot.id for slot in self.inputs.calendar.slots.values()
                                          if room_period_status(self.inputs, room, slot) == "AVAILABLE"}
        if self.confirmed_slots[room].issuperset(checked.occupied_slot_ids):
            confirmed.add(interval)

    def report(self):
        theoretical, restricted, usable, confirmed = (sum(_nonoverlapping_count(group[index])
                                                            for group in self.windows.values()) for index in range(4))
        status = "NO_LAB_REQUIREMENTS"
        if self.required:
            if usable < self.required:
                status = "ROOM_CAPACITY_SHORTAGE"
            elif confirmed < self.required:
                status = "DEPENDS_ON_UNKNOWN_AVAILABILITY"
            else:
                status = "ROOM_CAPACITY_BOUND_MET"
        return dict(required=self.required, theoretical=theoretical, after_room_restrictions=restricted,
                    possible_upper_bound=usable, confirmed_usable=confirmed, unknown_capacity=usable - confirmed,
                    status=status)


class PlacementSpace:
    """Build domains with the existing validator; no independent feasibility rules."""

    def __init__(self, inputs: SchedulingInputs):
        self.inputs = inputs
        self.blocks = tuple(inputs.blocks.values())
        self.domains: list[tuple[Placement, ...]] = []
        self.by_slot: list[dict[str, list[Placement]]] = []
        self.lookup: list[dict[tuple[str, str], Placement]] = []
        self.teacher_days: dict[str, set[str]] = defaultdict(set)
        self.failures = []
        lab_capacity = _LabCapacity(inputs)
        unlocked = replace(inputs, locks={}) if inputs.locks else inputs
        for block in self.blocks:
            teachers = inputs.teachers_for(block.offering)
            lock = inputs.locks.get(block.id)
            rooms = _room_candidates(inputs, block, None, inputs.preferred_rooms)
            by_slot = defaultdict(list)
            domain = []
            reasons = set()
            for slot in inputs.calendar.slots.values():
                for room in rooms:
                    meeting = Meeting(
                        block.offering.id, block.index, slot.id, room, teachers[0],
                        teacher_label_ids=teachers if len(teachers) > 1 else None,
                    )
                    checked, issues = check_placement(unlocked, block, meeting)
                    if block.offering.kind == "LAB" and checked is not None:
                        lab_capacity.observe(checked, issues)
                    if issues:
                        reasons.update(issue.code for issue in issues)
                        continue
                    for teacher in teachers:
                        self.teacher_days[teacher].add(slot.time.weekday)
                    if lock is not None:
                        _, issues = check_placement(inputs, block, meeting)
                        if issues:
                            reasons.update(issue.code for issue in issues)
                            continue
                    placement = Placement(meeting, checked, frozenset(occupied_resource_keys(checked)))
                    domain.append(placement)
                    by_slot[slot.id].append(placement)
            if not domain:
                self.failures.append(PlacementFailure(
                    block.id, block.source_cell, tuple(sorted(reasons or {"NO_COMPATIBLE_ROOM"})),
                    f"No individually legal placement exists for {block.id}.",
                ))
            self.domains.append(tuple(domain))
            self.by_slot.append(dict(by_slot))
            self.lookup.append({(p.meeting.start_slot_id, p.meeting.room_code): p for p in domain})
        self.movable = tuple(i for i, domain in enumerate(self.domains) if len(domain) > 1)
        self.time_movable = tuple(i for i in self.movable if len(self.by_slot[i]) > 1)
        self.lab_capacity = lab_capacity.report()
        if not self.failures:
            self.failures.extend(self._room_capacity_failures())

    def _room_capacity_failures(self):
        """Prove a shortage if even the union of legal room intervals is too small."""
        required = defaultdict(int)
        intervals = defaultdict(set)
        for block, domain in zip(self.blocks, self.domains):
            kind = block.offering.kind
            required[kind] += 1
            for placement in domain:
                time = placement.checked.assignment.time
                intervals[kind, placement.meeting.room_code, time.weekday].add((time.start, time.end))
        capacity = defaultdict(int)
        for (kind, _, _), windows in intervals.items():
            capacity[kind] += _nonoverlapping_count(windows)
        for kind, count in sorted(required.items()):
            if capacity[kind] < count:
                yield PlacementFailure(
                    "", None, ("ROOM_CAPACITY_BOUND",),
                    f"{count} {kind} sessions need rooms, but the allowed room/time placements fit at most "
                    f"{capacity[kind]} non-overlapping {kind} sessions, even before teacher and section clashes.",
                )

    def encode(self, meetings):
        by_id = {meeting.block_id: meeting for meeting in meetings}
        return tuple(
            choices[(by_id[block.id].start_slot_id, by_id[block.id].room_code)]
            for block, choices in zip(self.blocks, self.lookup)
        )

    def repair(self, inherited, rng: Random):
        """Keep compatible placements and fill gaps using bounded MRV backtracking."""
        if self.failures:
            return None
        assigned = list(inherited)
        order = list(range(len(assigned)))
        rng.shuffle(order)
        # Locks and other singleton domains cannot give up their placement.
        order.sort(key=lambda i: len(self.domains[i]) != 1)
        occupied = set()
        pending = []
        for index in order:
            domain = self.domains[index]
            option = domain[0] if len(domain) == 1 else assigned[index]
            if option is not None and occupied.isdisjoint(option.occupancy):
                assigned[index] = option
                occupied.update(option.occupancy)
            elif len(domain) == 1:
                return None
            else:
                assigned[index] = None
                pending.append(index)

        budget = len(pending) + 72

        def fill(remaining):
            nonlocal budget
            if not remaining:
                return True
            if budget <= 0:
                return False
            budget -= 1
            best = None
            for index in remaining:
                available = [p for p in self.domains[index] if occupied.isdisjoint(p.occupancy)]
                if not available:
                    return False
                span = available[0].checked.assignment.time
                rank = (len(available), span.start - span.end)
                if best is None or rank < best[0]:
                    best = (rank, index, available)
            _, index, available = best
            next_remaining = tuple(item for item in remaining if item != index)
            rng.shuffle(available)
            for option in available:
                assigned[index] = option
                occupied.update(option.occupancy)
                if fill(next_remaining):
                    return True
                occupied.difference_update(option.occupancy)
                if budget <= 0:
                    break
            assigned[index] = None
            return False

        return tuple(assigned) if fill(tuple(pending)) else None

    def variant(self, schedule: Schedule, rng: Random):
        """Partially rebuild a seed with a randomized placement order."""
        if not self.movable:
            return schedule
        inherited = list(schedule)
        for index in rng.sample(self.movable, min(len(self.movable), 2 + len(schedule) // 24)):
            inherited[index] = None
        return self.repair(inherited, rng)

    def student_neighbour(self, schedule: Schedule, rng: Random, student_cost, target_days):
        """Propose moves that address the affected sections' student penalties."""
        section_weeks = defaultdict(lambda: defaultdict(list))
        for placement in schedule:
            day = placement.checked.assignment.time.weekday
            for group in placement.checked.block.offering.group_ids:
                section_weeks[group][day].append(placement)
        occupied = set().union(*(placement.occupancy for placement in schedule))

        # Opening a day for a heavy week needs two moves at once to avoid a new one-class day.
        if rng.random() < 0.2:
            spread = self._spread_student_week(schedule, rng, section_weeks, target_days, occupied)
            if spread is not None:
                return spread

        lone_sections = {group for group, week in section_weeks.items()
                         if len(week) > 1 and any(len(entries) == 1 for entries in week.values())}
        lone_targets = [index for index in self.time_movable
                        if not lone_sections.isdisjoint(schedule[index].checked.block.offering.group_ids)]
        targets = rng.sample(lone_targets, min(4, len(lone_targets)))
        targets += rng.sample(self.time_movable, min(3, len(self.time_movable)))
        best_change, best_move = -1e-12, None
        for index in dict.fromkeys(targets):
            current = schedule[index]
            free = occupied - current.occupancy
            groups = current.checked.block.offering.group_ids
            origin = current.checked.assignment.time.weekday
            week = {(group, day): list(section_weeks[group].get(day, ()))
                    for group in groups for day in self.inputs.calendar.slots_by_day}
            before = student_cost(week)
            for group in groups:
                week[group, origin].remove(current)
            starts = list(self.by_slot[index].values())
            rng.shuffle(starts)
            for options in starts:
                if options[0].meeting.start_slot_id == current.meeting.start_slot_id:
                    continue
                placement = next((option for option in options if free.isdisjoint(option.occupancy)), None)
                if placement is None:
                    continue
                destination = placement.checked.assignment.time.weekday
                for group in groups:
                    week[group, destination].append(placement)
                change = student_cost(week) - before
                for group in groups:
                    week[group, destination].pop()
                if change < best_change:
                    best_change, best_move = change, (index, placement)
        if best_move is None:
            return None
        index, placement = best_move
        updated = list(schedule)
        updated[index] = placement
        return tuple(updated)

    def _spread_student_week(self, schedule, rng, section_weeks, target_days, occupied):
        heavy_sections = [group for group, week in section_weeks.items() if len(week) < target_days[group]]
        if not heavy_sections:
            return None
        group = rng.choice(heavy_sections)
        week = section_weeks[group]
        sources = [(index, schedule[index].checked.assignment.time.weekday) for index in self.time_movable
                   if group in schedule[index].checked.block.offering.group_ids]
        sources = [(index, day) for index, day in sources if len(week[day]) >= 3]
        if len(sources) < 2:
            return None
        rng.shuffle(sources)
        index, origin = sources[0]
        other = next((peer for peer, day in sources[1:] if day != origin or len(week[day]) >= 4), None)
        if other is None:
            return None
        options_by_day = []
        for position in (index, other):
            options = defaultdict(list)
            for placements in self.by_slot[position].values():
                day = placements[0].checked.assignment.time.weekday
                if day not in week:
                    options[day].extend(placements)
            options_by_day.append(options)
        first, second = options_by_day
        destinations = [day for day in first if day in second]
        rng.shuffle(destinations)
        free = occupied - schedule[index].occupancy - schedule[other].occupancy
        for day in destinations:
            proposal = self._place_pair(schedule, index, other, free, first[day], second[day], rng)
            if proposal is not None:
                return proposal
        return None

    def neighbour(self, schedule: Schedule, rng: Random):
        if not self.movable:
            return None
        occupied = set().union(*(option.occupancy for option in schedule))
        for _ in range(10):
            index = rng.choice(self.movable)
            current = schedule[index]
            free = occupied - current.occupancy
            mode = rng.randrange(3)
            if mode == 2 and len(self.movable) > 1:
                other = rng.choice(self.movable)
                if other != index:
                    swapped = self._swap(schedule, index, other, free, rng)
                    if swapped is not None:
                        return swapped
                continue
            options = self.domains[index]
            if mode == 1:
                options = self.by_slot[index][current.meeting.start_slot_id]
            eligible = [p for p in options if p is not current and free.isdisjoint(p.occupancy)]
            if eligible:
                updated = list(schedule)
                updated[index] = rng.choice(eligible)
                return tuple(updated)
        return None

    def _swap(self, schedule, index, other, occupied, rng):
        first, second = schedule[index], schedule[other]
        if first.meeting.start_slot_id == second.meeting.start_slot_id:
            return None
        occupied.difference_update(second.occupancy)
        first_options = list(self.by_slot[index].get(second.meeting.start_slot_id, ()))
        second_options = list(self.by_slot[other].get(first.meeting.start_slot_id, ()))
        return self._place_pair(schedule, index, other, occupied, first_options, second_options, rng)

    def _place_pair(self, schedule, index, other, occupied, first_options, second_options, rng):
        rng.shuffle(first_options)
        rng.shuffle(second_options)
        for left in first_options:
            if not occupied.isdisjoint(left.occupancy):
                continue
            for right in second_options:
                if occupied.isdisjoint(right.occupancy) and left.occupancy.isdisjoint(right.occupancy):
                    updated = list(schedule)
                    updated[index], updated[other] = left, right
                    return tuple(updated)
        return None

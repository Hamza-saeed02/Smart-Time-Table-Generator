"""Shared student and teacher soft penalties and the optional-disruption objective."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field

from .schema import resolve_soft_weights
from .search import PlacementSpace, Schedule
from .student_convenience import StudentConvenience


FITNESS_MODEL = "student-convenience-v1"
BALANCED_WEEK_FITNESS_MODEL = "student-convenience-v2"
BALANCED_WEEK_WEIGHTS = {"student_workload": 24, "preferred_hours": 24}


@dataclass(frozen=True)
class Penalty:
    raw: float
    bound: float
    weight: float
    weighted: float


@dataclass(frozen=True)
class Score:
    soft: float
    objective: float
    penalties: dict[str, Penalty]
    preference_teachers_known: int
    teaching_teachers: int
    optional_changed_meetings: int
    optional_time_changes: int
    optional_room_changes: int
    fitness_model: str = FITNESS_MODEL
    student_metrics: dict[str, float | None] = field(default_factory=dict)


class Objective:
    def __init__(self, space: PlacementSpace, weights, *, repair=False, published=None, fitness_model=FITNESS_MODEL):
        inputs = space.inputs
        self.calendar = inputs.calendar
        self.repair = repair
        self.fitness_model = fitness_model
        balanced_week = fitness_model == BALANCED_WEEK_FITNESS_MODEL
        defaults = BALANCED_WEEK_WEIGHTS if balanced_week else {}
        self.weights = resolve_soft_weights(defaults, inputs.soft_weights, weights)
        self.student_convenience = StudentConvenience(space, balanced_week=balanced_week)
        self.minutes = self.calendar.spacing is None or any(block.duration_minutes for block in space.blocks)
        self.preferences = inputs.teacher_preferences
        self.teacher_days = space.teacher_days
        self.teachers = {
            teacher for block in space.blocks for teacher in inputs.teachers_for(block.offering)
        }
        self.known_preferences = sum(self.preferences.get(teacher) is not None for teacher in self.teachers)
        offerings = Counter(block.offering.id for block in space.blocks)
        max_preference = max_workload = 0
        for block, options in zip(space.blocks, space.domains):
            teachers = inputs.teachers_for(block.offering)
            periods = max((len(p.checked.occupied_slot_ids) for p in options), default=0)
            max_preference += periods * sum(bool(self.preferences.get(teacher)) for teacher in teachers)
            max_workload += len(teachers) * max((self._work(p) for p in options), default=0)
        self.bounds = dict(
            **self.student_convenience.bounds,
            teacher_preferences=max_preference,
            spread=sum(count - 1 for count in offerings.values()),
            teacher_workload=max_workload,
            room_changes=sum(len(block.offering.group_ids) for block in space.blocks),
        )
        if balanced_week:
            # Each one-class day costs one point; the remaining penalties together cost less than one.
            scale = 1 + sum(self.weights.values())
            self.weights = {name: weight / scale for name, weight in self.weights.items()}
            self.weights["single_meeting_days"] = self.bounds["single_meeting_days"]

        # An attribute only adds disruption if some individually legal placement
        # could have retained it, as in the rescheduling report.
        baseline = inputs.published if published is None else published
        original = {meeting.block_id: meeting for meeting in baseline}
        self.before = {}
        for block, options in zip(space.blocks, space.domains):
            if block.id in original:
                meeting = original[block.id]
                self.before[block.id] = (
                    meeting.start_slot_id if any(p.meeting.start_slot_id == meeting.start_slot_id for p in options) else None,
                    meeting.room_code if any(p.meeting.room_code == meeting.room_code for p in options) else None,
                )

    def _work(self, option):
        if not self.minutes:
            return option.checked.block.periods
        time = option.checked.assignment.time
        return time.end - time.start

    def student_cost(self, group_days):
        """Evaluate the student terms for whole weeks of a subset of sections."""
        raw, _ = self.student_convenience.penalties({key: entries for key, entries in group_days.items() if entries})
        return sum(self.weights[name] * value / self.bounds[name] for name, value in raw.items() if self.bounds[name])

    def assess(self, schedule: Schedule):
        group_days, room_days = defaultdict(list), defaultdict(list)
        offering_days, workload = Counter(), Counter()
        preference = changed = changed_time = changed_room = 0
        for option in schedule:
            meeting, checked = option.meeting, option.checked
            offering = checked.block.offering
            day = checked.assignment.time.weekday
            slots = checked.occupied_slot_ids
            offering_days[offering.id, day] += 1
            for group in offering.group_ids:
                group_days[group, day].append(option)
                room_days[group, day, offering.kind].append(option)
            for teacher in checked.assignment.teacher_label_ids:
                workload[teacher, day] += self._work(option)
                avoid = self.preferences.get(teacher)
                if avoid:
                    preference += sum(slot in avoid for slot in slots)
            previous = self.before.get(checked.block.id)
            if previous is not None:
                start, room = previous
                moved = start is not None and start != meeting.start_slot_id
                changed_rooms = room is not None and room != meeting.room_code
                changed += moved or changed_rooms
                changed_time += moved
                changed_room += changed_rooms

        unbalanced = 0.0
        for teacher in sorted(self.teachers):
            loads = [workload[teacher, day] for day in sorted(self.teacher_days[teacher])]
            if loads:
                target = sum(loads) / len(loads)
                unbalanced += sum(abs(load - target) for load in loads) / 2
        room_changes = 0
        for entries in room_days.values():
            rooms = [option.meeting.room_code for option in sorted(entries, key=lambda p: p.checked.assignment.time.start)]
            room_changes += sum(first != second for first, second in zip(rooms, rooms[1:]))

        student_penalties, student_metrics = self.student_convenience.penalties(group_days)
        raw = dict(
            **student_penalties,
            teacher_preferences=preference, spread=sum(count - 1 for count in offering_days.values()),
            teacher_workload=unbalanced, room_changes=room_changes,
        )
        penalties = {}
        for name, penalty in raw.items():
            bound, weight = self.bounds[name], self.weights[name]
            penalties[name] = Penalty(penalty, bound, weight, weight * penalty / bound if bound else 0.0)
        soft = sum(penalty.weighted for penalty in penalties.values())
        objective = soft
        if self.repair:
            base = len(self.before) + 1
            objective = ((changed * base + changed_time) * base + changed_room) + soft / (1 + sum(self.weights.values()))
        return Score(
            soft, objective, penalties, self.known_preferences, len(self.teachers),
            changed, changed_time, changed_room, fitness_model=self.fitness_model, student_metrics=student_metrics,
        )

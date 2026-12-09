"""Section-level preferences measured on a complete, feasible timetable."""

from collections import Counter, defaultdict

from .constraints import slot_allowed_for_group
from .inputs import TimeWindow


class StudentConvenience:
    def __init__(self, space):
        inputs = space.inputs
        calendar = inputs.calendar
        self.policy = inputs.student_convenience
        self.period_minutes = {slot.id: slot.time.end - slot.time.start for slot in calendar.slots.values()}
        self.following = {}
        for slot in calendar.slots.values():
            next_slot = calendar.next_period(slot)
            if next_slot is None:
                continue
            if slot.time.end < next_slot.time.start:
                interval = TimeWindow(slot.time.weekday, slot.time.end, next_slot.time.start)
                if any(interval.overlaps(closure) for closure in calendar.closures):
                    continue
            self.following[slot.id] = next_slot.id

        blocks_per_group = Counter(group for block in space.blocks for group in block.offering.group_ids)
        self.eligible = {}
        self.day_capacity = {}
        for group_id in blocks_per_group:
            group = inputs.attendance_groups[group_id]
            for day, slots in calendar.slots_by_day.items():
                eligible = tuple(slot for slot in slots if slot_allowed_for_group(calendar, slot, group)
                                 and not any(slot.time.overlaps(window) for window in calendar.closures)
                                 and (not self.policy.enforce_time_window
                                      or not self.policy.outside_window_minutes(slot.time.start, slot.time.end)))
                self.eligible[group_id, day] = eligible
                self.day_capacity[group_id, day] = sum(self.period_minutes[slot.id] for slot in eligible)

        required_minutes = Counter()
        contact_bound = period_bound = 0
        for block, by_slot in zip(space.blocks, space.by_slot):
            # The rooms at a given start all have the same teaching span.
            spans = [options[0].checked.occupied_slot_ids for options in by_slot.values()]
            durations = [sum(self.period_minutes[slot] for slot in span) for span in spans]
            minimum = min(durations, default=0)
            for group in block.offering.group_ids:
                required_minutes[group] += minimum
            contact_bound += len(block.offering.group_ids) * max(durations, default=0)
            period_bound += len(block.offering.group_ids) * max(map(len, spans), default=0)

        self.minimum_days = {}
        self.short_day_minutes = {}
        gap_bound = attendance_bound = 0
        for group_id, block_count in blocks_per_group.items():
            capacities = sorted((self.day_capacity[group_id, day] for day in calendar.slots_by_day
                                 if self.day_capacity[group_id, day]), reverse=True)
            # Compulsory contact minutes cannot also be idle time.
            gap_bound += max(0, sum(capacities) - required_minutes[group_id])
            remaining = required_minutes[group_id]
            minimum_days = 0
            for capacity in capacities:
                if remaining <= 0:
                    break
                minimum_days += 1
                remaining -= capacity
            self.minimum_days[group_id] = minimum_days
            eligible_periods = sum(len(self.eligible[group_id, day]) for day in calendar.slots_by_day)
            # A short trip is roughly less than two teaching periods on this group's calendar.
            self.short_day_minutes[group_id] = 2 * sum(capacities) / eligible_periods if eligible_periods else 0
            maximum_days = min(len(capacities), block_count)
            if maximum_days > minimum_days:
                attendance_bound += maximum_days - minimum_days + maximum_days / 2

        self.bounds = dict(
            gaps=gap_bound,
            consecutive_periods=period_bound,
            attendance_days=attendance_bound,
            student_workload=2 * contact_bound,
            preferred_hours=sum(self.policy.outside_window_minutes(slots[0].time.start, slots[-1].time.end)
                                for slots in self.eligible.values() if slots),
        )

    def penalties(self, group_days):
        gaps = consecutive = attendance = workload = early = late = 0
        section_loads = defaultdict(list)
        for (group, day), entries in group_days.items():
            ordered = sorted(entries, key=lambda option: option.checked.assignment.time.start)
            start = ordered[0].checked.assignment.time.start
            end = ordered[-1].checked.assignment.time.end
            before_start, after_finish = self.policy.outside_window_parts(start, end)
            early += before_start
            late += after_finish

            contact = streak = 0
            previous = None
            for option in ordered:
                for slot in option.checked.occupied_slot_ids:
                    contact += self.period_minutes[slot]
                    streak = streak + 1 if self.following.get(previous) == slot else 1
                    consecutive += streak > 3
                    previous = slot

            # Exclude scheduled breaks and passing time from the interval students wait in.
            teachable = sum(max(0, min(end, slot.time.end) - max(start, slot.time.start))
                            for slot in self.eligible[group, day])
            gaps += teachable - contact
            section_loads[group].append((contact, self.day_capacity[group, day]))

        maximum = self.policy.max_daily_contact_minutes
        attendance_count = short_days = imbalance_minutes = 0
        for group, days in section_loads.items():
            loads = [contact for contact, _ in days]
            extra_days = max(0, len(loads) - self.minimum_days[group])
            attendance += extra_days
            attendance_count += len(loads)
            short = self.short_day_minutes[group]
            short_days += sum(contact < short for contact in loads)
            if extra_days:
                attendance += sum(max(0, 1 - contact / short) for contact in loads) / 2

            average = sum(loads) / len(loads)
            imbalance = sum(abs(contact - average) for contact in loads) / 2
            imbalance_minutes += imbalance
            if maximum is None:
                # Even a balanced timetable can fill each day too tightly. Use the
                # calendar's teaching capacity to measure load density without a fixed cap.
                intensity = sum(contact * contact / capacity for contact, capacity in days)
            else:
                intensity = sum(max(0, contact - maximum) for contact in loads)
            workload += imbalance + intensity

        penalties = dict(gaps=gaps, consecutive_periods=consecutive, attendance_days=attendance,
                         student_workload=workload, preferred_hours=early + late)
        metrics = dict(gap_minutes=gaps, excessive_periods=consecutive, attendance_days=attendance_count,
                       short_days=short_days, workload_imbalance_minutes=imbalance_minutes,
                       early_minutes=early if self.policy.earliest_start is not None else None,
                       late_minutes=late if self.policy.latest_finish is not None else None)
        return penalties, metrics

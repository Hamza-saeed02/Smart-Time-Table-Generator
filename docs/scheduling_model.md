# Fall 2026 scheduling model

**Status:** Implemented for the GA and SA comparison. This document uses the
original uniform Bahria instance to define the penalties and examples. The
[canonical profile format](profile_format.md) describes the additional Phase 4
inputs. The shared validator and objective apply per participating teacher and
group, with elapsed minutes used for workload when a duration-based or mixed
calendar is used. Bahria remains provisional pending confirmation of the inputs.

## 1. Scheduling entities

The legacy experiments below used local Bahria datasets and shared scheduling settings. Those inputs are not distributed. To try the same scheduling engine, use the [synthetic example](../sample_data/university-demo/) or supply an authorised dataset in the [canonical profile format](profile_format.md).

| Entity | Scheduling meaning |
| --- | --- |
| Course | A catalogue entry in `course_codes`, identified by its code. A code can have multiple `course_variants`; each variant preserves its own title, credits, and component type. `component_types` summarizes the variants. |
| Offering | One row in `offerings`, identified by offering ID. It links one variant to one attendance group and a workbook teacher label or synthetic instructor label. Several offerings may share a course code. |
| Section / attendance group | One `sections` or `allied_groups` record. A group is the resource checked for student clashes; its `group_sizes` entry supplies enrollment. `ALLIED-113` is a separate attendance group. |
| Teacher | The fixed `offerings.teacher_label_id` identifies the teacher assigned to each offering. Use one scheduling resource per distinct label ID in the current inputs. |
| Room | One room code with a type, capacity, and availability in `room_settings`. All six labs are general-purpose. |
| Calendar slot | An identified weekday period with a start, an end, and an attendance-group eligibility rule. `ALL_GROUPS` is open to all groups; `ALLIED_ONLY` is restricted to the Allied group. |
| Meeting block | One required weekly meeting for an offering. Each entry in `session_lengths_periods` creates one block with a fixed length. Identify it by `(offering_id, 1-based block index)`, for example `O-006/2`. |

The real instance has **66 codes, 100 offerings, and 132 required blocks**. The experimental instance has **101 codes, 135 offerings, and 178 required blocks**. The 31 real lab offerings are among the 100 offerings and span 21 codes. Component type comes from the linked variant. Keep source lecture and lab offerings and their requirements separate, even where a code appears with both types. `SEN 320` has two source variants in different sections; their relationship is unconfirmed. Credits, similar titles, and observed room types do not create additional blocks or prescribe a lecture–lab pairing.

### Fixed teacher assignments and unresolved aliases

The source workbook assigns the teacher for every real offering. All of an offering's blocks use that teacher for the entire run. A substitution requires an explicitly approved replacement for that offering, supplied as a run input before validation and search. Preserve the original label in the source and published baseline. Once supplied, the replacement is fixed for both algorithms.

Use all **46 distinct real teacher labels** as separate resources, or **54** with the eight synthetic teachers. The eight alias groups stored as provisional audit data do not merge labels for clash detection, availability, preferences, or workload scoring. Keep the unresolved `ODL/` composite label as recorded. A future confirmed roster can establish which labels share a clash resource; until then, clash checks are at the label level and cannot rule out conflicts across unresolved aliases.

### Verified inputs and assumptions

| Basis | What the model uses |
| --- | --- |
| Workbook / confirmed project specification | Course codes, types, credits, offering-to-group and teacher-label assignments, observed bookings, and the inventory of 10 lecture rooms and six general-purpose labs. The confirmed room rule places lectures in lecture rooms and labs in labs. |
| `ASSUMED` planning inputs | The 47-slot observed weekly grid (including four Allied-only slots), interpretation of clock times, observed block lengths as contact requirements, 45 seats per room, and 45 students per real group. The existing `ALL_PERMITTED_SLOTS` availability default with no supplied exceptions applies independently to each real teacher label and each room. Actual availability is unconfirmed; do not transfer settings between unresolved aliases. |
| `SYNTHETIC` experiment inputs | The additional offerings, groups, and instructors use their own labelled contact plans, enrollments, availability exceptions, and preferences. |
| Unconfirmed inputs | Real teacher preferences are `null`. Approved teaching hours, Friday prayer and CSP/event windows, and most room locations are unavailable. Use explicit settings or approved changes when supplied. The Friday gap in the provisional grid does not identify an official break. |

The penalty definitions, weights, and rescheduling priorities below are proposed modelling choices. The [academic report](exports/Smart-Time-Table-Generator-Assignment-3-Report.docx) documents the revision 3 data assumptions and verification limits.

## 2. Decision variables and domains

For each required block `b`, with fixed offering, component type, attendance group, and length `L_b`, choose a placement:

```text
x_b = (start_slot_id, room_code)
```

GA and SA can change the starting slot and room only. The timetable records the teacher from the fixed offering input; it is derived for validation, scoring, and display. Teachers do not participate in crossover, mutation, or neighborhood moves.

Let `span(b, s)` be the ordered `L_b` slots beginning at `s`. Use the configured start spacing (60 minutes on this grid). Each next slot must exist on the same weekday at exactly that spacing, and all slots must be eligible for the group. Adjacent entries in a sorted list are insufficient: `Fri-11:30` and `Fri-14:30` cannot form a two-period block. The block uses the same room and teacher from the first slot's start through the last slot's end, an interval of `60 × L_b − 5` elapsed minutes on the current grid. Its covered slots are derived from `x_b` and `L_b`, so neither solver can independently move a period within a block.

`D_b` is the set of individually legal placements for `b`, after applying the calendar, teacher, room, and capacity checks below. Placements of other meetings are checked separately for clashes. The Cartesian product has size `∏_b |D_b|`: roughly `10^332` combinations for the real instance and `10^446` for the experimental instance with current settings, before checking clashes. This makes brute-force enumeration impractical.

## 3. Hard constraints

Calendar, availability, and clash checks cover every occupied period of every block.

1. **Calendar and group eligibility.** `span(b, start_slot)` must exist, stay on one day, and contain only periods allowed for the attendance group. Apply closures supplied as hard constraints; if supplied as clock windows, use half-open intervals `[start, end)` and reject any overlap with the full block interval. For the current experiment, use the saved provisional grid and its eligibility rules.
2. **Fixed teacher and availability.** Use the offering's fixed assigned teacher or its explicitly approved replacement. Reject any different teacher declared in a candidate. Both the fixed teacher and the room must be available throughout the block, including every covered slot. A hard unavailable slot takes precedence over any preference.
3. **Room fit and compatibility.** Require `capacity(room) ≥ student_count(group)`. Every `LECTURE` block requires a lecture room, including blocks with a legacy lab booking in the published baseline. A `LAB` block may use any of `E-L`, `NW-L`, `PL1`, `PL2`, `SL1`, or `SL2` that meets the other constraints. Lab names do not restrict compatibility.
4. **No clashes.** For every slot `p` and every teacher, attendance group, and room `r`, the number of blocks using resource `r` and covering `p` must be at most one. On this common grid this checks overlaps across all periods, including a shorter block that would start inside a longer one. Each offering currently reserves its recorded attendance group, including electives; shared or split attendance requires confirmed group membership.
5. **Contact requirements and contiguity.** Place each required block exactly once with its prescribed length. For an offering with required lengths `[L_1, …, L_m]`, allocate exactly `m` blocks and `Σ L_i` weekly periods, preserving the individual lengths. For example, `[1, 2]` cannot be replaced with `[3]`. The observed three-period lab plan `[3]` occupies one consecutive block. Credits are retained separately; the contact patterns in the current settings are inferred from the workbook, pending confirmation.
6. **Unresolved projects.** `O-088` and `O-097` (`FYP 400`) and `O-106` (`ESC 499`) have `null` contact plans and no room-type mapping. Retain and report them as unresolved; there is no decision variable or timetable entry for them. A missing plan for a timed lecture or lab is an input error, not permission to omit it.

An institution can explicitly enforce preferred student teaching hours through
`student_convenience.enforce_time_window` in its policies. The preferred hours
are soft by default; workload, gaps, attendance, and consecutive-period
preferences are always soft.

## 4. Soft constraints and penalties

Calculate these nonnegative penalties on a **complete, feasible** timetable. All
scheduled sections contribute, including each section of a shared class. The
section selected in the UI only changes the view. An eligible period is one the
section is allowed to use under the calendar and any hard student-hours policy.
The definitions below describe the `student-convenience-v1` experiment model;
the Run screen uses the student week preferences described in §5.

1. **Student gaps (`gaps`).** For each section/day, take the minutes of eligible
   periods between the first class's start and the last class's finish and
   subtract the teaching minutes already occupied. Passing time, closed periods,
   lunch exclusions, and time before or after the day do not count. Moving an
   equally compact day earlier or later doesn't improve the gap term by itself.
2. **Consecutive teaching periods (`consecutive_periods`).** For each section,
   charge one per period beyond three in a continuous run. A three-period lab
   alone has no penalty. A free period, unlinked calendar interval, scheduled
   no-teaching break, or day boundary ends a run. Ordinary passing time between
   linked periods does not. Teacher runs are not counted here.
3. **Student attendance days (`attendance_days`).** Charge for days beyond a
   lower bound: the fewest days whose eligible-minute capacity could fit the
   required teaching minutes. This bound comes from the calendar and placement
   domains; it is not a promise that dependencies permit that many days. When
   extra days are used, add half a day times the fractional shortfall on each
   day below two average eligible periods of contact time.
4. **Daily student workload (`student_workload`).** Use teaching minutes (sum of
   the occupied periods' lengths, excluding passing time). Add half the sum of
   the absolute deviations from that section's average across days it attends.
   Add contact minutes over the preferred daily limit, if set. Otherwise add
   each active day's contact minutes times its fraction of eligible minutes
   occupied. This penalizes densely packed days even if their loads are equal.
5. **Student start and finish times (`preferred_hours`).** Add minutes before
   the preferred start and after the preferred finish using each section/day's
   actual first start and last finish. Unconfigured bounds contribute nothing.
   This replaces the old last-slot lecture heuristic.
6. **Teacher preferences (`teacher_preferences`).** For each assigned teacher,
   count occupied periods in their avoid list. Missing preferences contribute
   zero. Unavailability is enforced separately as a hard constraint.
7. **Spread across days (`spread`).** For each offering, charge for repeated
   sessions on the same day after the first. This is distinct from the number of
   trips a whole section makes; its lower weight allows compact timetables to
   trade against spreading one course's instruction.
8. **Daily teacher workload (`teacher_workload`).** For each teacher, compute
   half the sum of absolute deviations from their mean over days with legal
   placements. This uses teaching periods on a uniform grid, or elapsed minutes
   for mixed/duration-based plans. It measures staffing, not section workload.
9. **Room changes (`room_changes`).** Count room switches between successive
   sessions of the same component type for each section/day, including classes
   separated by breaks. This measures student movement, not differences from
   the imported timetable.

## 5. Fitness, weights, and feasibility

For a feasible candidate, minimize `Soft(x) = Σ_i w_i × (P_i / U_i)`. `P_i` is
the raw penalty and `U_i` is a fixed upper bound for the run. A zero bound gives
zero points. The default weights total 100; profile `soft_weights` and explicit
run weights can override them.

| Penalty | Weight `w_i` | Normalizer `U_i` |
| --- | ---: | --- |
| Student gaps | 25 | Eligible teaching minutes minus compulsory contact minutes (minimum across legal placements), summed across sections |
| Consecutive teaching periods | 16 | Maximum occupied periods summed over required section/session pairs |
| Student attendance days | 16 | Maximum possible trips minus the lower bound, plus up to half a day per trip where extra trips are possible |
| Daily student workload | 10 | Twice the maximum weekly contact minutes summed across sections |
| Student start and finish times | 8 | Maximum possible early and late minutes from the eligible calendar |
| Teacher preferences | 8 | Maximum occupied periods for teachers with nonempty avoid lists |
| Spread across days | 5 | Sum of `max(0, required sessions − 1)` across offerings |
| Daily teacher workload | 7 | Maximum weekly teaching load summed across teachers |
| Room changes | 5 | Number of required section/session pairs |

Gaps carry the most weight because they lengthen time on campus. Long runs and
extra trips are the next priorities. Load and preferred hours counter the
incentive to overpack days without turning either into a mandatory limit.
The two teaching perspectives remain separate: an improvement for students
can trade against course spread or teacher workload. Compare solvers on the
same inputs, policy, weights, and proposal budgets. Archived reports with
seven components use the earlier fitness formula; their numerical scores are
not comparable with new runs.

### Student week preferences on the Run screen

Interactive generation uses `student-convenience-v2`. Each day with exactly
one meeting for a section costs one point; a multi-period lab still counts
as one meeting. The remaining weights are divided by one plus their sum, so
their combined score is less than one point. This gives one-class days
priority even when avoiding one requires a late finish. The Results view
shows remaining one-class days and late finishes for the selected section.

If the profile supplies no preferred finish or daily teaching target, use
16:30 and 240 contact minutes, respectively, for scoring. An explicit start
at or after 16:30 suppresses that default finish. Estimate the number
of attendance days by filling the available days up to that daily target,
subject to each day's calendar capacity. Compact weeks can therefore be
favoured for light loads while heavier loads can spread out; contact minutes
above the daily target and imbalance across active days both add penalties.
Workload and preferred hours each have a default relative weight of 24,
unless overridden. GA and SA can propose relocations that improve the student
penalties for the affected sections. They can also move two meetings together
to open an extra day for a heavy week without creating a one-class day for
that section. The same hard validator applies to every run.
The Run screen defaults to Scratch with Simulated Annealing and a 240-proposal
budget. If the term has a published timetable, Reference is available under
**Advanced settings**.
Repair still ranks timetable disruption first. The comparison lab and the
assignment study runner use `student-convenience-v1` for reproducibility.

### Shared hard-constraint validation

GA and SA must call the same validator with the same frozen run inputs. It checks the full block list, derives coverage and fixed teachers from those inputs, and applies all hard constraints in §3 plus any approved locks. A missing block, extra or duplicate entry, or illegal placement counts as a hard violation. Over individually legal placements, add `max(0, n − 1)` for each resource/slot with `n` blocks. Report the total `H` and its causes separately. Only complete candidates with `H = 0` are eligible for soft scoring or selection as feasible. Run the same validator again on the final result before reporting success.

**Initial construction.** Precompute each block's legal placements. Place the block with the fewest currently clash-free options first, breaking ties by longer length and then seeded randomness. At each step choose a placement that is compatible with the blocks already placed. If the partial construction gets stuck, backtrack within budget or retry with another seeded ordering. Validate the complete timetable before using it to seed either solver.

**Repair.** Keep valid placements where possible. Remove illegal placements, release enough conflicting unlocked blocks to clear clashes, and reinsert missing blocks through legal time and room choices. Bounded backtracking can move other unlocked blocks if reinsertion stalls. Whole-block moves preserve the fixed teacher, attendance group, and duration. Validate the complete repair before accepting it; discard failed candidates.

If no validated timetable is found, report that outcome and the known blockers. An empty domain or incompatible hard locks can prove infeasibility for those inputs; a search or repair limit only establishes that the solver found no feasible timetable within budget. A partial candidate or invalid baseline cannot be returned as a valid final timetable.

## 6. Common representation for GA and SA

For each comparison case, both algorithms use the same dataset snapshot, effective settings and approved overrides, ordered meeting-block vector keyed by stable block IDs, hard constraints and validator, and the same soft penalties, normalizers, and weights. Rescheduling cases also use the same published baseline, mandatory corrections, and disruption objective. Both can propose a relocation, a room-only change, or a swap of start slots. A swap recomputes each block's own span and legal room options while each teacher stays with their offering. A candidate enters the search only after passing the shared validator, with repair if needed.

| Algorithm | Candidate generation and modification |
| --- | --- |
| Genetic algorithm (GA) | For a fresh timetable, build a population by randomized construction. For rescheduling, seed it with the repaired baseline and variants produced by feasible moves from that schedule. Crossover copies the placements of all blocks of an offering from one parent, chosen per offering. Mutation uses the common moves. Repair or discard infeasible offspring; rank feasible candidates by the shared objective and retain the best. |
| Simulated annealing (SA) | Start with one feasible timetable from the same construction, or the repaired baseline for rescheduling. Propose one neighbor with a common move. For feasible neighbors accept an improvement or tie, and accept a higher cost by `exp(−Δ / T)`, where `Δ` is the increase in the shared objective and `T > 0` is the current temperature. Cool using `T_next = α × T`, `0 < α < 1`, and retain the best feasible timetable seen. |

For a fresh schedule the shared cost is `Soft(x)`. For rescheduling it is the disruption-first objective below. Use matched case inputs and recorded seeds and budgets so solution quality and runtime can be compared reproducibly.

## 7. Rescheduling and minimum change

Keep the published timetable as a read-only baseline, including any invalid observed placements. Apply approved changes to the run inputs, such as a room closure or a teacher becoming unavailable. Start from the baseline, recheck placements, and keep unaffected assignments where possible. Expand the set of movable blocks if needed to find a feasible repair or reduce disruption. A user-designated lock fixes the meeting's day, start, duration, teacher, and room; report any conflict between a lock and a hard constraint. First obtain a complete timetable with `H = 0`, then compare feasible repairs by their optional changes to the published baseline.

### Legacy room exceptions

| Source cell | Block | Theory course | Published room |
| --- | --- | --- | --- |
| `G54` | `O-054/1` | `CEN 323` | `PL1` |
| `G80` | `O-080/1` | `SEN 321` | `NW-L` |

Preserve both records in the source and baseline. These are legacy baseline exceptions only: both placements violate the hard lecture-room requirement. Every valid generated timetable must place these blocks in lecture rooms. Report the two mandatory room corrections by block and source cell, with the published and selected rooms. Other meetings of the same course follow the same general room compatibility rule.

### Measuring mandatory and optional changes

Match surviving meetings by stable block IDs. When an approved contact plan changes the block indices, record which blocks still correspond; report unmatched additions and removals separately. A matched meeting is changed if any of its **weekday, local start time, elapsed duration in minutes, assigned teacher ID, or room code** differs from the baseline. Compare weekday and start together as one weekly start for scoring, and show each changed field in the report. Duration comes from the fixed contact plan and calendar grid; teacher comes from the fixed offering input. Changes to either come from approved inputs outside the search.

Classify mandatory changes before search. For each matched block with a nonempty placement domain, test whether any individually legal placement under the updated inputs and locks retains the baseline value for each attribute (weekly start, duration, teacher, or room). If none does, that attribute must change in every feasible repair. The two legacy rooms always meet this test: neither room is permitted for its lecture block. If a conflict rules out an entire placement but leaves a choice of which attribute or meeting to change, report the conflict as a repair trigger and count the selected differences towards optional disruption.

A mandatory room correction alone adds **zero** optional changed meetings. For example, if `O-054/1` can keep its published time in a lecture room, changing only `PL1` is mandatory; moving an otherwise legal weekly start as well adds one optional changed meeting. Report mandatory corrections and optional changes separately, with before/after values and the violated rule for each mandatory correction. A block can appear in both lists if it has different kinds of changes; count it once in the total number of changed meetings.

### Shared rescheduling objective

Among timetables with `H = 0`, minimize `(D_optional, D_optional_time, D_optional_room, Soft)` lexicographically, where:

- `D_optional` is the number of matched blocks with at least one optional difference.
- `D_optional_time` is the number with an optional change to the weekly start.
- `D_optional_room` is the number with an optional change to the room.

This favors preserving meeting times when repairs change the same number of meetings. Teacher and duration differences are reported when the corresponding inputs change; neither is an optimization term. An equivalent scalar cost for both algorithms is `((D_optional × K + D_optional_time) × K + D_optional_room) + Soft / (1 + Σ weights)`, where `K` is the number of matched blocks plus one. The soft score breaks ties after optional disruption. Report the best feasible repair found without claiming a global minimum unless it is established.

## 8. Worked examples from the real dataset

| Offering | Source variant | Attendance group and teacher | Required weekly blocks |
| --- | --- | --- | --- |
| `O-006` | `C003`, `CSC 113` Computer Programming, `LECTURE`, 3 credits; workbook row 6 | `SEC-003` (Semester 1 A), fixed teacher `T002` | `[1, 2]`: one 55-minute block and one 115-minute block in the interpreted grid |
| `O-007` | `C004`, `CSL 113` Computer Programming Lab, `LAB`, 1 credit; workbook row 7 | `SEC-003`, fixed teacher `T002` | `[3]`: one 175-minute contiguous block in the interpreted grid |

Applying the representation to the actual workbook bookings:

| Block and source cell | `x_b` = (start slot, room) | Occupied slots | Interpreted interval |
| --- | --- | --- | --- |
| `O-006/1`, `F6` | (`Mon-10:30`, `F5`) | `Mon-10:30` | Mon 10:30–11:25 |
| `O-006/2`, `H6` | (`Wed-09:30`, `FT7`) | `Wed-09:30`, `Wed-10:30` | Wed 09:30–11:25 |
| `O-007/1`, `H7` | (`Wed-11:30`, `PL1`) | `Wed-11:30`, `Wed-12:30`, `Wed-13:30` | Wed 11:30–14:25 |

`F5` and `FT7` are lecture rooms; `PL1` is one of the general-purpose labs. All three fit `SEC-003` under the assumed enrollment and capacities of 45. The Wednesday lecture and lab share a teacher and group, but their occupied slots do not overlap. The lecture has zero spread penalty because its two blocks are on different days. The separate lab is required because row 7 supplies an explicit lab offering. The workbook records the bookings; the contact lengths, 24-hour times, capacity, and availability checks here use the provisional settings.

## Unresolved modelling decisions

| Decision to confirm | Why it affects the model |
| --- | --- |
| Approved calendar, Allied hours, Friday prayer and CSP/event windows, and room closures | Confirm timings and whether each event is a teaching blackout, a scheduled activity, or a preference. This changes legal spans, gap counts, and the last-slot rule. |
| Official contact patterns and project requirements; the two uses of `SEN 320` | Confirm durations and allowed splits, and whether projects need blocks, eligible rooms, and attendance constraints. Until confirmed, retain observed patterns and report the three projects as unresolved. |
| Teacher roster, aliases, `ODL/`, and actual availability and preferences | Confirmed identities affect clash checks; supplied availability and preferences affect feasible placements and scoring. Until confirmed, distinct label IDs remain separate. Teacher substitutions require explicit approval for the offering. |
| Enrollment, elective/shared and Allied attendance, room capacities, and room locations | This determines who can clash, which rooms fit, and whether a future movement rule can include travel time or buildings. |
| Soft-policy and disruption priorities | Confirm whether consecutive lectures should be counted as blocks or periods, how compulsory breaks affect gaps, and whether the provisional weights and repair tie-breaks reflect department priorities. |
| Benchmark scope | Confirm whether the 101-code target includes the two project codes (the extended instance has 99 timed codes) and whether four synthetic semester sections meet the 16-section requirement. |

See the limitations section of the [academic report](exports/Smart-Time-Table-Generator-Assignment-3-Report.docx) for unresolved data and advisor decisions.

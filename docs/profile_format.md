# Profile format and Phase 4 scheduling inputs

Canonical `dataset.json` uses schema **2.0**, **2.1** for legacy matrix profiles,
or **2.2** for the separated staff occupancy evidence and bookings.
The saved manifest uses **1.1**;
existing v1.0 profile manifests continue to load. Profiles live in
`profiles/<institution>/terms/<term>/`. Additions in this document are optional
unless the related feature is used. See [`schema.py`](../backend/scheduler/schema.py)
for the complete validator and [University B](../tests/fixtures/university-b/)
for a small importable example.

## Calendar and contact blocks

- A uniform calendar sets `period_start_spacing_minutes` and
  `single_period_elapsed_minutes`. Its integer session lengths keep their
  original interpretation (e.g. `[1, 2]` means one single-period session and
  one consecutive two-period session). A missing grid position breaks a span.
- A mixed calendar omits both uniform fields. Periods retain an `id`, ISO
  weekday abbreviation (`Mon` through `Sun`), and local `start`/`end`. Two
  adjacent periods connect automatically when their boundaries touch. A
  period may name the immediate following period on that day with
  `next_period_id` to permit an intentional passing gap. It cannot skip a
  period or cross a day boundary.
- Each session in `offerings[].sessions` may also be `{ "periods": 2 }` or
  `{ "duration_minutes": 95 }`. An elapsed-duration session starts and ends at
  period boundaries and follows consecutive links. Its elapsed time includes
  any permitted gap; it reserves the room and participants through that gap.
- A hard recurring closure supplies `weekday`, `start`, and `end`. A hard
  one-off closure instead supplies `date` (`YYYY-MM-DD`); omit both times to
  close the whole day. With `room_code`, only that room closes, and the closure
  must carry `verification: "VERIFIED"`. The engine
  applies one-offs within the selected Monday-to-Sunday week. A weekly template
  warns when date-specific closures were omitted. Stored `hard: false`
  closures are descriptive; they are not a hard blackout.

Example extensions (shown as separate excerpts):

```json
{
  "periods": [
    {"id":"a", "weekday":"Mon", "start":"09:00", "end":"09:50", "next_period_id":"b", "verification":"VERIFIED"},
    {"id":"b", "weekday":"Mon", "start":"09:55", "end":"10:35", "verification":"VERIFIED"}
  ],
  "closures": [
    {"date":"2027-02-01", "hard":true, "verification":"VERIFIED"},
    {"date":"2027-02-08", "room_code":"HALL-1", "start":"09:30", "end":"10:00", "hard":true, "verification":"VERIFIED"}
  ],
  "verification":"VERIFIED"
}
```

## Shared participants and resources

An offering may use a single `group_id`/`teacher_id` or nonempty
`group_ids`/`teacher_ids` lists. If both forms are present, the singular ID
must equal the first member. All groups must be eligible for every occupied
period; known group sizes are added for room fit. Every assigned teacher is
checked for availability and conflicts. A shared offering creates one meeting
block per session and appears in each participating group's view.

Optional `dataset.resources` entries (`{"id":"kit-01","kind":"equipment"}`)
define capacity-one resources. Add `"resource_ids": ["kit-01"]` to all
offerings that need it. Overlaps are reported as `RESOURCE_CLASH` alongside
the existing `TEACHER_CLASH`, `SECTION_CLASH`, and `ROOM_CLASH` findings.

`teachers[].preferences.avoid_period_ids` lists soft time preferences. Use an
empty list for known no exclusions and `null` for unknown preferences.
`policies.json` provides `room_type_by_component`, optional `preferred_rooms`,
and optional `soft_weights`. Run settings can override soft weights without
changing the profile. A supplied `curriculum.json`
must have the same `term_id` as `dataset.term.id`; curriculum-linked academic
groups require explicit semesters. Provenance and verification are separate.

### Published occupancy and room availability

`baseline` stores published placements linked to their offerings, groups and
teachers. For a programme-only run, verified placements outside the scope
reserve their resources at the recorded times. The same holds apply in both
starting methods. `occupancy_verification` (schema 2.2) can explicitly verify
or qualify a baseline booking; otherwise the row's verification or exact
staff-source match establishes confidence. Full-term runs move the included
offerings together. A shared offering is in scope if any of its groups is.

`published_room_bookings` (schema 2.2) can record exact physical room bookings
for an unmodelled programme without inventing a course or contact plan. Give
each an `id`, `programme_id`, `section`, `room_code`, `weekday`, `start`,
`end`, and `verification`. Keep the source in `source_cell` and the recorded
teacher label in `teacher_label` where supplied. Verified rows reserve the
room even if their clock times do not align to the teaching grid. These rows
are room commitments only; a typed offering is needed to move a booking or
schedule its contact hours. Coverage warnings describe missing or unresolved
programme data.

Use `rooms[].availability` to configure independently verified room rules.
With `verification: "VERIFIED"`, `unavailable_period_ids` and
`unavailable_windows` block the room, and a nonempty `authorized_windows`
list restricts each meeting to windows covering its full elapsed interval.
Window records use `weekday`, `start`, and `end`. An explicitly verified
`default: "ALL_PERMITTED_SLOTS"` supplies positive availability on the
teaching grid, subject to closures and authorized-window limits.

Optional `dataset.room_availability_matrix.rooms` accepts independent
weekday intervals with `start`, `end`, `status` (`AVAILABLE`, `UNAVAILABLE`, or
`UNKNOWN`), and optional `source_cell`. Mark each observation or the matrix
`source` with `verification: "VERIFIED"` to use its claims. An overlapping
confirmed closure blocks a meeting. A period requires full positive coverage
to be confirmed available. Unconfirmed periods warn and can be used to
generate a provisional schedule. **Profiles → Room availability** shows
effective weekly periods separately from the evidence, source and confidence.

For the Bahria workbook, `room_occupancy_evidence` stores the original cached
values, formulas, their sheet/column references and comparisons against
published bookings, including omitted programmes and suspect formulas. Its
`1` and `0` mean a booking match and no booking match in the referenced sheets;
they never supply availability. Older staff imports with the erroneous matrix
interpretation are ignored by the scheduler. Reimport the workbook to save a
corrected revision and inspect **Profiles → Staff occupancy audit**.

The lab capacity report packs real consecutive lab intervals. It gives a
theoretical room/grid upper bound, the bound after confirmed room restrictions,
the bound after fixed external bookings, and the confirmed-only upper bound.
The difference from the confirmed-only bound is additional capacity dependent
on unknown availability. These are room-only upper bounds before teacher and
section clashes; a full feasible timetable still needs generation and validation.

### Student convenience policy

Use **Profiles → Edit configuration → Policies** to set preferences for the
institution and term. The following times are examples, not built-in rules:

```json
{
  "student_convenience": {
    "preferred_earliest_start": "09:00",
    "preferred_latest_finish": "17:00",
    "preferred_max_daily_contact_minutes": 300,
    "enforce_time_window": false
  },
  "soft_weights": {"gaps": 25, "consecutive_periods": 16, "attendance_days": 16}
}
```

Add these optional fields to the existing policy object. Omit either preferred
time to leave that boundary unrestricted. Set `enforce_time_window` to `true`
only if the configured hours are a mandatory institutional rule. The daily
contact limit is always soft. Existing profiles need no migration; the older
`consecutive_lectures` and `late_lectures` weight keys are accepted as aliases
for `consecutive_periods` and `preferred_hours`. See the
[scheduling model](scheduling_model.md#4-soft-constraints-and-penalties) for formulas.

## Standalone University B example (PowerShell)

```powershell
python -B scripts/profiles.py --root profiles-b import university-b/spring-2027 --dataset tests/fixtures/university-b/dataset.json --policies tests/fixtures/university-b/policies.json --curriculum tests/fixtures/university-b/curriculum.json
python -B scripts/profiles.py --root profiles-b run --programme BSIT --semester 3 --section GROUP-A --algorithm ga --seed 2
```

The explicit import initializes this store with University B as its sole
profile. `python -B scripts/serve.py --root profiles-b --no-seed` opens that
workspace in the web UI. A profile's `timetables/` contains immutable,
checksummed timetable snapshots; profile configuration history is stored
separately in `revisions/`. A snapshot can still be opened and exported after
the configuration changes. It can be used as a repair baseline only with its
recorded profile configuration revision, so older placements are never silently
interpreted against different academic inputs.

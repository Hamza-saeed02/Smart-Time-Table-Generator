# Smart Time Table Generator — demonstration narration

The clock marks the start of each on-screen cue. The live timetable uses fictional data. The Comparison Lab replays measured statistics from the saved Bahria Fall 2026 revision 3 experiment, with the underlying schedules and identifiers removed.

### 00:00 welcome

This is Smart Time Table Generator. It turns a university's teaching requirements into a weekly timetable and shows the checks behind every result.

### 00:13 problem

Every meeting needs a time and room, without clashes. Labs also need compatible rooms and consecutive periods.

### 00:25 profiles

The original Bahria University Fall 2026 profile was already imported and saved at revision three. It stays private. This recording uses a separate synthetic profile for the live timetable.

### 00:43 saved

University Demo is already saved and active. The profile keeps its calendar, room rules and teaching requirements between sessions, so we can go straight to scheduling.

### 01:00 reference

In Run, choose a programme, semester, and section to view. We will schedule all three synthetic programmes together. Reference keeps usable meetings from the baseline and repairs conflicting or missing placements.

### 01:20 scratch

Scratch starts without the baseline placements. Here we choose the genetic algorithm and generate a fresh timetable. The result schedules all nineteen required meetings in the fictional term.

### 01:40 timetable

Each card shows the time, room, course, instructor, and section. We can filter by section or teacher without changing the timetable itself.

### 02:00 validation

The validator checks teacher, section and room overlaps, as well as room types, capacity, and each lab's full span. The result has zero configured hard violations, with provisional warnings shown separately.

### 02:23 lab-capacity

The sample lab has unconfirmed availability. Potential capacity is a room-only bound. The timetable still needs verified room availability before it could be used in practice.

### 02:45 lab

The Algorithm Comparison Lab reopens saved experiments. This archived Reference run uses the original revision three data for the modelled B S C S, B S I T, and B S A I term.

### 03:04 results

The two solvers started from matching candidates with the same budget. G A had a lower average penalty and won all ten pairs here. The two hundred and thirty-five meetings do not represent the entire university.

### 03:24 convergence

The genetic algorithm recombines and repairs a population of schedules. Simulated annealing follows one schedule, sometimes accepting a worse move early. This chart compares the best penalties as evaluations accumulate.

### 03:45 timetable-export

Export C S V downloads the timetable for the current filters. Here we clear the filters and export every meeting of the synthetic timetable.

### 04:00 experiment-export

The lab downloads the recorded experiment as C S V or as a Word report. The public replay includes the measured scores, timings, and charts without exposing private timetable rows.

### 04:18 conclusion

The project moves from saved teaching requirements to a checked, exportable timetable. Its paired experiments let us compare quality and runtime while making unverified inputs visible.

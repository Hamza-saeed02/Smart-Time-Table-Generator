# Smart Time Table Generator

Build, validate, optimise, and repair university timetables in a local web application. Compare Genetic Algorithm (GA) and Simulated Annealing (SA) runs on the same scheduling problem, then inspect or export the evidence behind each result.

**Python 3.11+** · **Node.js 22+** · **Runs on localhost** · **Synthetic example included**

[Windows quick start](#windows-quick-start) · [Watch the 4:33 demo (MP4)](docs/demo/smartTimeTable-Demonstration.mp4) · [Academic report (DOCX)](docs/exports/Smart-Time-Table-Generator-Assignment-3-Report.docx)

![Generated fictional timetable showing days, time ranges, rooms, courses, instructors, and sections](docs/media/demo-timetable.png)

## The problem

Universities must assign every required meeting to a room and time without double-booking staff, attendance groups, or resources. A feasible timetable can still leave students with long gaps, create uneven workloads, or spread classes over unnecessary days. This project separates those quality trade-offs from hard validity checks and keeps unconfirmed inputs visible in the result.

## What you can do

| Workspace | Capabilities |
| --- | --- |
| **Run** | Schedule a modelled term or one programme. Start from Scratch by default, or use a published timetable under Advanced settings. The results area shows an animated loading view with elapsed time. When the timetable is ready, filter by section or teacher, inspect its scores, download CSV, or save a named revision. |
| **Repair** | Start from a published timetable or a saved revision, block a teacher or room for a period, and minimise disruption subject to the hard constraints. |
| **Profiles** | Import canonical JSON for an institution and term, reuse it across runs, inspect room availability evidence, and manage audited configuration revisions. |
| **Algorithm Comparison Lab** | Run paired GA/SA comparisons, reopen experiment history, inspect convergence and per-seed results, and export experiment CSV and Word reports. |

<details>
<summary>More application screenshots</summary>

**Run settings — original demonstration with the bundled fictional profile**

![Run screen showing the synthetic profile and Reference and Scratch starting methods](docs/media/demo-dashboard.png)

**Algorithm Comparison Lab — aggregate replay of a saved revision 3 result**

![Comparison Lab showing original full-term Reference statistics with private schedules omitted](docs/media/demo-comparison.png)

</details>

## Windows quick start

Use **PowerShell** from the repository root. Install [Python 3.11 or later](https://www.python.org/downloads/windows/) and [Node.js 22 or later](https://nodejs.org/en/download), including npm. Use a current browser; the smoke test uses Chrome or Chromium.

### 1. Install dependencies and build the frontend

```powershell
python -m venv .venv
$PythonExe = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $PythonExe -m pip install -r requirements.txt
npm.cmd --prefix frontend ci
npm.cmd --prefix frontend run build
```

The scheduler and loopback HTTP server use Python's standard library. The Python dependencies enable Word exports (`python-docx`) and the charts embedded in them (Matplotlib). The frontend is plain HTML, CSS, and JavaScript ES modules; its Node build checks the scripts and copies the assets to `frontend/dist/`.

### 2. Import the fictional profile once

```powershell
$DemoStore = '.local/demo-profiles'
& $PythonExe -B scripts/profiles.py --root $DemoStore import university-demo/fall-2026 `
  --dataset sample_data/university-demo/dataset.json `
  --policies sample_data/university-demo/policies.json `
  --curriculum sample_data/university-demo/curriculum.json --default
```

The `.local/` directory keeps the demo separate from any existing private profiles. The example has 19 required meetings across three fictional programme sections, three rooms, six fictional instructors, and a prepared baseline. The sample lab's availability is deliberately unconfirmed so that the app shows how provisional data is reported.

### 3. Launch and try a run

```powershell
& $PythonExe -B scripts/serve.py --root $DemoStore --no-seed --port 8000
```

Open [http://127.0.0.1:8000/](http://127.0.0.1:8000/). Select **BSCS → Semester 3 → Section A** and click **Generate timetable**. The Run screen defaults to **Simulated Annealing** and **Generate From Scratch**. You can select **Genetic Algorithm** or choose **Use Existing Timetable as Reference** under **Advanced settings**. **Full term** schedules all 19 meetings; the section or teacher filter changes what is displayed and exported. Repeat the launch command on subsequent sessions. Stop the server with `Ctrl+C`.

To try the lab, select the fictional term, choose a starting method, and run a comparison with **10 paired seeds** and a budget such as **60 candidate evaluations**. Once it finishes, reopen it from **Experiment History**. Use the [profile format](docs/profile_format.md) when preparing another authorised dataset.

## Architecture

![System architecture: browser workspaces call the local JSON API; application services coordinate the shared validator, search, local storage, and exports](docs/media/report-architecture.png)

| Layer | Implementation |
| --- | --- |
| Browser | HTML, CSS, JavaScript modules and SVG charts. Three workspaces share the same local API. |
| API and application | Python `ThreadingHTTPServer` serves the built frontend and routes JSON requests to profile, timetable, repair, and experiment services. |
| Scheduling engine | Typed profiles become scheduling inputs. The engine enumerates possible placements, constructs starting schedules, and evaluates each solver through a shared hard validator and soft objective. |
| Persistence and exports | Local JSON holds profile configurations, named timetable revisions, and checksummed experiment records. The report layer renders recorded results as CSV and DOCX. |

### Modes and algorithms

| Mode | Starting point | Goal |
| --- | --- | --- |
| **Reference** | The term's published timetable | Preserve legal placements during construction, repair invalid or missing placements, and then minimise soft cost. |
| **Scratch** | A fresh schedule built from the profile constraints | Construct a feasible starting candidate without consulting the published placements, then minimise the same soft cost. Fixed external bookings still apply. |
| **Repair** | A published timetable or named saved revision | Incorporate a room or teacher exception. The objective prioritises the fewest optional changes, then preserving times and rooms, then the soft score. |

**Genetic Algorithm.** GA explores a population of feasible timetables. Tournament selection chooses parents, crossover combines placements at the offering level, and mutation makes local changes. Infeasible offspring are repaired or rejected; elitism retains the best result found. In Scratch mode, extra population members may require separate constructions.

**Simulated Annealing.** SA follows one timetable and proposes moves such as relocating a meeting, changing its room, or swapping eligible starts. It accepts improving moves and may accept a worse move with a temperature-dependent probability. Cooling reduces that probability over time. It retains the best valid result it has seen.

### Hard and soft constraints

**Hard constraints** include complete placement of required blocks, valid contiguous spans, group and calendar eligibility, teacher/section/room and exclusive-resource clashes, verified closures or fixed bookings, room kind and known capacity, and locked placements. Final timetable validation is separate from the soft score.

**Soft constraints** rank feasible schedules. The weighted, normalised score penalises student gaps, long consecutive runs, excess attendance days, uneven workload, early or late scheduling, teacher preference conflicts, same-day clustering of an offering, teacher load imbalance, and room changes. Lower is better. See the [scheduling model](docs/scheduling_model.md) for the definitions.

Interactive generation adds one point for each day a section has exactly one meeting. The other penalties together contribute less than one point, giving one-class days priority. When the profile supplies no conflicting preference, the defaults are a preferred **16:30** finish and **240 minutes** of daily teaching. The solver favours fewer trips for lighter sections and a more even workload for busier ones. The results view shows one-class days and late finishes for the selected section.

## Experimental results

The comparison lab and report use the original `student-convenience-v1` scoring model for reproducibility. Compare the reported penalties with runs on that same model; the updated interactive Run score uses a different scale.

In the original revision 3 comparison, both solvers used seeds **1–10**, the same starting candidate for each seed, and a **60-evaluation** cap that includes initialisation and scoring the GA population. GA used population **4** and mutation **0.45**; SA used temperature **0.22** and cooling **0.97**. All 80 original runs achieved zero configured hard violations.

| Revision 3 condition | GA mean penalty | SA mean penalty | Paired wins (GA–SA) | Exact sign-test *p* |
| --- | ---: | ---: | ---: | ---: |
| BSCS · Reference | 19.2216 | 19.3614 | 9–1 | 0.021484 |
| BSCS · Scratch | 22.3882 | 23.2727 | 9–1 | 0.021484 |
| Modelled term · Reference | 19.5503 | 19.7041 | 10–0 | 0.001953 |
| Modelled term · Scratch | 22.7135 | 23.0541 | 6–4 | 0.753906 |

Only **modelled-term Reference** cleared the Bonferroni threshold of 0.0125. GA had lower means in these four conditions; SA was faster on average in each, especially in Scratch. The results do not establish that either solver is universally better.

### Scalability and sensitivity

The follow-up used Scratch mode, common seeds 1–10, and the same 60-evaluation cap. Runtime below is mean solver search time; shared preparation and construction were measured separately.

| Workload | Source | GA mean penalty / time | SA mean penalty / time | Feasible per solver |
| --- | --- | ---: | ---: | ---: |
| 118 meetings (50%) | Deterministic subset | 15.9532 / 5.5467 s | 16.7356 / 0.3904 s | 10/10 |
| 235 meetings (100%) | Unchanged revision 3 | 22.7135 / 19.0831 s | 23.0541 / 0.8347 s | 10/10 |
| 353 meetings (150%) | Revision 3 plus labelled synthetic offerings | — | — | 0/10 |

The 353-meeting workload failed during shared starting-timetable construction. It required 454 of at most 458 lecture room-periods and 80 of at most 84 lab meetings. A separate diagnostic with 72 labs moved demand to lecture rooms: 467 required lecture room-periods exceeded the bound of 458. That diagnostic established a room shortage for its own workload; the primary workload's joint feasibility remains undetermined. Neither produced a solver penalty or completed search time.

| One-factor sweep on the 235-meeting workload | Tested values | Lowest mean penalty in that sweep |
| --- | --- | --- |
| GA population | 2, 4, 8 | **8:** 22.6793, a small mean gain at higher runtime |
| GA mutation | 0.20, 0.45, 0.70 | **0.20:** 22.6178 |
| SA initial temperature | 0.11, 0.22, 0.44 | **0.11:** 22.8526 |
| SA cooling factor | 0.90, 0.97, 0.99 | **0.90:** 22.8615 |

These are comparisons against matched controls, one setting at a time. The best settings were not tested in combination. The [academic report](docs/exports/Smart-Time-Table-Generator-Assignment-3-Report.docx) includes convergence plots, dispersion, runtimes, capacity checks, and the interpretation of all recorded failures. For an authorised revision 3 profile store, see `python -B scripts/assignment3_study.py --help` and `python -B scripts/export_assignment3_study.py --help`. The exact research inputs are not distributed with the publication copy.

## Dataset boundary and limitations

- **Public example:** [`sample_data/university-demo/`](sample_data/university-demo/) is fully fictional and supports both Reference and Scratch. The demo also uses a reviewed [aggregate-only comparison replay](docs/demo/revision3-reference-replay.json) with no private assignments or timetable rows.
- **Research dataset:** The 235 meetings are the **modelled BSCS, BSIT, and BSAI scope**, not all of Bahria University. The 91-course catalogue, provisional inputs, and unresolved teaching requirements limit the scope of the evidence. Original workbooks, imported profiles, and raw experiment records stay local.
- **Provisional validation:** All 752 teaching room-periods in revision 3 had unknown availability. **Zero configured hard violations does not establish independently verified real-world feasibility.** Verify actual availability, capacities, enrolments, and calendar policies before operational use.
- **Performance:** GA and SA are heuristics, not proofs of optimality. A failed bounded construction does not by itself prove that no schedule exists. Timing depends on the workload and the machine.

Future work includes independently verifying term inputs, diagnosing joint constraints at the 150% primary workload, and testing combinations of promising parameter settings.

## Tests and repository layout

Run from the repository root after installing the dependencies:

```powershell
& $PythonExe -B -m unittest discover -v
npm.cmd --prefix frontend run build
$env:PYTHON = $PythonExe
node scripts/smoke_frontend.mjs
```

The public test run skips integration cases that require the private Bahria fixtures. Synthetic engine, HTTP/profile, optimisation, and comparison tests remain runnable. The browser smoke test exercises the built frontend, both starting modes, repair, saved revisions, history, and CSV/DOCX downloads. Set `$env:CHROME` to the browser executable if detection fails.

```text
backend/                HTTP API, application services, adapters, and scheduling engine
frontend/               Browser source, build script, and npm manifest/lockfile
scripts/                CLI, benchmark, browser smoke test, and video recorder
tests/                  Automated checks and synthetic acceptance fixtures
sample_data/            Fully synthetic importable term
docs/
  demo/                 MP4, captions, narration, recording notes, and aggregate replay
  exports/              Unchanged final academic report
   media/                Architecture diagram and demonstration screenshots
  profile_format.md     Canonical profile and policy format
  scheduling_model.md   Constraints, score, and repair model
requirements.txt        Python dependencies for the standard setup
Start Timetable.bat     Optional Windows launcher for the default local store
```

**Presentation files:** [MP4 demonstration](docs/demo/smartTimeTable-Demonstration.mp4) · [Narration transcript](docs/demo/narration-script.md) · [Recording and reproduction notes](docs/demo/recording-notes.md) · [Academic report](docs/exports/Smart-Time-Table-Generator-Assignment-3-Report.docx).

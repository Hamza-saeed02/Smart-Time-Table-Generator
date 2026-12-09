# Demonstration recording notes

The [demonstration](smartTimeTable-Demonstration.mp4) is **4:33**, at **1920 × 1080**.
It runs the built application in a clean browser viewport and uses a synthetic saved profile for the live
schedule and plays back measured statistics from the saved Bahria Fall 2026
revision 3 full-term Reference comparison. That result covers 235 modelled
BSCS, BSIT and BSAI meetings, not the entire university.

The recording server uses a temporary profile store. The public replay includes
configurations, scores, timings and convergence points, with private timetable
rows, placement fingerprints, and detailed source findings removed. The lab
renders and exports the replay through the actual comparison workflow. The
recording overlays explain the scope and hide controls for inspecting omitted
placements. They are added only inside the recording browser context.

| Time | Scene |
| --- | --- |
| 0:00 | Scheduling problem and application overview |
| 0:25 | Saved profile and public synthetic example |
| 1:00 | Reference and Scratch; generate and inspect a timetable |
| 2:00 | Hard validation and provisional lab availability |
| 2:45 | Saved revision 3 GA/SA comparison and convergence |
| 3:45 | Download the timetable CSV and experiment CSV/DOCX |

## Re-record on Windows

From the repository root, follow the [setup](../../README.md#windows-quick-start)
through the production build. The recorder imports its own temporary profile;
no installation or configuration of private data is required. With Chrome
installed, run in PowerShell:

```powershell
$PythonExe = (Resolve-Path .\.venv\Scripts\python.exe).Path
& $PythonExe -m pip install -r docs/demo/requirements.txt
& $PythonExe -m playwright install ffmpeg
& $PythonExe -B scripts/record_demo.py --check
& $PythonExe -B scripts/record_demo.py
```

`--check` rehearses the interactions, verifies all three downloads, and refreshes
the screenshots without recording the timed video. Use `--browser msedge` for
installed Edge. To use Playwright Chromium, install it with `-m playwright install
chromium` and pass `--browser chromium`. The full run records the Chromium
viewport with Playwright and encodes an H.264 MP4 with FFmpeg. Narration uses
Windows' local Microsoft Zira voice. `--voice` selects another installed SAPI
voice; `--no-narration` retains the on-screen titles and selectable captions.

The [narration transcript](narration-script.md) gives the full copy. The video
includes selectable English subtitles; the [SRT](captions.srt) is also included.

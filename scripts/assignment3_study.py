"""Run Assignment 3's revision 3 scale and one-parameter studies through the Comparison Lab."""

import argparse
from collections import Counter
from dataclasses import replace
from fractions import Fraction
import os
from pathlib import Path
import platform
import sys
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.application import TimetableApplication
from backend.comparison_lab import ComparisonLab, ExperimentConfig
from backend.profiles import ProfileStore
from backend.profiles.store import REVISIONS_DIR, _atomic_write, _checksum, _encode, _read_json
from backend.scheduler.schema import session_length, validate_canonical_dataset


PROFILE_ID = "bahria-university/fall-2026"
REVISION = 3
SOURCE_HASH = "51b0b43f211c112d58d62cde357a82b6ae5df4881c54c217f52687ead1117900"
POLICY_HASH = "eb2315a9a743de7ace1b4dbd33925804582d527e7c8d8a489da43f3322226120"
BASELINE = ExperimentConfig(PROFILE_ID, starting_method="scratch", seed_count=10, first_seed=1,
                            evaluation_budget=60, ga_population=4, ga_mutation_rate=.45,
                            sa_temperature=.22, sa_cooling_rate=.97)
SCALE_COUNTS = {50: (89, 29), 100: (178, 57), 150: (273, 80)}  # Lecture and lab meetings.
HEADROOM_CASE = "scale-150-headroom"
HEADROOM_COUNTS = (281, 72)
SOURCES = {50: "Derived subset of revision 3", 100: "Original revision 3 source data",
           150: "Revision 3 with synthetic parallel offerings"}
PARAMETERS = {
    "ga_population": ("GA population", 2, 8),
    "ga_mutation_rate": ("GA mutation", .20, .70),
    "sa_temperature": ("SA initial temperature", .11, .44),
    "sa_cooling_rate": ("SA cooling", .90, .99),
}


def source_profile(profiles):
    manifest = profiles.get_profile(PROFILE_ID)
    if manifest["revision"] != REVISION:
        manifest = _read_json(profiles._profile_directory(PROFILE_ID) / REVISIONS_DIR / f"{REVISION}.json")
    if manifest["revision"] != REVISION or any(manifest["checksums"][key] != expected for key, expected in (
        ("dataset", SOURCE_HASH), ("policies", POLICY_HASH),
    )):
        raise ValueError("Assignment 3 requires the original Bahria Fall 2026 revision 3 dataset and policies.")
    return profiles._load_revision(PROFILE_ID, profiles._profile_directory(PROFILE_ID), manifest)


def _sample(dataset, targets):
    # In revision 3 each timed offering belongs to one group. Select whole contact
    # plans, balancing programme/duration strata and section demand within them.
    groups = {row["id"]: row["programme_id"] for row in dataset["groups"]}
    timed = [row for row in dataset["offerings"] if row["sessions"] and not row.get("unresolved_reason")]
    strata = {row["id"]: (groups[row["group_id"]], row["component_type"],
                          tuple(session_length(s, row["id"]) for s in row["sessions"])) for row in timed}
    stratum_sizes = Counter(strata.values())
    group_sizes = Counter()
    for row in timed:
        group_sizes[row["group_id"]] += len(row["sessions"])
    selected = set()
    stratum_used, group_used = Counter(), Counter()
    tie_break = {row["id"]: _checksum(f"assignment3-scale-v1:{row['id']}".encode()) for row in timed}

    def rank(row):
        stratum = strata[row["id"]]
        group = row["group_id"]
        return (Fraction(stratum_used[stratum], stratum_sizes[stratum]),
                Fraction(group_used[group], group_sizes[group]), tie_break[row["id"]])

    for kind, target in zip(("LECTURE", "LAB"), targets):
        while target:
            candidates = [row for row in timed if row["component_type"] == kind and row["id"] not in selected
                          and len(row["sessions"]) <= target]
            if not candidates:
                raise ValueError(f"Cannot reach the benchmark target with whole {kind} offerings.")
            choice = min(candidates, key=rank)
            count = len(choice["sessions"])
            selected.add(choice["id"])
            group_used[choice["group_id"]] += count
            stratum_used[strata[choice["id"]]] += 1
            target -= count
    return selected


def scale_dataset(dataset, scale, *, headroom=False):
    """Return an independent canonical workload; 100% uses the original bytes."""
    if scale == 100:
        return dataset
    targets = HEADROOM_COUNTS if headroom else SCALE_COUNTS[scale]
    if scale == 150:
        targets = tuple(larger - actual for larger, actual in zip(targets, SCALE_COUNTS[100]))
    selected = _sample(dataset, targets)
    derived = {**dataset, "provenance": {"source_classification": "DERIVED_SUBSET" if scale == 50 else "MIXED_SYNTHETIC",
                                        "dataset": f"ASSIGNMENT_3_SCALE_{scale}", "base_dataset_sha256": SOURCE_HASH,
                                        "sampling_method": "assignment3-scale-v1"},
               "quality": {**dataset["quality"], "experimental": True}}
    if headroom:
        derived["provenance"]["dataset"] += "_LAB_HEADROOM"
    if scale == 50:
        # Omitted teaching is removed, not reclassified as fixed external occupancy.
        derived["offerings"] = [row for row in dataset["offerings"] if row["id"] in selected or row.get("unresolved_reason")]
        derived["baseline"] = [row for row in dataset["baseline"] if row["offering_id"] in selected]
    else:
        templates = [row for row in dataset["offerings"] if row["id"] in selected]
        selected_groups = {row["group_id"] for row in templates}
        groups = [dict(id=f"SYN-150-{row['id']}", label=f"Synthetic parallel section · {row['id']}",
                       programme_id=row["programme_id"], semester=row["semester"], tags=row.get("tags", []),
                       size=row.get("size"), provenance="SYNTHETIC", verification="UNKNOWN",
                       synthetic_template_id=row["id"])
                  for row in dataset["groups"] if row["id"] in selected_groups]
        offerings = [dict(id=f"SYN-150-{row['id']}", title=f"[Synthetic] {row['title']}",
                          course_id=row["course_id"], course_code=row["course_code"], component_id=row["component_id"],
                          component_type=row["component_type"], credit_hours=row["credit_hours"],
                          sessions=row["sessions"], group_id=f"SYN-150-{row['group_id']}", teacher_id=row["teacher_id"],
                          resource_ids=row.get("resource_ids", []), contact_provenance="SYNTHETIC",
                          contact_verification="UNKNOWN", provenance="SYNTHETIC", verification="UNKNOWN",
                          synthetic_template_id=row["id"])
                     for row in templates]
        derived["groups"] = [*dataset["groups"], *groups]
        derived["offerings"] = [*dataset["offerings"], *offerings]
    validate_canonical_dataset(derived)
    return derived


def cases():
    for scale in (150, 100, 50):
        yield f"scale-{scale}", "Scalability", f"{scale}% workload", scale, ("ga", "sa"), BASELINE, None
    for parameter, (label, *values) in PARAMETERS.items():
        for value in values:
            yield (f"{parameter.replace('_', '-')}-{value}", "Sensitivity", f"{label} {value}", 100,
                   (parameter[:2],), replace(BASELINE, **{parameter: value}), parameter)
    yield HEADROOM_CASE, "Scalability", "150% lab-headroom diagnostic", 150, ("ga", "sa"), BASELINE, None


def software_settings():
    files = sorted((*ROOT.glob("backend/scheduler/*.py"), ROOT / "backend/application.py",
                    ROOT / "backend/comparison_lab.py", Path(__file__).resolve()))
    return {"python": platform.python_version(), "python_implementation": platform.python_implementation(),
            "system": platform.platform(), "processor": platform.processor(), "logical_cpus": os.cpu_count(),
            "python_hash_seed": os.environ.get("PYTHONHASHSEED", "random"),
            "source_file_sha256": {path.relative_to(ROOT).as_posix(): _checksum(path.read_bytes()) for path in files}}


def run_suite(profiles, selected):
    profile = source_profile(profiles)
    lab = ComparisonLab(TimetableApplication(profiles))
    batch_id = uuid4().hex
    directory = lab.store.directory / "exports" / f"assignment-3-{batch_id}"
    manifest_path = directory / "manifest.json"
    manifest = {"batch_id": batch_id, "source_dataset_sha256": SOURCE_HASH, "policies_sha256": POLICY_HASH,
                "profile_id": PROFILE_ID, "profile_revision": REVISION, "software": software_settings(),
                "baseline_case": "scale-100", "requested_cases": selected, "cases": {}}
    _atomic_write(manifest_path, _encode(manifest))
    print(f"Experiment batch: {manifest_path}", flush=True)

    for case, family, label, scale, algorithms, config, parameter in cases():
        if case not in selected:
            continue
        notes = ["All nine verified external room-only bookings stay fixed at every scale.",
                 "No separate wall-clock cutoff or per-solver memory measurement; the engine's bounded attempts apply."]
        if scale == 50:
            notes.append("Whole-offering subset, balanced by programme, session signature and section. Omitted teaching is not fixed occupancy.")
        elif case == HEADROOM_CASE:
            notes.append("Separate capacity diagnostic after observing bounded construction failures with 80 labs. "
                         "Eight synthetic labs are replaced with eight additional synthetic lecture meetings. "
                         "This keeps 353 meetings and leaves twelve positions under the 84-lab room-only bound.")
        elif scale == 150:
            notes.append("Original requirements plus 118 synthetic meetings in parallel sections using existing teachers and rooms. "
                         "There are 80 lab meetings, leaving four positions below the room-only upper bound of 84.")
        dataset = dataset_file = None
        if scale != 100:
            dataset = scale_dataset(profile.dataset, scale, headroom=case == HEADROOM_CASE)
            payload = _encode(dataset)
            path = lab.store.directory / "benchmarks" / f"{_checksum(payload)}.json"
            with profiles._write_lock():
                if not path.exists():
                    _atomic_write(path, payload)
                elif path.read_bytes() != payload:
                    raise ValueError(f"Saved benchmark file failed checksum verification: {path}")
            dataset_file = path.relative_to(profiles.root).as_posix()
        study = {"batch_id": batch_id, "case": case, "family": family, "label": label, "scale_pct": scale,
                 "source_label": SOURCES[scale], "algorithms": list(algorithms), "parameter": parameter,
                 "baseline_case": "scale-100", "software": manifest["software"], "notes": notes}
        print(f"Starting {case} ({label}, {', '.join(algorithms)})", flush=True)
        record = lab.run_study(config, profile, study, dataset=dataset, dataset_file=dataset_file)
        manifest["cases"][case] = {"id": record["id"], "status": record["status"], "sha256": record["dataset"]["sha256"]}
        _atomic_write(manifest_path, _encode(manifest))
        print(f"{case}: {record['id']} {record['status']} · " + "; ".join(
            f"{name.upper()} {row['feasible']}/{row['attempted']} feasible, mean soft {row['final']['mean']}, "
            f"mean search s {row['runtime']['mean']}" for name, row in record["analysis"]["algorithms"].items()
            if name in algorithms), flush=True)
    return manifest_path


def main():
    options = [case for case, *_ in cases()]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT / "profiles", help="Profile store containing revision 3")
    parser.add_argument("--case", action="append", choices=options, help="Replay a selected case; repeat for multiple cases")
    args = parser.parse_args()
    run_suite(ProfileStore(args.root), args.case or [case for case in options if case != HEADROOM_CASE])


if __name__ == "__main__":
    main()

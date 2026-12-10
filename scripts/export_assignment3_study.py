"""Verify and export a saved Assignment 3 batch without executing the solvers."""

import argparse
from collections import Counter, defaultdict
import csv
from dataclasses import replace
from io import BytesIO, StringIO
from itertools import chain
from pathlib import Path
from statistics import mean

from assignment3_study import HEADROOM_CASE, HEADROOM_COUNTS, PARAMETERS, ROOT, SCALE_COUNTS, cases, scale_dataset, source_profile
from backend.application import _programme_inputs
from backend.comparison_analysis import paired_runs, summarize
from backend.comparison_reports import academic_report, comparison_csv
from backend.profiles import ProfileStore
from backend.profiles.experiments import ExperimentStore
from backend.profiles.store import _atomic_write, _checksum, _encode, _read_json
from backend.scheduler.constraints import validate_timetable
from backend.scheduler.inputs import Meeting, build_inputs_from_profile
from backend.scheduler.search import PlacementSpace


def check(ok, message):
    if not ok:
        raise ValueError(message)


def read_batch(profiles, manifest_path):
    source = source_profile(profiles)
    store = ExperimentStore(profiles)
    manifest = _read_json(manifest_path)
    checksums = source.profile["checksums"]
    check((manifest["source_dataset_sha256"], manifest["policies_sha256"]) ==
          (checksums["dataset"], checksums["policies"]), "Batch uses different source data or policies.")
    listed = manifest["cases"].copy()
    # An interruption can leave a checksummed experiment even before its ID
    # is added to the batch manifest. Keep that evidence in the exports.
    for experiment in store.history():
        study = experiment.get("study", {})
        if study.get("batch_id") == manifest["batch_id"]:
            listed.setdefault(study["case"], {"id": experiment["id"], "sha256": experiment["dataset"]["sha256"]})
    plans = {case: (scale, algorithms, config) for case, _, _, scale, algorithms, config, _ in cases()}
    inputs_by_scale = {}
    records = {}
    for case, entry in listed.items():
        record = store.load(entry["id"])
        study, data = record["study"], record["dataset"]
        scale, algorithms, config = plans[case]
        check(study["batch_id"] == manifest["batch_id"] and study["case"] == case and study["scale_pct"] == scale,
              f"Incorrect batch or scale for {case}")
        check(record["config"] == vars(config) and record["seeds"] == list(range(1, 11)) and
              record["profile_revision"] == source.revision and tuple(study["algorithms"]) == algorithms,
              f"Recorded settings do not match the plan for {case}")
        workload = (scale, case == HEADROOM_CASE)
        counts = HEADROOM_COUNTS if case == HEADROOM_CASE else SCALE_COUNTS[scale]
        if workload not in inputs_by_scale:
            expected = scale_dataset(source.dataset, scale, headroom=case == HEADROOM_CASE)
            path = source.directory / source.profile["files"]["dataset"] if scale == 100 else profiles.root / data["file"]
            actual = path.read_bytes()
            check(actual == _encode(expected) if scale != 100 else _checksum(actual) == checksums["dataset"],
                  f"Input bytes do not match the deterministic workload for {case}")
            inputs = _programme_inputs(build_inputs_from_profile(expected, source.policies), expected)
            inputs_by_scale[workload] = (_checksum(actual), inputs)
        checksum, inputs = inputs_by_scale[workload]
        check(checksum == data["sha256"] == entry["sha256"] and data["policies_sha256"] == checksums["policies"],
              f"Dataset or policy checksum mismatch for {case}")
        check(data["meetings"] == len(inputs.blocks) == sum(counts) and
              tuple(data["meeting_types"][key] for key in ("LECTURE", "LAB")) == counts and len(inputs.fixed_bookings) == 9,
              f"Wrong demand or external booking count for {case}")
        check(record["analysis"] == summarize(record), f"Stored statistics cannot be derived from {case}'s runs")
        done = [pair["seed"] for pair in record["pairs"]]
        check(done == record["seeds"][:len(done)] and (record["status"] != "complete" or len(done) == len(record["seeds"])),
              f"Unaccounted seed in {case}")
        for pair in record["pairs"]:
            check({run["algorithm"] for run in pair["runs"]} == set(algorithms) and len(pair["runs"]) == len(algorithms),
                  f"Incorrect run count in {case}, seed {pair['seed']}")
            for run in pair["runs"]:
                position = ("ga", "sa").index(run["algorithm"])
                expected_config = config.search_configs(pair["seed"], record["weights"])[position]
                # Older runs record the fitness model at the experiment level.
                saved_config = {"fitness_model": record["fitness_model"], **run["config"]}
                check(saved_config == vars(expected_config) and
                      run["initial_fingerprint"] == pair["initial_fingerprint"] and 0 <= run["evaluations"] <= 60,
                      f"Run settings or budget mismatch in {case}, seed {pair['seed']}")
                if run["feasible"]:
                    validation = validate_timetable(inputs, map(lambda row: Meeting(**row), run["timetable"]["meetings"]))
                    check(validation.hard_violation_count == run["validation"]["hard_violation_count"] == 0 and
                          validation.status == run["validation"]["status"] and run["convergence"][0]["soft"] == pair["initial_score"]["soft"] and
                          run["convergence"][-1] == {"evaluations": run["evaluations"], "soft": run["final_score"]["soft"]},
                          f"Saved feasible result does not revalidate in {case}, seed {pair['seed']}")
                else:
                    check(run["final_score"] is None and run["timetable"] is None and run["stop_reason"],
                          f"Invalid failure evidence in {case}, seed {pair['seed']}")
        records[case] = {**record, "status": "incomplete" if record["status"] == "running" else record["status"]}

    control = records.get("scale-100")
    if control:
        for case, record in records.items():
            check(all(control[key] == record[key] for key in ("weights", "constraints", "fitness_model", "seeds")),
                  f"Controls changed in {case}")
            if record["study"]["family"] == "Sensitivity":
                grid = {pair["seed"]: pair for pair in control["pairs"]}
                for pair in record["pairs"]:
                    if pair["seed"] in grid:
                        check(all(pair[key] == grid[pair["seed"]][key] for key in ("initial_fingerprint", "initial_score", "construction_seed")),
                              f"Control and treatment start differently in {case}, seed {pair['seed']}")
    return manifest, records


def verify_csv(payload, record):
    rows = list(csv.DictReader(StringIO(payload.decode("utf-8-sig"))))
    pairs = list(paired_runs(record))
    check(len(rows) == len(pairs), "CSV run count mismatch")
    for row, (pair, run) in zip(rows, pairs):
        for key, expected in {
            "seed": pair["seed"], "algorithm": run["algorithm"].upper(), "initial_fingerprint": pair["initial_fingerprint"],
            "initial_score": (pair["initial_score"] or {}).get("soft"), "final_score": (run["final_score"] or {}).get("soft"),
            "improvement": pair["initial_score"]["soft"] - run["final_score"]["soft"] if run["feasible"] else None,
            "runtime_seconds": run["runtime_seconds"], "shared_seed_seconds": pair["seed_seconds"], "feasible": run["feasible"],
            "candidate_evaluations": run["evaluations"], "hard_violations": run["validation"]["hard_violation_count"],
            "validation_status": run["validation"]["status"], "stop_reason": run["stop_reason"], "dataset_sha256": record["dataset"]["sha256"],
        }.items():
            check(row[key] == ("" if expected is None else str(expected)), f"CSV mismatch: {key} for seed {pair['seed']}")


def verify_docx(payload, record):
    from docx import Document

    def text(value):
        return "N/A" if value is None else f"{value:.6f}" if isinstance(value, float) else str(value)

    doc = Document(BytesIO(payload))
    tables = [[[cell.text for cell in row.cells] for row in grid.rows] for grid in doc.tables]
    solver_stats = [record["analysis"]["algorithms"][name] for name in record["study"]["algorithms"]]
    rows = list(chain.from_iterable(tables))
    for label, section, field in (("Mean final score", "final", "mean"), ("Median final score", "final", "median"),
                                  ("Sample standard deviation", "final", "stddev"), ("Mean", "runtime", "mean")):
        check([label, *(text(stats[section][field]) for stats in solver_stats)] in rows, f"Word summary mismatch: {label}")
    check(["Mean improvement", *(text(stats["mean_improvement"]) for stats in solver_stats)] in rows,
          "Word improvement summary mismatch")
    check(["Feasible / attempted", *(f"{stats['feasible']}/{stats['attempted']}" for stats in solver_stats)] in rows,
          "Word feasibility summary mismatch")
    outcomes = next(rows for rows in tables if rows[0] == ["Seed", "Solver", "Initial", "Final", "Hard", "Evals", "Seconds", "Stop"])
    expected = [[text(value) for value in (pair["seed"], run["algorithm"].upper(), (pair["initial_score"] or {}).get("soft"),
                (run["final_score"] or {}).get("soft"), run["validation"]["hard_violation_count"], run["evaluations"],
                run["runtime_seconds"], run["stop_reason"].replace("_", " "))] for pair, run in paired_runs(record)]
    check(outcomes[1:] == expected, "Word per-seed outcomes do not match the record")
    diagnostics = next(rows for rows in tables if rows[0] == ["Seed", "Solver", "Status", "Improvement", "Proposals"])
    expected = [[text(value) for value in (pair["seed"], run["algorithm"].upper(), run["validation"]["status"],
                pair["initial_score"]["soft"] - run["final_score"]["soft"] if run["feasible"] else None, run["proposals"])]
                for pair, run in paired_runs(record)]
    check(diagnostics[1:] == expected, "Word per-seed validation or improvement data do not match the record")
    check(any(record["dataset"]["sha256"] in paragraph.text for paragraph in doc.paragraphs) and len(doc.inline_shapes) == 6,
          "Missing dataset checksum or charts from Word export")


def summarize_batch(manifest, records):
    summary = {"batch_id": manifest["batch_id"], "missing_cases": sorted(set(manifest["requested_cases"]) - records.keys()), "cases": {}}
    control = records.get("scale-100")
    for case, record in records.items():
        stats = {}
        row = dict(id=record["id"], status=record["status"], error=record.get("error"), study=record["study"],
                   dataset=record["dataset"], config=record["config"], preparation_seconds=record.get("preparation_seconds"),
                   lab_capacity=record.get("lab_capacity"), paired=record["analysis"]["paired"], algorithms=stats)
        for name in record["study"]["algorithms"]:
            attempts = [(pair, run) for pair, run in paired_runs(record) if run["algorithm"] == name]
            feasible = [(pair, run) for pair, run in attempts if run["feasible"]]
            failures = [failure["message"] for pair in record["pairs"] for failure in pair["failures"]]
            stats[name] = {**record["analysis"]["algorithms"][name],
                           "mean_initial": mean(pair["initial_score"]["soft"] for pair, _ in feasible) if feasible else None,
                           "mean_feasible_seconds": mean(run["runtime_seconds"] for _, run in feasible) if feasible else None,
                           "mean_seed_seconds": mean(pair["seed_seconds"] for pair, _ in attempts) if attempts else None,
                           "short_budget": sum(run["evaluations"] < 60 for _, run in attempts),
                           "stop_reasons": dict(Counter(run["stop_reason"] for _, run in attempts)),
                           "validation_status": dict(Counter(run["validation"]["status"] for _, run in attempts)),
                           "hard_violations_total": sum(run["validation"]["hard_violation_count"] for _, run in attempts),
                           "hard_codes": dict(Counter(finding["code"] for _, run in attempts for finding in run["validation"]["hard_violations"])),
                           "rejections": dict(sum((Counter(run["rejected"]) for _, run in attempts), Counter())),
                           "seed_failure_messages": dict(Counter(failures))}
            if control and record["study"]["family"] == "Sensitivity":
                controls = {pair["seed"]: run["final_score"]["soft"] for pair, run in paired_runs(control) if run["feasible"] and run["algorithm"] == name}
                differences = [run["final_score"]["soft"] - controls[pair["seed"]] for pair, run in feasible if pair["seed"] in controls]
                stats[name]["paired_to_control"] = {"n": len(differences), "wins": sum(delta < -1e-12 for delta in differences),
                    "ties": sum(abs(delta) <= 1e-12 for delta in differences), "losses": sum(delta > 1e-12 for delta in differences),
                    "mean_delta": mean(differences) if differences else None}
        summary["cases"][case] = row
    return summary


def summary_csv(summary):
    output = StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(("case", "algorithm", "record_id", "dataset_source", "dataset_sha256", "meetings", "scheduled_courses",
                     "timed_offerings", "sections", "active_teachers", "mean_initial_penalty", "mean_final_penalty", "sample_sd",
                     "median_final_penalty", "mean_improvement", "mean_search_seconds_all", "mean_search_seconds_feasible",
                     "mean_seed_seconds", "shared_preparation_seconds", "feasible", "attempted", "hard_violations_total", "short_budget",
                     "lecture_room_periods_minimum", "lecture_room_periods_upper_bound",
                     "lab_room_periods_minimum", "lab_room_periods_upper_bound"))
    for case, row in summary["cases"].items():
        data = row["dataset"]
        bounds = row.get("room_period_bounds", {})
        for name, stats in row["algorithms"].items():
            final = stats["final"]
            writer.writerow((case, name.upper(), row["id"], row["study"]["source_label"], data["sha256"], data["meetings"],
                             data["scheduled_courses"], data["scheduled_offerings"], data["sections"], data["teachers"],
                             stats["mean_initial"], final["mean"], final["stddev"], final["median"], stats["mean_improvement"],
                             stats["runtime"]["mean"], stats["mean_feasible_seconds"], stats["mean_seed_seconds"],
                             row["preparation_seconds"], stats["feasible"], stats["attempted"], stats["hard_violations_total"], stats["short_budget"],
                             *(bounds.get(kind, {}).get(key) for kind in ("LECTURE", "LAB")
                               for key in ("minimum_required", "upper_bound"))))
    return output.getvalue().encode("utf-8-sig")


def room_period_bounds(inputs):
    """Optimistic room-only bounds using individual placements from the shared validator."""
    space = PlacementSpace(replace(inputs, published=()))
    minimum = Counter()
    missing = Counter()
    possible = defaultdict(set)
    for block, domain in zip(space.blocks, space.domains):
        kind = block.offering.kind
        if not domain:
            missing[kind] += 1
            continue
        minimum[kind] += min(len(option.checked.occupied_slot_ids) for option in domain)
        for option in domain:
            possible[kind].update((option.meeting.room_code, slot) for slot in option.checked.occupied_slot_ids)
    # A placement consumes at least this many disjoint (room, period) pairs.
    # A demand above the union proves a shortage; meeting the bound only proves this particular necessary condition.
    return {kind: {"minimum_required": minimum[kind] if not missing[kind] else None, "upper_bound": len(possible[kind]),
                   "blocks_without_a_domain": missing[kind]}
            for kind in sorted(minimum.keys() | missing.keys())}


def study_charts(summary, directory):
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    rows = summary["cases"]
    scales = [rows[case] for case in ("scale-50", "scale-100", "scale-150") if case in rows]
    if scales:
        figure = Figure(figsize=(10.5, 3), layout="constrained")
        FigureCanvasAgg(figure)
        runtime, quality = figure.subplots(1, 2)
        counts = [row["dataset"]["meetings"] for row in scales]
        for name, color, marker in (("ga", "#23695c", "o"), ("sa", "#765289", "s")):
            stats = [row["algorithms"][name] for row in scales]
            values = [entry["mean_feasible_seconds"] for entry in stats]
            runtime.plot(counts, values, marker=marker, color=color, label=f"{name.upper()} search")
            for count, entry in zip(counts, stats):
                final = entry["final"]
                if final["mean"] is not None:
                    quality.errorbar(count, final["mean"], yerr=final["stddev"], marker=marker, color=color, capsize=4,
                                     label=name.upper() if count == counts[0] else None)
        shared = [row["algorithms"]["ga"]["mean_seed_seconds"] for row in scales]
        runtime.plot(counts, shared, color="#555555", linestyle=":", marker="D", label="Shared start (all seeds)")
        runtime.set(title="Wall time", ylabel="Mean seconds (log scale)", yscale="log")
        quality.set(title="Final quality · feasible runs", ylabel="Mean soft penalty ± sample SD")
        for axes in (runtime, quality):
            axes.set(xlabel="Required meetings", xticks=counts)
            axes.grid(axis="y", alpha=.25)
            handles, labels = axes.get_legend_handles_labels()
            if handles:
                axes.legend(handles, labels, frameon=False, fontsize=8)
        for count, row in zip(counts, scales):
            if not any(stats["feasible"] for stats in row["algorithms"].values()):
                quality.annotate("No feasible start", (count, .12), xycoords=quality.get_xaxis_transform(),
                                 xytext=(-6, 0), textcoords="offset points", ha="right", fontsize=8, color="#4f666c")
        figure.savefig(directory / "scalability.png", dpi=190)

    if any(row["study"]["family"] == "Sensitivity" for row in rows.values()):
        figure = Figure(figsize=(10.5, 5.1), layout="constrained")
        FigureCanvasAgg(figure)
        for axes, (parameter, (label, *_)) in zip(figure.subplots(2, 2).flat, PARAMETERS.items()):
            name = parameter[:2]
            variants = sorted((row for row in rows.values() if row["study"]["parameter"] == parameter or row["study"]["case"] == "scale-100"),
                              key=lambda row: row["config"][parameter])
            for row, color in zip(variants, ("#23695c", "#2f3840", "#765289")):
                curve = row["algorithms"][name]["convergence"]
                control = row["study"]["case"] == "scale-100"
                axes.plot([point["evaluations"] for point in curve], [point["mean"] for point in curve],
                          label=f"{row['config'][parameter]:g}" + (" (control)" if control else ""),
                          color=color, linestyle="--" if control else "-")
            axes.set(title=label, xlim=(1, 60), xlabel="Candidate evaluations", ylabel="Mean best soft penalty")
            axes.grid(axis="y", alpha=.25)
            if variants:
                axes.legend(frameon=False, fontsize=8)
        figure.savefig(directory / "sensitivity.png", dpi=190)


def export_batch(profiles, manifest_path):
    manifest, records = read_batch(profiles, manifest_path)
    directory = manifest_path.parent
    exports = {}
    for case, record in records.items():
        stem = f"{case}-{record['id']}"
        csv_path, docx_path = directory / f"{stem}.csv", directory / f"{stem}.docx"
        csv_payload = csv_path.read_bytes() if csv_path.exists() else comparison_csv(record)
        docx_payload = docx_path.read_bytes() if docx_path.exists() else academic_report(record)
        verify_csv(csv_payload, record)
        verify_docx(docx_payload, record)
        exports[case] = {"record": f"experiments/{record['id']}.json", "dataset_sha256": record["dataset"]["sha256"]}
        for key, path, payload in (("csv", csv_path, csv_payload), ("docx", docx_path, docx_payload)):
            if not path.exists():
                _atomic_write(path, payload)
            exports[case][key] = {"file": path.name, "sha256": _checksum(payload)}
        print(f"Verified {case} ({record['id']})", flush=True)
    summary = summarize_batch(manifest, records)
    source = source_profile(profiles)
    for case, row in summary["cases"].items():
        if row["study"]["family"] == "Scalability":
            dataset = scale_dataset(source.dataset, row["study"]["scale_pct"], headroom=case == HEADROOM_CASE)
            inputs = _programme_inputs(build_inputs_from_profile(dataset, source.policies), dataset)
            row["room_period_bounds"] = room_period_bounds(inputs)
    _atomic_write(directory / "summary.json", _encode(summary))
    _atomic_write(directory / "summary.csv", summary_csv(summary))
    study_charts(summary, directory)
    _atomic_write(directory / "export-manifest.json", _encode(exports))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, help="Batch manifest printed by assignment3_study.py")
    parser.add_argument("--root", type=Path, default=ROOT / "profiles", help="Profile store containing the saved batch")
    args = parser.parse_args()
    export_batch(ProfileStore(args.root), args.manifest)


if __name__ == "__main__":
    main()

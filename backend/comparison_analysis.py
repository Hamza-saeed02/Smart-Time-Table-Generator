"""Statistics and chart data shared by the web dashboard and academic report."""

from math import comb, isclose
from statistics import mean, median, stdev


ALGORITHM_LABELS = {"ga": "GA", "sa": "SA"}
OBJECTIVES = {
    "gaps": ("Student gaps", "eligible idle minutes within days"),
    "consecutive_periods": ("Excessive periods", "periods beyond three before a break"),
    "attendance_days": ("Attendance days", "extra days plus short-day penalties"),
    "student_workload": ("Student workload", "daily imbalance plus density or contact-limit excess"),
    "preferred_hours": ("Preferred hours", "minutes before preferred start or after preferred finish"),
    "teacher_preferences": ("Teacher preferences", "periods assigned against stated preferences"),
    "spread": ("Course-session spread", "extra sessions of the same offering on one day"),
    "teacher_workload": ("Teacher workload", "deviation from balanced teaching across legal days"),
    "room_changes": ("Room switches", "room changes between successive same-type section classes"),
}
STUDENT_METRICS = {
    "gap_minutes": ("Student gaps", "minutes"),
    "excessive_periods": ("Excessive consecutive periods", "periods"),
    "attendance_days": ("Student attendance days", "section-days"),
    "short_days": ("Isolated short teaching days", "section-days"),
    "workload_imbalance_minutes": ("Daily student workload imbalance", "minutes"),
    "early_minutes": ("Early starts", "minutes"),
    "late_minutes": ("Late finishes", "minutes"),
}
STUDENT_OBJECTIVES = frozenset(("gaps", "consecutive_periods", "attendance_days", "student_workload", "preferred_hours"))


def paired_runs(record):
    for pair in record["pairs"]:
        for run in pair["runs"]:
            yield pair, run


def _stats(values):
    if not values:
        return dict(best=None, worst=None, mean=None, median=None, stddev=None, n=0)
    return dict(best=min(values), worst=max(values), mean=mean(values), median=median(values),
                stddev=stdev(values) if len(values) > 1 else None, n=len(values))


def _advantage(ga, sa, *, higher=False):
    if ga is None or sa is None:
        return "Not comparable"
    if isclose(ga, sa, rel_tol=0, abs_tol=1e-12):
        return "Tie"
    return "GA" if (ga > sa if higher else ga < sa) else "SA"


def summary_rows(analysis):
    ga, sa = (analysis["algorithms"][algorithm] for algorithm in ALGORITHM_LABELS)
    for key, label in (("best", "Best"), ("worst", "Worst"), ("mean", "Mean"), ("median", "Median"),
                       ("stddev", "Sample standard deviation of")):
        yield _row(f"{label} final soft penalty", ga["final"][key], sa["final"][key], "points")
    for key, label in (("mean", "Mean"), ("best", "Minimum"), ("worst", "Maximum")):
        yield _row(f"{label} runtime", ga["runtime"][key], sa["runtime"][key], "s")
    yield _row("Mean improvement", ga["mean_improvement"], sa["mean_improvement"], "points", higher=True)
    yield _row("Feasibility rate", ga["feasibility_rate"], sa["feasibility_rate"], "%", higher=True)


def _row(label, ga, sa, unit, *, higher=False):
    return dict(label=label, ga=ga, sa=sa, unit=unit, advantage=_advantage(ga, sa, higher=higher))


def best_seeds(analysis):
    best = {}
    for algorithm in ALGORITHM_LABELS:
        candidates = [(row[algorithm], row["seed"]) for row in analysis["by_seed"] if row.get(algorithm) is not None]
        best[algorithm] = min(candidates)[1] if candidates else None
    return best


def data_warnings(record):
    warnings = {}
    for _, run in paired_runs(record):
        counts = {finding["code"]: finding["message"] for finding in run["validation"]["warnings"]}
        if "ROOM_AVAILABILITY_UNKNOWN" in counts:
            counts["ROOM_AVAILABILITY_UNKNOWN"] = "Some occupied room periods have unconfirmed availability."
        for code, message in counts.items():
            entry = warnings.setdefault(code, {"code": code, "message": message, "runs": 0})
            entry["runs"] += 1
    return list(warnings.values())


def summarize(record):
    algorithms = {}
    component_order = tuple(record["objectives"])
    student_order = tuple(record["student_metric_definitions"])
    for algorithm in ALGORITHM_LABELS:
        rows = [(pair, run) for pair, run in paired_runs(record) if run["algorithm"] == algorithm]
        feasible = [(pair, run) for pair, run in rows if run["feasible"]]
        scores = [run["final_score"]["soft"] for _, run in feasible]
        improvements = [pair["initial_score"]["soft"] - run["final_score"]["soft"] for pair, run in feasible]
        runtimes = [run["runtime_seconds"] for _, run in rows]
        components = {}
        for key in component_order:
            values = [run["final_score"]["penalties"][key] for _, run in feasible if key in run["final_score"]["penalties"]]
            components[key] = dict(raw=mean(p["raw"] for p in values) if values else None,
                                   weighted=mean(p["weighted"] for p in values) if values else None)
        student = {}
        for key in student_order:
            values = [run["final_score"].get("student_metrics", {}).get(key) for _, run in feasible]
            known = [value for value in values if value is not None]
            student[key] = mean(known) if known else None
        histories = {}
        for _, run in feasible:
            for point in run["convergence"]:
                if point["soft"] is not None:
                    histories.setdefault(point["evaluations"], []).append(point["soft"])
        curve = [{"evaluations": step, "mean": mean(values), "n": len(values)} for step, values in sorted(histories.items())]
        algorithms[algorithm] = dict(final=_stats(scores), runtime=_stats(runtimes),
                                     mean_improvement=mean(improvements) if improvements else None,
                                     feasible=len(feasible), attempted=len(rows), feasibility_rate=len(feasible) / len(rows) if rows else None,
                                     components=components, student=student, convergence=curve)

    by_seed = []
    for pair in record["pairs"]:
        finals = {run["algorithm"]: run["final_score"]["soft"] if run["feasible"] else None for run in pair["runs"]}
        by_seed.append({"seed": pair["seed"], **finals})
    comparable = [values for values in by_seed if values.get("ga") is not None and values.get("sa") is not None]
    ga_wins = sum(_advantage(row["ga"], row["sa"]) == "GA" for row in comparable)
    sa_wins = sum(_advantage(row["ga"], row["sa"]) == "SA" for row in comparable)
    non_ties = ga_wins + sa_wins
    sign_p = min(1.0, 2 * sum(comb(non_ties, k) for k in range(min(ga_wins, sa_wins) + 1)) / (2 ** non_ties)) if non_ties else None
    ga, sa = algorithms["ga"], algorithms["sa"]
    deltas = [row["ga"] - row["sa"] for row in comparable]
    return {
        "algorithms": algorithms, "by_seed": by_seed,
        "paired": dict(comparable=len(comparable), ga_wins=ga_wins, sa_wins=sa_wins,
                       ties=len(comparable) - non_ties, mean_difference=mean(deltas) if deltas else None,
                       median_difference=median(deltas) if deltas else None,
                       sign_test_p=sign_p),
        "advantages": dict(soft=_advantage(ga["final"]["mean"], sa["final"]["mean"]),
                           runtime=_advantage(ga["runtime"]["mean"], sa["runtime"]["mean"]),
                           feasibility=_advantage(ga["feasibility_rate"], sa["feasibility_rate"], higher=True),
                           improvement=_advantage(ga["mean_improvement"], sa["mean_improvement"], higher=True),
                           components={key: _advantage(ga["components"][key]["weighted"], sa["components"][key]["weighted"])
                                       for key in component_order},
                           student={key: _advantage(ga["student"][key], sa["student"][key]) for key in student_order}),
    }


def chart_specs(record):
    """Format the persisted statistics; neither charts nor downloads evaluate a timetable."""
    analysis = record["analysis"]
    stats = analysis["algorithms"]
    algorithms = record.get("study", {}).get("algorithms", ALGORITHM_LABELS)

    def chart(title, kind, x_label, y_label, categories, values, *, errors=None, samples=None):
        series = []
        for algorithm in algorithms:
            item = {"label": ALGORITHM_LABELS[algorithm], "values": values(algorithm)}
            if errors:
                item["errors"] = errors(algorithm)
            if samples:
                item["samples"] = samples(algorithm)
            series.append(item)
        return dict(title=title, kind=kind, x_label=x_label, y_label=y_label, categories=categories, series=series)

    keys = list(record["objectives"])
    student_keys = [key for key in keys if record["objectives"][key]["student"]]
    curves = {algorithm: {point["evaluations"]: point for point in stats[algorithm]["convergence"]}
              for algorithm in ALGORITHM_LABELS}
    evaluations = sorted(set(curves["ga"]) | set(curves["sa"]))
    return [
        chart("Mean final soft penalty", "bar", "Final result", "Soft penalty (points)", ["Feasible runs"],
              lambda a: [stats[a]["final"]["mean"]], errors=lambda a: [stats[a]["final"]["stddev"]]),
        chart("Individual soft-constraint comparison", "bar", "Objective", "Mean weighted penalty (points)",
              [record["objectives"][key]["label"] for key in keys], lambda a: [stats[a]["components"][key]["weighted"] for key in keys]),
        chart("Convergence", "line", "Candidate evaluations", "Mean best soft penalty (points)", evaluations,
              lambda a: [curves[a].get(x, {}).get("mean") for x in evaluations],
              samples=lambda a: [curves[a].get(x, {}).get("n") for x in evaluations]),
        chart("Runtime comparison", "bar", "Search phase", "Mean wall-clock seconds", ["Algorithm runtime"],
              lambda a: [stats[a]["runtime"]["mean"]]),
        chart("Seed-by-seed paired comparison" if len(algorithms) == 2 else "Seed-by-seed results", "line",
              "Paired seed" if len(algorithms) == 2 else "Seed", "Final soft penalty (points)",
              [row["seed"] for row in analysis["by_seed"]], lambda a: [row.get(a) for row in analysis["by_seed"]]),
        chart("Student convenience comparison", "bar", "Student objective", "Mean weighted penalty (points)",
              [record["objectives"][key]["label"] for key in student_keys], lambda a: [stats[a]["components"][key]["weighted"] for key in student_keys]),
    ]

"""Compare the constructor, GA and SA with reproducible seeds and bounded budgets."""

import argparse
from collections import Counter
from dataclasses import asdict, replace
from html import escape
import json
from pathlib import Path
from statistics import mean, stdev
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.scheduler.constraints import validate_timetable
from backend.scheduler.initial_timetable import GENERATION_MODES
from backend.scheduler.inputs import load_inputs
from backend.scheduler.objective import FITNESS_MODEL
from backend.scheduler.optimizer import PreparedSolver, SearchConfig


def smaller(inputs):
    target = len(inputs.blocks) // 2
    selected = set()
    for block in inputs.blocks.values():
        selected.add(block.offering.id)
        if sum(item.offering.id in selected for item in inputs.blocks.values()) >= target:
            break
    blocks = {key: block for key, block in inputs.blocks.items() if block.offering.id in selected}
    return replace(inputs, blocks=blocks, published=tuple(m for m in inputs.published if m.block_id in blocks),
                   unresolved_projects={})


def experiment(seeds, generations, population, generation_mode="reference"):
    real, extended = (
        load_inputs(ROOT / "data" / name, ROOT / "data/scheduling-assumptions.json")
        for name in ("fall-2026.real.json", "fall-2026.experimental.json")
    )
    # Bound the number of fresh GA proposals including its initial population.
    sa_steps = (population - 1) * (generations + 1)
    standard = SearchConfig(
        iterations=generations, population_size=population, temperature=0.22, cooling_rate=0.97,
        generation_mode=generation_mode,
    )
    variants = {
        "GA": ("ga", standard),
        "SA": ("sa", replace(standard, iterations=sa_steps)),
        "GA without mutation": ("ga", replace(standard, mutation_rate=0.0)),
        "SA faster cooling": ("sa", replace(standard, iterations=sa_steps, cooling_rate=0.85)),
    }
    output = {"fitness_model": FITNESS_MODEL, "seeds": list(range(seeds)), "cases": {}}
    for name, inputs in (("Real subset", smaller(real)), ("Bahria real", real), ("Extended experiment", extended)):
        solver = PreparedSolver(inputs)
        baseline = solver.solve(config=replace(standard, seed=0))
        source_findings = Counter(issue.code for issue in validate_timetable(inputs, inputs.published).hard_violations)
        case = dict(
            blocks=len(inputs.blocks), published_hard_findings=dict(source_findings),
            preparation_seconds=baseline.preparation_seconds, baseline_hard=baseline.validation.hard_violation_count,
            baseline_soft=baseline.score.soft if baseline.score else None,
            baseline_penalties=asdict(baseline.score)["penalties"] if baseline.score else None,
            baseline_seconds=baseline.initial_runtime_seconds, generation_mode=generation_mode, variants={},
        )
        for label, (algorithm, config) in variants.items():
            if name != "Bahria real" and label not in ("GA", "SA"):
                continue
            runs = []
            for seed in range(seeds):
                result = solver.solve(algorithm, replace(config, seed=seed))
                runs.append(dict(
                    seed=seed, status=result.status, hard=result.validation.hard_violation_count,
                    soft=result.score.soft if result.score else None, seconds=result.search_seconds,
                    penalties=asdict(result.score)["penalties"] if result.score else None,
                    evaluations=result.evaluations, rejected=result.rejected, proposals=result.proposals,
                    progress=[point.soft for point in result.progress],
                ))
            case["variants"][label] = {"config": asdict(config), "runs": runs}
            scores = [run["soft"] for run in runs if run["soft"] is not None]
            quality = f"{mean(scores):.4f} ± {stdev(scores) if len(scores) > 1 else 0:.4f}" if scores else "none"
            print(f"{name:20} {label:20} {len(scores):2}/{seeds} feasible, soft {quality}; "
                  f"mean search {mean(run['seconds'] for run in runs):.4f}s", flush=True)
        output["cases"][name] = case
        print(f"  {case['blocks']} blocks; baseline soft {case['baseline_soft']}; source findings {dict(source_findings)}", flush=True)
    return output


def convergence_svg(case):
    size = 20
    curves = []
    colors = ("#176858", "#8352a5", "#558b84", "#b48a49")
    for (name, variant), color in zip(case["variants"].items(), colors):
        histories = [row["progress"] for row in variant["runs"] if row["progress"]]
        if histories:
            curve = [mean(run[round((len(run) - 1) * step / size)] for run in histories) for step in range(size + 1)]
            curves.append((name, color, curve))
    baseline = case["baseline_soft"]
    if not curves or baseline is None:
        raise ValueError("The convergence plot needs a feasible baseline and at least one trace")
    series = [value for _, _, values in curves for value in values] + [baseline]
    bottom, top = min(series) - 0.12, max(series) + 0.12
    def height(value):
        return 260 - (value - bottom) / (top - bottom) * 190
    svg = [
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 720 355" role="img" aria-label="Mean best soft penalty across seeds">',
        '<rect width="720" height="355" fill="#fff"/>',
        '<g font-family="system-ui,sans-serif" fill="#16343b">',
        '<text x="48" y="27" font-size="17" font-weight="bold">Bahria real — mean best soft penalty</text>',
        '<text x="48" y="48" font-size="12">Student convenience fitness · progress normalized to each search budget</text>',
        '<path d="M70 66V260H679" stroke="#657d82" fill="none"/>',
    ]
    for i in range(5):
        value = bottom + (top - bottom) * i / 4
        y = height(value)
        svg.extend((f'<path d="M70 {y:.1f}H679" stroke="#e5eded"/>',
                    f'<text x="29" y="{y + 4:.1f}" font-size="11">{value:.2f}</text>'))
    svg.append(f'<path d="M70 {height(baseline):.1f}H679" stroke="#596871" stroke-dasharray="5 4"/>')
    for index, (name, color, values) in enumerate(curves):
        points = " ".join(f"{70 + 609 * i / size:.2f},{height(value):.2f}" for i, value in enumerate(values))
        svg.extend((f'<polyline stroke="{color}" stroke-width="2.4" fill="none" points="{points}"/>',
                    f'<text x="{48 + index * 163}" y="320" fill="{color}" font-size="12">{escape(name)}</text>'))
    label = "seed 0 scratch constructor" if case.get("generation_mode") == "scratch" else "existing constructor"
    svg.extend(('<text x="65" y="281" font-size="11">0%</text><text x="650" y="281" font-size="11">100%</text>',
                f'<text x="48" y="340" font-size="11">Dashed line: {label}</text>', '</g></svg>'))
    return "\n".join(svg) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seeds", type=int, default=10)
    parser.add_argument("--generations", type=int, default=18)
    parser.add_argument("--population", type=int, default=9)
    parser.add_argument("--starting-method", choices=GENERATION_MODES, default="reference")
    parser.add_argument("--output", type=Path, help="Write raw runs, settings and convergence as JSON")
    parser.add_argument("--plot", type=Path, help="Write a convergence plot as SVG")
    args = parser.parse_args()
    if args.seeds < 1 or args.generations < 1 or args.population < 2:
        parser.error("Use at least one seed and generation and a population of at least two")
    print(f"Fitness model: {FITNESS_MODEL}")
    output = experiment(args.seeds, args.generations, args.population, args.starting_method)
    if args.output:
        args.output.write_text(json.dumps(output, indent=2), encoding="utf-8")
    if args.plot:
        args.plot.write_text(convergence_svg(output["cases"]["Bahria real"]), encoding="utf-8")


if __name__ == "__main__":
    main()

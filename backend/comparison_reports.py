"""Read-only CSV and Word exports of the same saved experimental results."""

import csv
from io import BytesIO, StringIO
import json
from math import nan
from threading import Lock

from backend.comparison_analysis import chart_specs, data_warnings, paired_runs
from backend.profiles import ProfileError


_PLOT_LOCK = Lock()


def comparison_csv(record):
    out = StringIO(newline="")
    keys = list(record["objectives"])
    student_keys = list(record["student_metric_definitions"])
    columns = ["experiment_id", "experiment_status", "institution", "term", "profile_id", "profile_revision",
               "dataset_revision", "dataset_sha256", "policies_sha256", "fitness_model",
               "algorithm", "starting_method", "programme", "seed", "stream_seed", "initial_fingerprint",
               "configuration", "initial_score", "final_score", "hard_violations", "feasible", "validation_status",
               "runtime_seconds", "candidate_evaluations", "evaluation_budget", "shared_seed_seconds", "stop_reason"]
    columns += [f"{key}_{unit}" for key in keys for unit in ("raw", "bound", "weight", "weighted")]
    columns += [f"student_{key}" for key in student_keys]
    study = record.get("study")
    if study:
        columns += ["study_batch", "study_case", "scale_pct", "dataset_source", "source_dataset_sha256",
                    "meetings", "scheduled_courses", "scheduled_offerings", "sections", "teachers", "rooms", "resources",
                    "synthetic_meetings", "fixed_external_bookings", "preparation_seconds", "improvement", "proposals",
                    "rejected", "hard_violation_codes", "seed_failures"]
    writer = csv.DictWriter(out, columns)
    writer.writeheader()
    for pair, run in paired_runs(record):
        initial, final = pair["initial_score"] or {}, run["final_score"] or {}
        row = dict(experiment_id=record["id"], experiment_status=record["status"],
                   institution=record["institution"]["name"], term=record["term"]["label"],
                   profile_id=record["profile_id"], profile_revision=record["profile_revision"],
                   dataset_revision=record["dataset"].get("revision", record["profile_revision"]),
                   dataset_sha256=record["dataset"]["sha256"], policies_sha256=record["dataset"]["policies_sha256"],
                   fitness_model=record["fitness_model"], algorithm=run["algorithm"].upper(),
                   starting_method=record["config"]["starting_method"], programme=record["config"]["programme"],
                   seed=pair["seed"], stream_seed=run["stream_seed"], initial_fingerprint=pair["initial_fingerprint"],
                   configuration=json.dumps(run["config"], sort_keys=True),
                   initial_score=initial.get("soft"), final_score=final.get("soft"),
                   hard_violations=run["validation"]["hard_violation_count"], feasible=run["feasible"],
                   validation_status=run["validation"]["status"], runtime_seconds=run["runtime_seconds"],
                   candidate_evaluations=run["evaluations"], evaluation_budget=record["config"]["evaluation_budget"],
                   shared_seed_seconds=pair["seed_seconds"], stop_reason=run["stop_reason"])
        for key in keys:
            for unit in ("raw", "bound", "weighted"):
                row[f"{key}_{unit}"] = final.get("penalties", {}).get(key, {}).get(unit)
            row[f"{key}_weight"] = record["weights"][key]
        row.update({f"student_{key}": final.get("student_metrics", {}).get(key) for key in student_keys})
        if study:
            dataset = record["dataset"]
            row.update(study_batch=study["batch_id"], study_case=study["case"], scale_pct=study["scale_pct"],
                       dataset_source=study["source_label"], source_dataset_sha256=dataset.get("source_sha256", dataset["sha256"]),
                       fixed_external_bookings=record["constraints"]["fixed_external_bookings"],
                       preparation_seconds=record.get("preparation_seconds"),
                       improvement=initial["soft"] - final["soft"] if initial and final else None,
                       proposals=run["proposals"], rejected=json.dumps(run["rejected"], sort_keys=True),
                       hard_violation_codes=json.dumps(sorted({finding["code"] for finding in run["validation"]["hard_violations"]})),
                       seed_failures=json.dumps(pair["failures"], ensure_ascii=False))
            row.update({key: dataset[key] for key in ("meetings", "scheduled_courses", "scheduled_offerings", "sections",
                                                     "teachers", "rooms", "resources", "synthetic_meetings")})
        writer.writerow({key: "'" + value if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@"))
                         else value for key, value in row.items()})
    return out.getvalue().encode("utf-8-sig")


def _number(value):
    if value is None:
        return "N/A"
    if isinstance(value, float):
        return f"{value:.3g}" if 0 < abs(value) < .0001 else f"{value:.4f}"
    return str(value)


def _plot(spec, Figure, FigureCanvasAgg):
    figure = Figure(figsize=(7.2, 3.5), dpi=165, facecolor="white", layout="constrained")
    FigureCanvasAgg(figure)
    axes = figure.subplots()
    categories = spec["categories"]
    if any(value is not None for series in spec["series"] for value in series["values"]):
        lower_limit = 0
        for index, series in enumerate(spec["series"]):
            values = [value if value is not None else nan for value in series["values"]]
            color = ("#303030", "#8d8d8d")[index]
            if spec["kind"] == "bar":
                offset = (-0.18, 0.18)[index] if len(spec["series"]) == 2 else 0
                errors = [value or 0 for value in series["errors"]] if "errors" in series else None
                axes.bar([x + offset for x in range(len(categories))], values, width=0.34, label=series["label"],
                         color=color, yerr=errors, capsize=4, hatch=(None, "//")[index])
                if errors:
                    lower_limit = min(lower_limit, *(value - error for value, error in zip(values, errors)))
            else:
                axes.plot(categories, values, label=series["label"], color=color, linestyle=("-", "--")[index],
                          marker="o" if len(categories) <= 20 else None, markersize=3)
        if spec["kind"] == "bar":
            axes.set_xticks(range(len(categories)), categories, rotation=28 if len(categories) > 4 else 0,
                            ha="right" if len(categories) > 4 else "center")
            axes.set_ylim(bottom=lower_limit)
        axes.legend(frameon=False)
        axes.grid(axis="y", color="#dedede", linewidth=.6)
        axes.set_axisbelow(True)
    else:
        axes.text(.5, .5, "No comparable feasible observations", ha="center", va="center", transform=axes.transAxes)
        axes.set_xticks([])
        axes.set_yticks([])
    axes.set_title(spec["title"], fontsize=11)
    axes.set_xlabel(spec["x_label"], fontsize=9)
    axes.set_ylabel(spec["y_label"], fontsize=9)
    axes.tick_params(labelsize=8)
    buffer = BytesIO()
    figure.savefig(buffer, format="png")
    buffer.seek(0)
    return buffer


def academic_report(record):
    try:
        from docx import Document
        from docx.enum.text import WD_ALIGN_PARAGRAPH
        from docx.oxml import OxmlElement
        from docx.oxml.ns import qn
        from docx.shared import Inches, Pt, RGBColor
        from matplotlib.backends.backend_agg import FigureCanvasAgg
        from matplotlib.figure import Figure
    except ImportError as error:
        raise ProfileError("Word export requires python-docx and matplotlib. Install requirements-report.txt.") from error

    doc = Document()
    section = doc.sections[0]
    section.page_width, section.page_height = Inches(8.27), Inches(11.69)
    section.top_margin = section.bottom_margin = Inches(.82)
    section.left_margin = section.right_margin = Inches(.83)
    for name in ("Normal", "Title", "Subtitle", "Heading 1", "Heading 2", "Caption"):
        style = doc.styles[name]
        style.font.name = "Calibri"
        style.font.color.rgb = RGBColor.from_string("222222")
    doc.styles["Normal"].font.size = Pt(11)
    doc.styles["Normal"].paragraph_format.space_after = Pt(7)
    doc.styles["Normal"].paragraph_format.line_spacing = 1.12
    doc.styles["Caption"].font.size = Pt(9)
    doc.styles["Caption"].font.italic = True
    footer = section.footer.paragraphs[0]
    footer.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    footer.add_run("Page ")
    page = OxmlElement("w:fldSimple")
    page.set(qn("w:instr"), "PAGE")
    footer._p.append(page)
    study = record.get("study")
    algorithms = tuple(study["algorithms"]) if study else ("ga", "sa")
    solver_headers = tuple(name.upper() for name in algorithms)
    paired_experiment = len(algorithms) == 2
    doc.core_properties.title = (f"Smart Time Table Generator — {study['family']}: {study['label']}" if study
                                 else "Smart Time Table Generator — GA vs SA Experimental Comparison")

    def number(value):
        if study and isinstance(value, float):
            return f"{value:.6f}"
        return _number(value)

    table_number = 0

    def table(caption, headers, rows):
        nonlocal table_number
        table_number += 1
        label = doc.add_paragraph(f"Table {table_number}. {caption}", style="Caption")
        label.paragraph_format.keep_with_next = True
        grid = doc.add_table(rows=1, cols=len(headers))
        grid.style = "Table Grid"
        grid.rows[0]._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
        for cell, name in zip(grid.rows[0].cells, headers):
            cell.paragraphs[0].add_run(name).bold = True
        for values in rows:
            for cell, value in zip(grid.add_row().cells, values):
                cell.text = number(value)
        for row in grid.rows:
            row._tr.get_or_add_trPr().append(OxmlElement("w:cantSplit"))
            for cell in row.cells:
                for paragraph in cell.paragraphs:
                    paragraph.paragraph_format.space_after = Pt(3)
                    for run in paragraph.runs:
                        run.font.size = Pt(9)

    config, dataset, constraints = (record[key] for key in ("config", "dataset", "constraints"))
    method = config["starting_method"].title()
    summary = record["analysis"]
    stats = summary["algorithms"]
    scope = config["programme"] or "Full term"
    title = doc.add_heading(doc.core_properties.title, 0)
    title.paragraph_format.space_before = Pt(92)
    doc.add_paragraph("Paired-seed experimental report" if paired_experiment else "One-parameter sensitivity experiment", style="Subtitle")
    doc.add_paragraph(f"{record['institution']['name']} · {record['term']['label']} · {scope}")
    doc.add_paragraph(f"Experiment {record['id']}\nCreated {record['created_at']} (UTC)\n"
                      f"{method} starting method · {len(record['pairs'])}/{len(record['seeds'])} completed pairs · {record['status'].title()}")
    doc.add_page_break()
    doc.add_heading("2. Introduction and objectives", level=1)
    doc.add_paragraph("Compare the quality, feasibility, runtime and convergence of GA and SA on a shared scheduling problem."
                      if paired_experiment else f"Measure this {solver_headers[0]} configuration against the matching 100% control "
                      "from the same batch. Only the solver whose parameter is varied is run in this record.")
    doc.add_heading("3. Dataset and scheduling problem", level=1)
    doc.add_paragraph(f"Profile {record['profile_id']} revision {record['profile_revision']}; scope: {scope}. "
                      f"The snapshot contains {dataset['meetings']} required meetings, {dataset['sections']} sections, "
                      f"{dataset['teachers']} teacher labels and {dataset['rooms']} candidate rooms. "
                      f"It contains {dataset['published_meetings']} published placements for the scope and excludes "
                      f"{dataset['unresolved_offerings']} offerings whose requirements are unresolved.")
    doc.add_paragraph(f"Dataset revision {dataset.get('revision', record['profile_revision'])} · schema {dataset['schema']}.")
    doc.add_paragraph(f"Dataset SHA-256: {dataset['sha256']}\nPolicies SHA-256: {dataset['policies_sha256']}")
    if study:
        doc.add_paragraph(f"Study batch: {study['batch_id']} · case: {study['case']}. {study['source_label']}. "
                          f"{dataset['scheduled_courses']} scheduled courses, {dataset['scheduled_offerings']} timed offerings, "
                          f"{dataset['synthetic_meetings']} synthetic meetings and {dataset['resources']} exclusive resources. "
                          f"Source dataset SHA-256: {dataset.get('source_sha256', dataset['sha256'])}.")
        software = study["software"]
        doc.add_paragraph(f"{software['python_implementation']} {software['python']} · {software['system']} · "
                          f"PYTHONHASHSEED={software['python_hash_seed']}. Source-file checksums are in the saved record.")
    doc.add_heading("4. Experimental methodology", level=1)
    doc.add_paragraph(f"Starting candidates, constraints and weights are matched by seed across configurations on the same dataset. "
                      f"Each has a cap of {config['evaluation_budget']} evaluations, including the common seed and GA population evaluations. "
                      "An evaluation validates a proposed complete candidate and scores it if feasible; failed constructions and cached parent reuse are not evaluations. "
                      "Search stops at the evaluation cap, when there are no movable placements, or after "
                      f"{record.get('methodology', {}).get('proposal_limit', 10 * config['evaluation_budget'])} proposals. "
                      "Final verification does not rescore the candidate.")
    doc.add_paragraph("Construction, GA and SA have separate random streams (first 64 bits of SHA-256 of seed:stream, "
                      "with stream tags construction, ga and sa). GA goes first for odd seeds; SA goes first for even seeds. "
                      "The run time covers algorithm search and final validation, with common preparation and seed construction reported separately.")
    doc.add_heading("5. Hard and soft constraints", level=1)
    doc.add_paragraph("Required sessions must be scheduled exactly once with their assigned teachers or approved substitutions. "
                      "Sessions must fit their required length, group-specific teaching periods, closures, room rules, and applicable locks. "
                      "The validator checks teacher, room, section and exclusive-resource clashes, supplied unavailability and capacities. "
                      f"Locked meetings in scope: {constraints['locked_meetings']}. Invalid candidates are not assigned soft scores.")
    doc.add_paragraph("Room types by component: " + "; ".join(f"{kind}: {', '.join(rooms) or 'none'}"
                                                               for kind, rooms in constraints["room_types"].items()) + ".")
    if constraints["room_matrix"]:
        source = dataset.get("room_matrix_source") or {}
        doc.add_paragraph("Known room closures block any affected period of a session. Unknown room periods produce data-quality warnings. "
                          f"Room-matrix source: {source.get('file', 'saved dataset')}, {source.get('sheet', 'room availability data')}.")
    else:
        doc.add_paragraph("This dataset supplies no separate room availability matrix; explicit room policies still apply.")
    if constraints.get("model") == "published-occupancy-v1":
        doc.add_paragraph(f"Fixed external bookings: {constraints['fixed_external_bookings']}. The staff worksheet's booking "
                          "counts are source evidence; only confirmed room restrictions and external bookings constrain room use.")
    else:
        doc.add_paragraph("This study used the saved constraint model of its original profile revision. Its availability and scope rules may differ from current runs.")
    lab = record.get("lab_capacity")
    if lab and lab["required"]:
        doc.add_paragraph(f"Lab room upper bound before teacher and section clashes: {lab['possible_upper_bound']} for "
                          f"{lab['required']} required meetings. {lab['confirmed_usable']} have confirmed room capacity; "
                          f"the remaining potential capacity of {lab['unknown_capacity']} depends on unknown periods.")
    doc.add_heading("6. Fitness function and objective weights", level=1)
    doc.add_paragraph(f"Fitness version: {record['fitness_model']}. Soft penalty sums weight × raw penalty ÷ fixed bound; "
                      "a zero bound contributes zero. Lower is better. Differences from the published timetable are not a penalty.")
    table("Objective weights and scored quantities", ("Objective", "Weight", "Raw quantity"),
          [(row["label"], record["weights"][key], row["meaning"]) for key, row in record["objectives"].items()])
    if "teacher_preferences_known" in dataset:
        doc.add_paragraph(f"Teacher preferences are recorded for {dataset['teacher_preferences_known']} of "
                          f"{dataset['teachers']} teaching labels. No preference is inferred for missing entries.")
    hours = constraints["student_hours"]
    def clock(minutes):
        return "unconfigured" if minutes is None else f"{minutes // 60:02d}:{minutes % 60:02d}"
    doc.add_paragraph(f"Student start limit: {clock(hours['earliest_start'])}; finish limit: {clock(hours['latest_finish'])}. "
                      f"The time window is {'enforced' if hours['enforce_time_window'] else 'a soft preference when configured'}. "
                      f"Preferred daily contact limit: {str(hours['max_daily_contact_minutes']) + ' minutes' if hours['max_daily_contact_minutes'] is not None else 'unconfigured'}.")
    doc.add_heading("7. Genetic Algorithm", level=1)
    doc.add_paragraph(f"Population target {config['ga_population']}; mutation rate {number(config['ga_mutation_rate'])}. "
                      "Tournament selection combines whole offerings from the parents. Incompatible placements are repaired or discarded. "
                      "Mutation proposes a relocation, a room change, or a swap. Elitism retains the best feasible result.")
    doc.add_heading("8. Simulated Annealing", level=1)
    doc.add_paragraph(f"Initial temperature {number(config['sa_temperature'])}; cooling factor {number(config['sa_cooling_rate'])}. "
                      "The solver samples feasible neighbors, accepts improvements and ties, and accepts uphill moves with probability exp(−Δ/T). "
                      "Temperature decreases after each proposal; the best feasible result is retained.")
    doc.add_heading("9. Starting method", level=1)
    doc.add_paragraph(f"Selected: {method}. Reference repairs the published timetable deterministically, then reuses the repaired placements "
                      "across seed pairs. GA builds variants around that shared start. Scratch builds a fresh feasible timetable per seed "
                      "without imported placements; GA can build additional independent candidates. If construction fails, both runs report an unavailable start.")
    for n, option in ((10, "Reference"), (11, "Scratch")):
        doc.add_heading(f"{n}. {option} experiment results", level=1)
        if method != option:
            doc.add_paragraph("Not run in this experiment. This report uses only the selected saved record.")
            continue
        rows = [(title, *(stats[a]["final"][key] for a in algorithms)) for key, title in (
            ("best", "Best final score"), ("worst", "Worst final score"), ("mean", "Mean final score"),
            ("median", "Median final score"), ("stddev", "Sample standard deviation"),
        )]
        rows.append(("Feasible / attempted", *(f'{stats[a]["feasible"]}/{stats[a]["attempted"]}' for a in algorithms)))
        rows.append(("Feasibility rate", *(f'{stats[a]["feasibility_rate"]:.1%}' if stats[a]["feasibility_rate"] is not None else None for a in algorithms)))
        rows.append(("Mean improvement", *(stats[a]["mean_improvement"] for a in algorithms)))
        table(f"{method} outcome summary", ("Metric", *solver_headers), rows)
    doc.add_heading("12. Paired statistical comparison" if paired_experiment else "12. Matched baseline", level=1)
    paired = summary["paired"]
    if paired_experiment:
        doc.add_paragraph(f"Comparable feasible pairs: {paired['comparable']}. GA wins: {paired['ga_wins']}; SA wins: {paired['sa_wins']}; ties: {paired['ties']}. "
                           f"Mean paired GA − SA difference: {number(paired['mean_difference'])} points. "
                           f"Exact two-sided sign-test p-value (excluding ties): {number(paired['sign_test_p'])}. "
                           "A negative paired difference favors GA; a positive difference favors SA on the measured penalty.")
    else:
        doc.add_paragraph("Use the matching solver from the 100% workload control in the batch manifest. "
                          "The starting fingerprints allow the scores to be paired by seed across records.")
    advantages = summary["advantages"]
    ranking_header = ("Lower mean",) if paired_experiment else ()
    table("Mean weighted soft penalties (lower is better)", ("Objective", *solver_headers, *ranking_header),
          [(obj["label"], *(stats[a]["components"][key]["weighted"] for a in algorithms),
            *((advantages["components"][key],) if paired_experiment else ()))
           for key, obj in record["objectives"].items()])
    doc.add_heading("13. Student convenience", level=1)
    table("Mean measurements from feasible final timetables", ("Measure", "Unit", *solver_headers, *ranking_header),
          [(item["label"], item["unit"], *(stats[a]["student"][key] for a in algorithms),
            *((advantages["student"][key],) if paired_experiment else ()))
           for key, item in record["student_metric_definitions"].items()])
    doc.add_paragraph("Attendance and short days count section-days across the scope. A short day has less contact than twice "
                      "the section's average eligible period length. Early/late minutes are N/A for unconfigured preferred hours.")
    doc.add_heading("14. Convergence and runtime", level=1)
    table("Wall-clock runtime in seconds (all attempted runs)", ("Metric", *solver_headers),
          [(label, *(stats[a]["runtime"][key] for a in algorithms)) for key, label in
           (("mean", "Mean"), ("best", "Minimum"), ("worst", "Maximum"))])
    doc.add_paragraph(f"Shared placement preparation: {number(record.get('preparation_seconds'))} s. The appendix gives shared seed time. "
                      "Convergence uses only runs that reached each evaluation count. Error bars show sample standard deviation.")
    for index, spec in enumerate(chart_specs(record), 1):
        image = doc.add_paragraph()
        image.paragraph_format.keep_with_next = True
        image.alignment = WD_ALIGN_PARAGRAPH.CENTER
        with _PLOT_LOCK:
            plot = _plot(spec, Figure, FigureCanvasAgg)
        image.add_run().add_picture(plot, width=Inches(6.45))
        doc.add_paragraph(f"Figure {index}. {spec['title']} from the saved {method.lower()} experiment.", style="Caption")
    doc.add_heading("15. Discussion of findings and trade-offs", level=1)
    if paired_experiment:
        doc.add_paragraph(f"Lower mean final penalty: {advantages['soft']}. Lower mean runtime: {advantages['runtime']}. "
                          f"Higher feasibility rate: {advantages['feasibility']}. Greater mean improvement: {advantages['improvement']}.")
    doc.add_paragraph("A lower aggregate score can trade off individual soft objectives. Runtime is machine-dependent; "
                      "equal evaluations do not imply equal computation time.")
    doc.add_heading("16. Limitations and data assumptions", level=1)
    for note in record["assumptions"]:
        doc.add_paragraph(note, style="List Bullet")
    if record.get("error"):
        doc.add_paragraph(f"Experiment error: {record['error']}")
    failure_messages = list(dict.fromkeys(failure["message"] for pair in record["pairs"] for failure in pair["failures"]))
    for message in failure_messages:
        doc.add_paragraph(message, style="List Bullet")
    warnings = data_warnings(record)
    if warnings:
        table("Observed data-quality warnings", ("Finding", "Runs"), [(row["message"], row["runs"]) for row in warnings])
    doc.add_heading("17. Conclusion", level=1)
    if not paired_experiment:
        analysis = stats[algorithms[0]]
        doc.add_paragraph(f"{analysis['feasible']}/{analysis['attempted']} feasible runs. Mean final soft penalty: "
                          f"{number(analysis['final']['mean'])}. Interpret this result relative to the matching 100% control.")
    elif not paired["comparable"]:
        doc.add_paragraph("No seed pair produced two feasible outcomes, so the record does not support a paired quality ranking.")
    else:
        quality = "The mean final penalty was tied." if advantages["soft"] == "Tie" else f"{advantages['soft']} had the lower mean final penalty."
        speed = "Mean runtime was tied." if advantages["runtime"] == "Tie" else f"{advantages['runtime']} had the shorter mean runtime."
        doc.add_paragraph(f"For this scope, {method.lower()} initialization and budget, {quality} {speed} "
                          f"{paired['comparable']} pairs produced two feasible outcomes. These observations apply to the recorded scope and parameters.")
    doc.add_heading("18. Appendix: seeds, parameters and detailed results", level=1)
    doc.add_paragraph("Requested seeds: " + ", ".join(map(str, record["seeds"])) + ".")
    table("Experiment configuration", ("Parameter", "Value"), list(config.items()))
    table("Results by seed and algorithm", ("Seed", "Solver", "Initial", "Final", "Hard", "Evals", "Seconds", "Stop"), [
        (pair["seed"], run["algorithm"].upper(), (pair["initial_score"] or {}).get("soft"),
         (run["final_score"] or {}).get("soft"), run["validation"]["hard_violation_count"], run["evaluations"],
         run["runtime_seconds"], run["stop_reason"].replace("_", " ")) for pair, run in paired_runs(record)])
    if study:
        table("Validation and improvement by seed", ("Seed", "Solver", "Status", "Improvement", "Proposals"), [
            (pair["seed"], run["algorithm"].upper(), run["validation"]["status"],
             pair["initial_score"]["soft"] - run["final_score"]["soft"] if run["feasible"] else None,
             run["proposals"]) for pair, run in paired_runs(record)])
    table("Shared initial solutions", ("Seed", "Seed seconds", "Construction stream", "Seed SHA-256"), [
        (pair["seed"], pair["seed_seconds"], pair["construction_seed"], pair["initial_fingerprint"])
        for pair in record["pairs"]])
    doc.add_paragraph("The CSV contains each run's random stream, configuration and objective components at saved precision.")
    output = BytesIO()
    doc.save(output)
    return output.getvalue()

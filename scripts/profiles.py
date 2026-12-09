"""Manage saved profiles, generate or repair timetables, and export CSV."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.profiles import ProfileError, ProfileStore  # noqa: E402
from backend.application import TimetableApplication, timetable_csv  # noqa: E402
from backend.adapters.bahria_staff import read_staff_workbook  # noqa: E402
from backend.profiles.store import _atomic_write  # noqa: E402
from backend.scheduler.initial_timetable import GENERATION_MODES  # noqa: E402
from backend.scheduler.optimizer import ALGORITHMS, DEFAULT_CANDIDATE_BUDGET, SearchConfig  # noqa: E402
from backend.scheduler.schema import validate_canonical_dataset  # noqa: E402


def _document(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ProfileError(f"Cannot read {path}: {error}") from error


def _print_profiles(store):
    profiles = store.list_profiles()
    if not profiles:
        print("No saved profiles.")
        return
    active = store.active_profile_id()
    for profile in profiles:
        marker = "*" if profile.profile_id == active else " "
        default = " [default]" if profile.is_default else ""
        print(
            f"{marker} {profile.profile_id}{default}  "
            f"{profile.institution_name} - {profile.term_label}  "
            f"rev {profile.revision}  programmes={','.join(profile.programmes) or '-'}"
        )


def _run(store, args):
    app = TimetableApplication(store)
    body = {
        "programme": args.programme, "semester": args.semester, "section": args.section,
        "algorithm": args.algorithm, "baseline_id": args.baseline, "scope": args.scope,
        "exceptions": [{"kind": kind, "id": resource, "period_id": slot} for kind, resource, slot in args.block],
        "config": {
            "repair": args.repair, "seed": args.seed, "iterations": args.iterations,
            "population_size": args.population_size, "mutation_rate": args.mutation_rate,
            "temperature": args.temperature, "cooling_rate": args.cooling_rate,
            "generation_mode": args.generation_mode, "candidate_budget": args.candidate_budget,
            "weights": _document(args.weights) if args.weights else {},
        },
    }
    if args.week_of is not None:
        body["week_of"] = args.week_of
    result = app.generate(body)
    print(f"Profile: {result['profile_id']} ({result['institution']['name']} - {result['term']['label']})")
    print(f"Selection: {args.programme} semester {args.semester}, {args.section}")
    if result["scope"] == "programme":
        print(f"Scope: selected programme only; {result['fixed_external_bookings']} confirmed external bookings held fixed")
    print(f"Algorithm: {args.algorithm} (seed {args.seed})")
    print(f"Starting method: {'repair' if args.repair else args.generation_mode}")
    initialization = result["initialization"]
    print(f"Initialization: {initialization['source']}; {len(initialization['meetings'])} seed meetings; "
          f"{initialization['distinct_candidates']}/{initialization['population_size']} distinct initial candidates")
    print(f"Status: {result['status']}")
    print(f"Meetings: {len(result['meetings'])}/{result['required_meetings']} "
          f"(unresolved projects excluded: {result['unresolved_offerings']})")
    print(f"Validation: {result['validation']['status']}")
    print(f"Hard violations: {result['validation']['hard_violation_count']}")
    room_findings = sum(issue["code"] in ("ROOM_UNAVAILABLE", "ROOM_SLOT_UNAVAILABLE", "ROOM_OUTSIDE_AUTHORIZED_WINDOW")
                        for issue in result["validation"]["hard_violations"])
    coverage = sum(issue["details"]["unknown_room_periods"] for issue in result["validation"]["warnings"]
                   if issue["code"] == "ROOM_AVAILABILITY_UNKNOWN")
    print(f"Room availability violations: {room_findings}; occupied room periods with unknown availability: {coverage}")
    lab = result["lab_capacity"]
    if lab["required"]:
        print(f"Lab room capacity before shared teacher/section clashes: {lab['required']} required; "
              f"{lab['theoretical']} theoretical, {lab['after_room_restrictions']} after confirmed restrictions, "
              f"{lab['possible_upper_bound']} after fixed bookings ({lab['confirmed_usable']} confirmed, "
              f"{lab['unknown_capacity']} additional dependent on unknown availability).")
        print(f"Lab capacity assessment: {lab['status']}")
    for warning in result["validation"]["warnings"]:
        if warning["code"] in ("PROGRAMME_DATA_INCOMPLETE", "EXTERNAL_BOOKINGS_UNCONFIRMED", "LEGACY_OCCUPANCY_EVIDENCE"):
            print(warning["message"])
    print(f"Generation runtime: {result['runtime_seconds']:.3f}s; "
          f"candidate proposals: {result['proposals']}/{result['candidate_budget']}")
    if result["changes"]:
        print(f"Mandatory corrections: {len(result['changes']['mandatory_corrections'])}")
        print(f"Optional changed meetings: {result['changes']['optional_changed_meetings']}")
        comparison = result["changes"]["comparison"]
        if comparison:
            baseline = "saved repair baseline" if result["parent_id"] else "imported timetable"
            print(f"Compared with {baseline}: {comparison['changed_meetings']}/{comparison['compared_meetings']} "
                  f"changed; {comparison['day_changes']} day, {comparison['time_changes']} clock-time, "
                  f"{comparison['room_changes']} room changes")
    if result["score"] is not None:
        initial = result["initial_score"]
        print(f"Soft penalty: {result['score']['soft']:.4f}; objective: {result['score']['objective']:.4f}")
        if initial is not None:
            print(f"Initial scheduler soft penalty: {initial['soft']:.4f}")
    for failure in result["failures"]:
        print(failure["message"])
    if result.get("curriculum"):
        comparison = result["curriculum"]
        print(
            f"Curriculum: matched={len(comparison['matched'])} missing={len(comparison['missing'])} "
            f"additional={len(comparison['additional'])} electives_resolved={len(comparison['elective_resolved'])} "
            f"electives_unresolved={len(comparison['elective_unresolved'])}"
        )
    if args.save:
        snapshot = app.revisions.save(result, args.save)
        print(f"Saved timetable revision {snapshot['revision']}: {snapshot['id']}")
    if args.export:
        _atomic_write(Path(args.export), timetable_csv(result).encode("utf-8-sig"))
        print(f"Exported {args.export}")
    return 0 if result["status"] == "COMPLETE" else 1


def _import_staff(store, args):
    profile_id = args.profile or store.active_profile_id()
    if profile_id is None:
        raise ProfileError("Open the target Bahria term profile before importing.")
    workbook = args.workbook
    if workbook is None:
        expected = ROOT / "data" / "source" / "timeTableHaroon.xlsx"
        workbook = expected if expected.is_file() else ROOT / "timeTableHaroon.xlsx"
    loaded = store.load(profile_id)
    dataset, report = read_staff_workbook(loaded, workbook, include_programmes=not args.matrix_only)
    validate_canonical_dataset(dataset)
    if args.report and args.report.exists():
        raise ProfileError("Choose a new report path; the importer will not overwrite an existing file.")
    if args.preview:
        print("Preview: no profile revision written.")
    elif dataset == loaded.dataset:
        print(f"{profile_id} revision {loaded.revision} already contains this workbook.")
    else:
        saved = store.save_correction(
            profile_id, dataset=dataset, expected_revision=loaded.revision,
            note=f"Imported {workbook.name} ({report['source']['sha256']}) as published booking evidence; audited formula coverage separately from room availability.",
        )
        print(f"Imported into {profile_id} revision {saved.revision}.")
    summary = json.dumps(report, indent=2, ensure_ascii=False)
    if args.report:
        with args.report.open("x", encoding="utf-8", newline="\n") as output:
            json.dump({**report, "occupancy_evidence": dataset["room_occupancy_evidence"]}, output, indent=2, ensure_ascii=False)
            output.write("\n")
        print(f"Import report: {args.report}")
    else:
        print(summary)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=None, help="Profile store root (default: profiles/)")
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("list", help="List saved profiles")
    subparsers.add_parser("seed-default", help="Materialize the shipped default if missing")

    show = subparsers.add_parser("show", help="Show one saved profile")
    show.add_argument("profile")

    validate = subparsers.add_parser("validate", help="Validate one saved profile")
    validate.add_argument("profile")

    for name, help_text in (
        ("activate", "Set the active profile"),
        ("set-default", "Mark a profile as the protected default"),
        ("delete", "Delete a non-default profile"),
        ("recover", "Restore the last valid saved revision of a damaged profile"),
    ):
        command = subparsers.add_parser(name, help=help_text)
        command.add_argument("profile")

    import_command = subparsers.add_parser("import", help="Import canonical profile JSON files")
    import_command.add_argument("profile")
    import_command.add_argument("--dataset", required=True)
    import_command.add_argument("--policies", required=True)
    import_command.add_argument("--curriculum")
    import_command.add_argument("--default", action="store_true")
    import_command.add_argument("--replace", action="store_true")

    staff = subparsers.add_parser("import-staff", help="Audit and import Bahria staff workbook booking evidence")
    staff.add_argument("workbook", nargs="?", type=Path)
    staff.add_argument("--profile", help="Target profile ID (default: the active profile)")
    staff.add_argument("--preview", action="store_true", help="Inspect without writing a profile revision")
    staff.add_argument("--matrix-only", action="store_true", help="Audit occupancy and programme evidence without adding requirements")
    staff.add_argument("--report", type=Path, help="Write the import report to a new JSON file")

    correct = subparsers.add_parser("correct", help="Save a correction with an audit note")
    correct.add_argument("profile")
    correct.add_argument("--note", required=True)
    correct.add_argument("--dataset")
    correct.add_argument("--policies")
    correct.add_argument("--curriculum")

    run = subparsers.add_parser("run", help="Normal run: programme, semester, section")
    run.add_argument("--programme", required=True)
    run.add_argument("--semester", required=True, type=int)
    run.add_argument("--section", required=True)
    run.add_argument("--scope", choices=("term", "programme"), default="term",
                     help="Schedule the full term, or restrict to the selected programme")
    defaults = SearchConfig()
    run.add_argument("--algorithm", choices=ALGORITHMS, default="initial")
    run.add_argument("--starting-method", "--generation-mode", dest="generation_mode", choices=GENERATION_MODES,
                     default=defaults.generation_mode, help="Reuse published placements or generate from scratch")
    run.add_argument("--seed", type=int, default=defaults.seed)
    budget = run.add_mutually_exclusive_group()
    budget.add_argument("--candidate-budget", type=int,
                        help=f"Shared GA/SA proposal limit (default: {DEFAULT_CANDIDATE_BUDGET})")
    budget.add_argument("--iterations", type=int, help="Explicit GA generations or SA steps")
    run.add_argument("--population-size", type=int, default=defaults.population_size)
    run.add_argument("--mutation-rate", type=float, default=defaults.mutation_rate)
    run.add_argument("--temperature", type=float, default=defaults.temperature)
    run.add_argument("--cooling-rate", type=float, default=defaults.cooling_rate)
    run.add_argument("--week-of", help="ISO Monday date for one-off calendar closures")
    run.add_argument("--weights", help="Path to a JSON object overriding soft penalty weights")
    run.add_argument("--repair", action="store_true")
    run.add_argument("--baseline", help="Saved timetable ID for repair; defaults to the published baseline")
    run.add_argument("--block", action="append", nargs=3, default=[], metavar=("KIND", "ID", "PERIOD"),
                     help="Repair: block an assigned teacher or room (kind: teacher or room)")
    run.add_argument("--save", metavar="NAME", help="Save the feasible result as an immutable revision")
    run.add_argument("--export", metavar="CSV", help="Export the complete timetable to CSV")
    subparsers.add_parser("timetables", help="List the active profile's timetable revisions")

    args = parser.parse_args(argv)
    store = ProfileStore(Path(args.root) if args.root else ROOT / "profiles")

    try:
        if args.command != "recover":
            # An explicit import can bootstrap a new store without seed data.
            store.initialize(seed_default=args.command != "import")
        if args.command == "list":
            _print_profiles(store)
        elif args.command == "seed-default":
            _print_profiles(store)
        elif args.command == "show":
            loaded = store.load(args.profile)
            print(json.dumps(loaded.profile, indent=2, ensure_ascii=False))
        elif args.command == "validate":
            loaded = store.load(args.profile)
            loaded.scheduling_inputs()
            print(
                f"Profile {loaded.profile_id} is valid: revision {loaded.revision}, "
                f"groups={len(loaded.dataset['groups'])}, "
                f"offerings={len(loaded.dataset['offerings'])}, "
                f"rooms={len(loaded.dataset['rooms'])}, "
                f"teachers={len(loaded.dataset['teachers'])}"
            )
        elif args.command == "activate":
            store.activate(args.profile)
            print(f"Active profile: {args.profile}")
        elif args.command == "set-default":
            store.set_default(args.profile)
            print(f"Default profile: {args.profile}")
        elif args.command == "delete":
            store.delete(args.profile)
            print(f"Deleted profile: {args.profile}")
        elif args.command == "recover":
            summary = store.recover(args.profile)
            print(f"Valid revision for {summary.profile_id}: {summary.revision}")
        elif args.command == "import":
            summary = store.import_profile(
                args.profile,
                dataset=_document(args.dataset),
                policies=_document(args.policies),
                curriculum=_document(args.curriculum) if args.curriculum else None,
                import_record={"adapter": "canonical-json"},
                is_default=args.default,
                replace=args.replace,
            )
            print(f"Imported {summary.profile_id} (revision {summary.revision})")
        elif args.command == "correct":
            summary = store.save_correction(
                args.profile,
                note=args.note,
                dataset=_document(args.dataset) if args.dataset else None,
                policies=_document(args.policies) if args.policies else None,
                curriculum=_document(args.curriculum) if args.curriculum else None,
            )
            print(f"Saved {summary.profile_id} revision {summary.revision}")
        elif args.command == "import-staff":
            _import_staff(store, args)
        elif args.command == "run":
            return _run(store, args)
        elif args.command == "timetables":
            app = TimetableApplication(store)
            revisions = app.state()["timetables"]
            print(json.dumps(revisions, indent=2, ensure_ascii=False))
    except (ProfileError, ValueError, TypeError, OSError) as error:
        print(f"Profile error: {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

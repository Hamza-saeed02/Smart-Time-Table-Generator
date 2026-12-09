"""Write a separate share copy with stable instructor pseudonyms."""

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.adapters.bahria import legacy_to_canonical
from backend.scheduler.schema import validate_canonical_dataset, validate_policies


def read_document(name):
    return json.loads((ROOT / "data" / name).read_text(encoding="utf-8"))


def share_documents(extended):
    source = "fall-2026.experimental.json" if extended else "fall-2026.real.json"
    files = legacy_to_canonical(read_document(source), read_document("scheduling-assumptions.json"))
    dataset = files["dataset"]
    for index, teacher in enumerate(sorted(dataset["teachers"], key=lambda row: row["id"]), 1):
        teacher["label"] = f"Instructor {index:02d}"
        teacher.pop("source_cells", None)
        teacher["identity"].pop("note", None)
    for group in dataset["groups"]:
        group.pop("source_cell", None)
    for row in dataset["baseline"]:
        row.pop("source_cell", None)
    for offering in dataset["offerings"]:
        offering.pop("source_row", None)
    dataset["provenance"] = {
        "source_classification": "REAL",
        "description": "Pseudonymized workbook-derived records with a labelled synthetic extension" if extended
        else "Pseudonymized workbook-derived records",
    }
    files["curriculum"] = {
        **read_document("curriculum/bscs-roadmap.official-2026.json"),
        "institution_id": dataset["institution"]["id"], "term_id": dataset["term"]["id"],
    }
    validate_canonical_dataset(dataset)
    validate_policies(files["policies"])
    return files


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="A new directory for the three importable JSON documents")
    parser.add_argument("--extended", action="store_true", help="Include the labelled synthetic scale experiment")
    args = parser.parse_args()
    documents = share_documents(args.extended)
    try:
        args.output.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        parser.error("Choose a new output directory.")
    for name, document in documents.items():
        path = args.output / f"{name}.json"
        path.write_text(json.dumps(document, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(path)


if __name__ == "__main__":
    main()

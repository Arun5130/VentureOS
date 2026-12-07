"""Enforce the P4 backend and scoring, allocation, and reorder coverage gates."""
from argparse import ArgumentParser
import json
from pathlib import Path


_BRANCH_FILES = ("procurement/scoring.py", "fairmatch/allocation.py", "intelligence/reorder.py")


def check(report: dict) -> bool:
    totals = report["totals"]
    line = totals["percent_statements_covered"]
    print(f"Backend line coverage: {line:.1f}% (target 70%)")
    success = line >= 70
    for path in _BRANCH_FILES:
        matches = [row["summary"] for file, row in report["files"].items() if Path(file).as_posix().endswith(path)]
        if len(matches) != 1 or not matches[0]["num_branches"]:
            print(f"{path}: branch measurement missing")
            success = False
            continue
        value = matches[0]["percent_branches_covered"]
        print(f"{path}: {value:.1f}% branch coverage (target 85%)")
        success = success and value >= 85
    return success


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    if not check(json.loads(args.report.read_text(encoding="utf-8"))):
        raise SystemExit(1)


if __name__ == "__main__":
    main()

"""Check the registered NFR-01 route groups against the Locust CSV."""
from argparse import ArgumentParser
from csv import DictReader
import json


_LIMITS = {"inventory read": 300, "ledger write": 600, "catalog search": 500}


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("stats")
    args = parser.parse_args()
    with open(args.stats, encoding="utf-8", newline="") as stream:
        rows = {row["Name"]: row for row in DictReader(stream)}
    results = {}
    for name, limit in _LIMITS.items():
        row = rows.get(name)
        if row is None:
            results[name] = {"passed": False, "reason": "missing route sample"}
            continue
        p95 = float(row["95%"])
        count, failures = int(row["Request Count"]), int(row["Failure Count"])
        results[name] = {"p95_ms": p95, "limit_ms": limit, "requests": count, "failures": failures,
                         "passed": count > 0 and failures == 0 and p95 <= limit}
    print(json.dumps(results, indent=2))
    if not all(row["passed"] for row in results.values()):
        raise SystemExit(1)


if __name__ == "__main__":
    main()

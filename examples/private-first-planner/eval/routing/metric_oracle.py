"""Versioned, evaluator-only oracle revision; no model calls or archived code execution."""

import argparse
import hashlib
import json
import os
import platform
from datetime import date
from decimal import Decimal
from pathlib import Path

import duckdb

DEFINITIONS = Path(__file__).with_name("metric-definitions")
QUERIES = {
    "L4-02": "return_rate.sql",
    "L4-03": "fast_churn_rate.sql",
    "P-04": "test_account_orders.sql",
}
METRICS = {
    "return_rate": "Merchandise units physically received in the UTC event month divided by units sold on non-cancelled orders placed in the same month; exclude test accounts on both sides. Use returns.received_at, not the original order month or refunds. A missing/zero sales denominator yields NULL; sales with no return events yields 0.",
    "fast_churn_rate": "Share of subscriptions cancelled strictly within 90 days of starting, grouped by UTC subscription start month; exclude test accounts. A month with starting subscriptions and no such cancellations yields 0; a month with no starting subscriptions yields NULL.",
    "orders_count": "Count of non-cancelled orders placed in the period, excluding test accounts by default and migrated copies. A test-accounts-only request replaces only the account filter; cancelled orders remain excluded, with case-insensitive status comparisons.",
}


def sha256(raw):
    return hashlib.sha256(raw).hexdigest()


def json_bytes(value):
    return (
        json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
    ).encode()


def period(case):
    bounds = case["expected"]["steps"][0]["period"]
    lower, upper = (date.fromisoformat(v) for v in bounds)
    if lower.day != 1 or upper.day != 1 or lower >= upper:
        raise ValueError("oracle_requires_full_calendar_months")
    return {"lower": lower.isoformat(), "upper": upper.isoformat()}


def compute(db, case):
    """Read the supplied fixture through reviewed reference SQL and bound date parameters."""
    query = (DEFINITIONS / QUERIES[case["id"]]).read_text(encoding="utf8")
    rows = db.execute(query, period(case)).fetchall()

    def cell(value):
        if isinstance(value, date):
            return value.isoformat()
        if isinstance(value, Decimal):
            return float(value)
        return value

    expected = {
        "match": "scalar" if case["id"] == "P-04" else "ordered",
        "rows": [[cell(v) for v in row] for row in rows],
    }
    if case["id"] != "P-04":
        expected.update(tolerance={"numeric": 0.01}, scales=[1, 0.01])
    return expected


def generate(database, cases_path, vocabulary_path, out):
    database, cases_path, vocabulary_path, out = map(
        Path, (database, cases_path, vocabulary_path, out)
    )
    original_cases, original_vocabulary = (
        cases_path.read_bytes(),
        vocabulary_path.read_bytes(),
    )
    cases, vocabulary = json.loads(original_cases), json.loads(original_vocabulary)
    selected = {c["id"]: c for c in cases["cases"] if c["id"] in QUERIES}
    if set(selected) != set(QUERIES):
        raise ValueError("missing_metric_revision_cases")
    for case in selected.values():
        period(case)
    metrics = {m["id"]: m for m in vocabulary["metrics"]}
    if not set(METRICS) <= set(metrics):
        raise ValueError("missing_metric_definitions")
    decisions = json.loads((DEFINITIONS / "decisions.json").read_text(encoding="utf8"))
    # Reference SQL runs only on a read-only connection, not the archived truth.py.
    database_hash = sha256(database.read_bytes())
    with duckdb.connect(str(database), read_only=True) as db:
        answers = {key: {"s1": compute(db, selected[key])} for key in QUERIES}
    if sha256(database.read_bytes()) != database_hash:
        raise ValueError("source_database_changed")
    for key in QUERIES:
        selected[key]["answers"] = answers[key]
        selected[key]["metric_definitions"] = decisions["version"]
    for key, definition in METRICS.items():
        metrics[key]["definition"] = definition
    # This is a three-case revision, not a silent replacement of the historical denominator.
    cases["cases"] = [selected[key] for key in QUERIES]
    cases["vocabulary"] = "vocabulary.json"
    revision = {
        "version": decisions["version"],
        "confirmed_on": decisions["confirmed_on"],
        "source": decisions["confirmation_source"],
        "case_ids": list(QUERIES),
    }
    cases["metric_revision"] = revision
    filters = {f["id"]: f["values"] for f in vocabulary["filters"]}
    if "only" not in filters.get("test_accounts", []):
        raise ValueError("missing_test_account_filter")
    bindings = {
        "bindings": [
            {
                "filter": "test_accounts",
                "value": "only",
                "constraint": "Only test accounts; continue excluding cancelled orders and migrated copies.",
                "overrides": {"default": "exclude-test-accounts", "mode": "invert"},
                "predicate": {"column": "customers.is_test", "equals": True},
            }
        ]
    }
    sources = {
        p.name: sha256(p.read_bytes())
        for p in sorted(DEFINITIONS.iterdir())
        if p.is_file()
    }
    manifest = {
        "version": "worker-metric-oracle-run/2",
        "revision": revision,
        "inputs": {
            "database": database_hash,
            "cases": sha256(original_cases),
            "vocabulary": sha256(original_vocabulary),
        },
        "sources": {
            **sources,
            "metric_oracle.py": sha256(Path(__file__).read_bytes()),
            "execute.mjs": sha256(Path(__file__).with_name("execute.mjs").read_bytes()),
        },
        "duckdb": duckdb.__version__,
        "python": platform.python_version(),
        "model_calls": 0,
        "undefined": decisions["undefined_cases"],
    }
    out.mkdir(mode=0o700)  # Existing/partial outputs are never overwritten.
    (out / "baseline").mkdir(mode=0o700)

    def write(path, raw):
        descriptor = os.open(out / path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as target:
            target.write(raw)

    write("baseline/cases.json", original_cases)
    write("baseline/vocabulary.json", original_vocabulary)
    for name, value in (
        ("cases.json", cases),
        ("vocabulary.json", vocabulary),
        (
            "truth.json",
            {
                "revision": revision,
                "answers": answers,
                "undefined": decisions["undefined_cases"],
            },
        ),
        ("filter-bindings.json", bindings),
        ("manifest.json", manifest),
    ):
        write(name, json_bytes(value))
    write("approved-definitions.md", (DEFINITIONS / "rules.md").read_bytes())
    return manifest


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for argument in ("database", "cases", "vocabulary", "new_output"):
        parser.add_argument(argument, type=Path)
    args = parser.parse_args()
    print(
        json.dumps(
            generate(args.database, args.cases, args.vocabulary, args.new_output)
        )
    )

"""Run every NL→SQL pair in knowledge/sql/ through the Wren semantic layer.

Fails (exit code 1) if any example does not plan or execute, or returns no
rows. Run from the project root after `python seed/build_db.py` and
`wren context build`:

    python seed/check_examples.py
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def load_pairs() -> list[tuple[str, str, str]]:
    pairs = []
    for path in sorted((ROOT / "knowledge" / "sql").glob("*.md")):
        text = path.read_text(encoding="utf-8")
        _, front, _ = text.split("---", 2)
        meta = yaml.safe_load(front)
        pairs.append((path.stem, meta["nl"], meta["sql"]))
    return pairs


def main() -> int:
    db_dir = ROOT / "data"
    if not (db_dir / "saudi_retail.duckdb").exists():
        print("data/saudi_retail.duckdb not found — run seed/build_db.py first")
        return 1
    conn = {"datasource": "duckdb", "url": str(db_dir), "format": "duckdb"}
    failures = 0
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
        json.dump(conn, fh)
        conn_file = fh.name
    for slug, nl, sql in load_pairs():
        proc = subprocess.run(
            ["wren", "--connection-file", conn_file, "--sql", sql, "-o", "json", "-q"],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
        )
        rows = None
        if proc.returncode == 0:
            # `wren -o json` prints one JSON object per result row.
            try:
                rows = [
                    json.loads(line)
                    for line in proc.stdout.splitlines()
                    if line.strip().startswith("{")
                ]
            except json.JSONDecodeError:
                rows = None
        ok = bool(rows)
        failures += not ok
        print(f"{'PASS' if ok else 'FAIL'}  {slug}  —  {nl}")
        if not ok:
            print((proc.stderr or proc.stdout).strip()[-800:])
    print(f"\n{len(load_pairs()) - failures} passed, {failures} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

"""Deterministic reference-SQL tests; selected by the worker-service CI Python gate."""

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

import duckdb

MODULE = Path(__file__).resolve().parents[1] / "routing/metric_oracle.py"
spec = importlib.util.spec_from_file_location("metric_oracle", MODULE)
oracle = importlib.util.module_from_spec(spec)
spec.loader.exec_module(oracle)
SCHEMA = """
CREATE TABLE customers(id INTEGER, is_test BOOLEAN);
CREATE TABLE orders(id INTEGER, customer_id INTEGER, status VARCHAR, placed_at TIMESTAMP, legacy_ord_id INTEGER);
CREATE TABLE order_items(id INTEGER, order_id INTEGER, quantity INTEGER);
CREATE TABLE returns(rma_id INTEGER, order_item_id INTEGER, qty_returned INTEGER, received_at TIMESTAMP);
CREATE TABLE subscriptions(id INTEGER, customer_id INTEGER, started_at TIMESTAMP, canceled_at TIMESTAMP);
INSERT INTO customers VALUES (1,FALSE),(2,TRUE);
"""


def case(case_id, lower="2025-01-01", upper="2025-05-01"):
    return {"id": case_id, "expected": {"steps": [{"period": [lower, upper]}]}}


class MetricOracleTests(unittest.TestCase):
    def setUp(self):
        self.db = duckdb.connect()
        self.db.execute(SCHEMA)

    def tearDown(self):
        self.db.close()

    def test_returns_use_receipt_month_and_do_not_multiply_sales_rows(self):
        self.db.execute("""
        INSERT INTO orders VALUES
          (1,1,'paid','2024-12-01',NULL),(2,1,'paid','2025-01-01',NULL),
          (3,1,'PAID','2025-02-01',NULL),(4,1,'paid','2025-04-01',NULL),
          (5,1,'cancelled','2025-02-01',NULL),(6,2,'paid','2025-02-01',NULL);
        INSERT INTO order_items VALUES (1,1,100),(2,2,100),(3,3,50),(4,4,10),(5,5,1000),(6,6,1000);
        INSERT INTO returns VALUES
          (1,1,5,'2025-02-02'),(2,2,20,'2025-02-03'),(3,2,3,'2025-03-01'),
          (4,6,1000,'2025-02-03'),(5,4,NULL,'2025-04-02'),(6,4,1,'2025-04-03');
        CREATE TABLE refunds(amount INTEGER, refunded_at TIMESTAMP);
        INSERT INTO refunds VALUES (99999,'2025-02-01');
        """)
        self.assertEqual(
            oracle.compute(self.db, case("L4-02"))["rows"],
            [
                ["2025-01-01", 0.0],
                ["2025-02-01", 50.0],
                ["2025-03-01", None],
                ["2025-04-01", None],
            ],
        )

    def test_empty_or_zero_sales_denominators_stay_null(self):
        self.db.execute("""
        INSERT INTO orders VALUES (1,1,'paid','2025-02-01',NULL);
        INSERT INTO order_items VALUES (1,1,0);
        INSERT INTO returns VALUES (1,1,5,'2025-02-02');
        """)
        self.assertEqual(
            oracle.compute(self.db, case("L4-02"))["rows"],
            [
                ["2025-01-01", None],
                ["2025-02-01", None],
                ["2025-03-01", None],
                ["2025-04-01", None],
            ],
        )

    def test_churn_distinguishes_empty_cohort_from_zero_events(self):
        self.db.execute("""
        INSERT INTO subscriptions VALUES
          (1,1,'2025-01-01','2025-01-15'),(2,1,'2025-01-02',NULL),
          (3,1,'2025-02-01',NULL),(4,2,'2025-02-01','2025-02-02'),
          (5,1,'2025-04-01','2025-04-01'::TIMESTAMP + INTERVAL 90 DAY);
        """)
        self.assertEqual(
            oracle.compute(self.db, case("L4-03"))["rows"],
            [
                ["2025-01-01", 50.0],
                ["2025-02-01", 0.0],
                ["2025-03-01", None],
                ["2025-04-01", 0.0],
            ],
        )

    def test_test_accounts_override_only_the_account_filter(self):
        self.db.execute("""
        INSERT INTO orders VALUES
          (1,2,'PAID','2025-01-01',NULL),(2,2,'pending','2025-01-01',NULL),
          (3,2,'CANCELLED','2025-01-01',NULL),(4,2,'delivered','2025-01-01',9),
          (5,1,'paid','2025-01-01',NULL),(6,2,'paid','2025-05-01',NULL);
        """)
        self.assertEqual(oracle.compute(self.db, case("P-04"))["rows"], [[2]])

    def test_half_open_event_bounds(self):
        self.db.execute("""
        INSERT INTO orders VALUES (1,1,'paid','2025-01-01',NULL);
        INSERT INTO order_items VALUES (1,1,100);
        INSERT INTO returns VALUES (1,1,10,'2025-01-01'),(2,1,99,'2025-05-01');
        """)
        self.assertEqual(
            oracle.compute(self.db, case("L4-02"))["rows"][0], ["2025-01-01", 10.0]
        )

    def test_oracle_revision_is_read_only_exclusive_and_preserves_the_full_baseline(
        self,
    ):
        with tempfile.TemporaryDirectory(prefix="metric-oracle-test-") as root:
            root = Path(root)
            database = root / "fixture.duckdb"
            with duckdb.connect(str(database)) as db:
                db.execute(SCHEMA)
            cases = {
                "as_of": "2026-01-01",
                "cases": [case(key) for key in oracle.QUERIES] + [{"id": "L4-04"}],
            }
            for item in cases["cases"][:3]:
                item["answers"] = {"s1": {"rows": [[999]]}}
            vocabulary = {
                "metrics": [{"id": key, "definition": "old"} for key in oracle.METRICS],
                "filters": [{"id": "test_accounts", "values": ["only", "include"]}],
            }
            cases_path, vocabulary_path = root / "cases.json", root / "vocabulary.json"
            cases_path.write_text(json.dumps(cases), encoding="utf8")
            vocabulary_path.write_text(json.dumps(vocabulary), encoding="utf8")
            old_cases, old_vocabulary = (
                cases_path.read_bytes(),
                vocabulary_path.read_bytes(),
            )
            before = oracle.sha256(database.read_bytes())
            out = root / "revision"
            manifest = oracle.generate(database, cases_path, vocabulary_path, out)
            self.assertEqual(before, oracle.sha256(database.read_bytes()))
            self.assertEqual((out / "baseline/cases.json").read_bytes(), old_cases)
            self.assertEqual(
                (out / "baseline/vocabulary.json").read_bytes(), old_vocabulary
            )
            self.assertEqual(cases_path.read_bytes(), old_cases)
            revised = json.loads((out / "cases.json").read_text())
            self.assertEqual([c["id"] for c in revised["cases"]], list(oracle.QUERIES))
            self.assertEqual(revised["cases"][0]["answers"]["s1"]["rows"][0][1], None)
            self.assertEqual(manifest["model_calls"], 0)
            self.assertEqual(set(manifest["undefined"]), {"L4-04", "L4-06"})
            self.assertEqual(manifest["inputs"]["cases"], oracle.sha256(old_cases))
            self.assertEqual((out / "truth.json").stat().st_mode & 0o777, 0o600)
            bindings = json.loads((out / "filter-bindings.json").read_text())[
                "bindings"
            ]
            self.assertEqual(
                bindings[0]["overrides"],
                {"default": "exclude-test-accounts", "mode": "invert"},
            )
            with self.assertRaises(FileExistsError):
                oracle.generate(database, cases_path, vocabulary_path, out)

    def test_partial_or_invalid_calendar_periods_are_not_invented(self):
        for lower, upper in [
            ("2025-01-02", "2025-05-01"),
            ("2025-01-01", "2024-01-01"),
            ("2025-02-30", "2025-05-01"),
            ("2025-01-01'; DROP TABLE orders;--", "2025-05-01"),
        ]:
            with self.subTest(lower=lower), self.assertRaises(ValueError):
                oracle.compute(self.db, case("L4-02", lower, upper))


if __name__ == "__main__":
    unittest.main()

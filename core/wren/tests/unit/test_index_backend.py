"""O6 — pluggable recall backend; grep works without the `memory` extra.

Runs in the unit job. The grep backend is dependency-free; CLI tests force
WREN_MEMORY_BACKEND=grep so they exercise the no-extra path even when the
extra happens to be installed locally.
"""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from wren.cli import app
from wren.memory.index_backend import GrepIndex, get_index, resolve_backend
from wren.memory.markdown import write_query_markdown

runner = CliRunner()


# ── GrepIndex (dependency-free) ────────────────────────────────────────────


def _seed(tmp_path):
    write_query_markdown(
        tmp_path, "Total revenue by month", "SELECT month, SUM(amount) FROM orders"
    )
    write_query_markdown(
        tmp_path, "Number of customers", "SELECT COUNT(*) FROM customers"
    )


def test_grep_search_token_overlap(tmp_path):
    _seed(tmp_path)
    hits = GrepIndex(tmp_path).search("monthly revenue", limit=3)
    assert hits
    assert hits[0]["nl_query"] == "Total revenue by month"
    assert hits[0]["path"] == "knowledge/sql/total-revenue-by-month.md"


def test_grep_search_no_match(tmp_path):
    _seed(tmp_path)
    assert GrepIndex(tmp_path).search("xyzzy unrelated", limit=3) == []


def test_grep_search_datasource_filter(tmp_path):
    write_query_markdown(tmp_path, "Revenue pg", "SELECT 1", datasource="postgres")
    write_query_markdown(tmp_path, "Revenue bq", "SELECT 2", datasource="bigquery")
    hits = GrepIndex(tmp_path).search("revenue", limit=5, datasource="postgres")
    assert [h["nl_query"] for h in hits] == ["Revenue pg"]


def test_grep_rebuild_and_status_and_reset(tmp_path):
    _seed(tmp_path)
    idx = GrepIndex(tmp_path)
    assert idx.rebuild()["pairs"] == 2
    assert idx.status() == {"backend": "grep", "pairs": 2}
    idx.reset()  # no-op, must not raise
    assert idx.status()["pairs"] == 2


@pytest.mark.parametrize(
    ("stored", "query"),
    [
        pytest.param(
            "كم صافي مبيعات فروع الرياض في رمضان؟",
            "صافي المبيعات في الرياض",
            id="arabic",
        ),
        pytest.param(
            "إجمالي المبيعات الشهرية", "المَبِيعَات حسب الفرع", id="arabic-harakat"
        ),
        pytest.param(
            "إجمالي المبيعات الشهرية", "المبيـــعات حسب الفرع", id="arabic-tatweel"
        ),
        pytest.param("Выручка по месяцам", "выручка за год", id="russian"),
        pytest.param("Ventes en été", "Clients cet été", id="french"),
        pytest.param(
            "Ventes en été", "Clients cet e\u0301te\u0301", id="decomposed-accent"
        ),
        pytest.param("कुल बिक्री प्रति माह", "इस साल की बिक्री", id="hindi"),
        pytest.param("每月销售额是多少", "今年的销售额", id="chinese"),
        pytest.param("ยอดขายรายเดือน", "สรุปยอดขาย", id="thai"),
        pytest.param("월별 매출은 얼마인가요", "올해 매출을 보여줘", id="korean"),
    ],
)
def test_grep_search_non_english(tmp_path, stored, query):
    write_query_markdown(tmp_path, "Number of customers", "SELECT 1")
    write_query_markdown(tmp_path, stored, "SELECT 2")
    hits = GrepIndex(tmp_path).search(query, limit=3)
    assert [h["nl_query"] for h in hits] == [stored]


def test_grep_search_accented_word_is_not_split(tmp_path):
    # "Köln" used to be indexed as "ln", which also matched the SQL function.
    write_query_markdown(tmp_path, "Growth rate", "SELECT LN(x) FROM t")
    assert GrepIndex(tmp_path).search("Köln", limit=3) == []


@pytest.mark.parametrize("query", ["2025年的订单", "DAU는 얼마", "الـVIP"])
def test_grep_search_latin_next_to_another_script(tmp_path, query):
    write_query_markdown(tmp_path, "DAU of VIP customers in 2025", "SELECT 1")
    assert len(GrepIndex(tmp_path).search(query, limit=3)) == 1


def test_grep_search_english_scores_are_unchanged(tmp_path):
    _seed(tmp_path)
    write_query_markdown(
        tmp_path, "Top 5 customers' revenue", "SELECT c_name FROM order_items"
    )
    hits = GrepIndex(tmp_path).search("top 5 customers by order revenue", limit=3)
    assert [(h["nl_query"], h["score"]) for h in hits] == [
        ("Top 5 customers' revenue", 4),
        ("Total revenue by month", 2),
        ("Number of customers", 1),
    ]


def test_resolve_backend_env_override():
    from wren.memory.index_backend import _extra_available  # noqa: PLC0415

    assert resolve_backend("grep") == "grep"
    # explicit lancedb is honored only when its extra is importable, else grep
    assert resolve_backend("lancedb") == ("lancedb" if _extra_available() else "grep")
    # unrecognized values fall back to auto-detection
    assert resolve_backend("bogus") in {"grep", "lancedb"}


def test_get_index_normalizes_explicit_backend(tmp_path):
    # explicit backend is stripped/lowercased before selection
    assert isinstance(get_index(tmp_path, "x", backend=" GREP "), GrepIndex)


# ── CLI commands over the grep backend (no extra needed) ───────────────────


def test_cli_recall_grep_without_semantic(tmp_path, monkeypatch):
    monkeypatch.setenv("WREN_PROJECT_HOME", str(tmp_path))
    monkeypatch.setenv("WREN_MEMORY_BACKEND", "grep")
    _seed(tmp_path)
    result = runner.invoke(
        app, ["memory", "recall", "-q", "revenue by month", "-o", "json"]
    )
    assert result.exit_code == 0, result.output
    assert "Total revenue by month" in result.output
    assert "knowledge/sql/total-revenue-by-month.md" in result.output


def test_cli_recall_grep_arabic(tmp_path, monkeypatch):
    monkeypatch.setenv("WREN_PROJECT_HOME", str(tmp_path))
    monkeypatch.setenv("WREN_MEMORY_BACKEND", "grep")
    _seed(tmp_path)
    write_query_markdown(tmp_path, "كم صافي مبيعات فروع الرياض؟", "SELECT 1")
    result = runner.invoke(
        app, ["memory", "recall", "-q", "صافي المبيعات في الرياض", "-o", "json"]
    )
    assert result.exit_code == 0, result.output
    rows = json.loads(result.output)
    assert [r["nl_query"] for r in rows] == ["كم صافي مبيعات فروع الرياض؟"]


def test_cli_index_grep_is_noop(tmp_path, monkeypatch):
    monkeypatch.setenv("WREN_PROJECT_HOME", str(tmp_path))
    monkeypatch.setenv("WREN_MEMORY_BACKEND", "grep")
    _seed(tmp_path)
    result = runner.invoke(app, ["memory", "index"])
    assert result.exit_code == 0, result.output
    assert "grep backend" in result.output
    assert "2 pair(s)" in result.output


def test_cli_status_names_the_embedding_backend(tmp_path, monkeypatch):
    # The rendering, not the resolution: a store carrying an onnx install has
    # to say so, otherwise the only signal that torch was avoided is a
    # directory listing.
    class _FakeIndex:
        def status(self):
            return {
                "backend": "lancedb",
                "embedding_backend": "onnx",
                "model": "paraphrase-multilingual-MiniLM-L12-v2",
                "tables": {"schema_items": 11},
            }

    monkeypatch.setenv("WREN_PROJECT_HOME", str(tmp_path))
    monkeypatch.setattr(
        "wren.memory.index_backend.get_index", lambda *a, **k: _FakeIndex()
    )

    result = runner.invoke(app, ["memory", "status"])
    assert result.exit_code == 0, result.output
    assert "Backend: lancedb" in result.output
    assert "embeddings: onnx (paraphrase-multilingual-MiniLM-L12-v2)" in result.output


def test_cli_status_omits_embeddings_for_grep(tmp_path, monkeypatch):
    # The grep backend embeds nothing, so naming a backend there would be a
    # claim about a model that was never loaded.
    monkeypatch.setenv("WREN_PROJECT_HOME", str(tmp_path))
    monkeypatch.setenv("WREN_MEMORY_BACKEND", "grep")
    _seed(tmp_path)

    result = runner.invoke(app, ["memory", "status"])
    assert result.exit_code == 0, result.output
    assert "embeddings:" not in result.output


def test_cli_status_and_reset_and_check_grep(tmp_path, monkeypatch):
    monkeypatch.setenv("WREN_PROJECT_HOME", str(tmp_path))
    monkeypatch.setenv("WREN_MEMORY_BACKEND", "grep")
    _seed(tmp_path)

    status = runner.invoke(app, ["memory", "status"])
    assert status.exit_code == 0, status.output
    assert "Backend: grep" in status.output

    reset = runner.invoke(app, ["memory", "reset", "--force"])
    assert reset.exit_code == 0, reset.output
    assert "no derived index" in reset.output

    check = runner.invoke(app, ["memory", "check"])
    assert check.exit_code == 0, check.output
    assert "always in sync" in check.output

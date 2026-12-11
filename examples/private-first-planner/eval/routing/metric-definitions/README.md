# Confirmed metric oracle revision

This is the three-case revision for the [metric-definition investigation](https://app.notion.com/p/canner/Worker-42892976d0bf8117ac32dafa8a130e95),
based on the user's explicit decisions on 2026-12-11. Exact decisions, source and
archive hashes are in `decisions.json`; the authored metric rules are in `rules.md`.

| Topic | Confirmed definition | Cases |
| --- | --- | --- |
| Return rate | Return **receipt** month divided by the same month's non-cancelled sold units; test accounts excluded | L4-02 |
| Test-account orders | Change the account filter only; still exclude cancelled orders and migrated copies | P-04 |
| Missing versus zero | Missing denominator/cohort is NULL; observed population with zero events is 0 | L4-02, L4-03 |

The archived L4-02/P-04 oracle already used the confirmed definitions. Read-only
recomputation on the supplied Driftwood DB reproduces all 12 L4-02 and L4-03
rows and P-04's **310** orders unchanged. The alternative **338** includes
cancelled orders and is not the approved answer. Synthetic tests supply the empty
months absent from the archive so NULL/0 behavior is actually exercised.

The previous table scorer rejected correct NULL results even when the oracle
explicitly expected NULL. `scoreAnswer` now matches only explicit NULL to NULL;
zero, a missing cell, the string `"NULL"`, numeric tolerance and ratio scaling
cannot substitute for it. Scalar, ordered and set shapes retain their existing
positional and width requirements.

## Regenerate a separate oracle

Use the existing Wren Python environment, which supplies DuckDB. From
`examples/private-first-planner`:

```sh
/absolute/path/to/venv/bin/python eval/routing/metric_oracle.py \
  /absolute/path/to/driftwood.duckdb \
  /absolute/path/to/original-cases.json \
  /absolute/path/to/original-vocabulary.json \
  /absolute/path/to/new-revision

node eval/routing/run.mjs validate \
  /absolute/path/to/new-revision/cases.json \
  /absolute/path/to/new-revision/vocabulary.json
```

The input JSON files are the retained archive's `source/cases.json` and
`source/vocabulary.json`. The generator does **not** execute the archived
`truth.py` or worker runtime. It opens the DB read-only and executes only the
reviewed SQL files beside this README, with bound half-open UTC month dates.
Partial/invalid calendar periods are refused. The queries are evaluator reference
SQL, not evidence that a worker SQL shape passes authorization/default gates.

The new output contains:

- Byte-for-byte original cases/vocabulary under `baseline/`.
- A separate `cases.json` containing only L4-02, L4-03 and P-04, revised
  vocabulary, and `truth.json`. Historical full-suite scores are not overwritten
  or combined with this three-case denominator.
- `approved-definitions.md` for project authors to incorporate into their
  matching project knowledge context. Existing project policy is not rewritten.
- A supplemental `filter-bindings.json` for `test_accounts=only`, inverting only
  `exclude-test-accounts`, never the cancellation rule. It does not grant an
  override permission or replace bindings for unrelated filters.
- A manifest with input DB/case/vocabulary hashes, definition/SQL/generator/scorer
  fingerprints, Python/DuckDB versions, confirmation source and unresolved cases.

Existing or partial output directories are refused. Input/archive files and the
source database remain unchanged. Outputs are local/private: directory mode
0700, file mode 0600. A live worker replay still needs a project with the confirmed
definitions, an authorized adapter and a separately recorded context/runtime;
no model is called by this command and no model score improvement is claimed.

The reference queries preserve prior treatment of migrated line items, test
accounts, case-insensitive statuses and the strict `< 90 days` cancellation
boundary. They do not choose new FX, money-allocation or identity rules.
Undefined or zero ratios remain NULL. Unknown quantities remain NULL rather
than disappearing into a sum or being replaced with zero.

## Validation and remaining definitions

```sh
python eval/test/metric_oracle_test.py -v
node --test eval/test/routing-execute.test.mjs
```

The Python SQL/artifact tests run in the worker-service CI job through
`collaboration/check.mjs python`; the JavaScript scorer tests run in the offline
CI gate. Tests exercise real DuckDB queries, cross-month returns, empty cohorts,
zero events, cancelled/migrated/test orders, exclusive upper bounds and source
preservation. No source-text assertions stand in for execution.

**L4-04** still needs an order-level payment/refund allocation rule for product
categories. **L4-06** still needs an agreed legacy-to-new cohort and treatment of
migrated copies and incomplete customer identity links. They remain explicitly
undefined and outside this revision's answer denominator. L4-01's dependent
member replay is also not added by this revision. No whole Notion task is marked
complete merely because these three definitions have been confirmed.

// An experimental, advisory projection. It never grants delivery or alters SQL.
const hints = {
  "exclude-test-accounts":
    "Exclude test accounts through the authorized customer relationship; preserve metric, dates and grouping.",
  "usd-transaction-fx":
    "Use the latest on-or-before transaction-date rate per currency, a single match, and preserve USD rows. Do not default missing foreign rates to 1.",
  "legacy-calendar-utc":
    "Convert legacy America/Los_Angeles timestamps to UTC before calendar operations.",
  "customer-identity-union":
    "Deduplicate the combined identity set globally using the declared identity definition.",
  "migration-order-dedup":
    "Exclude migration copies on one side of the combined order count, following project conventions.",
};
export function buildRuleFeedback({
  question,
  response,
  evidence,
  outputContract,
  shadow,
}) {
  const rules = [];
  function add(id, status, support, repair_hint = null, applicable = true) {
    rules.push({
      id,
      applicable,
      status,
      support,
      repair_hint: status === "violated" ? repair_hint : null,
    });
  }
  const checks = shadow?.checks ?? {};
  for (const [id, hint] of Object.entries(hints)) {
    const c = checks[id];
    const status =
      c?.applicable === false
        ? "not_checked"
        : [
              "satisfied",
              "satisfied_by_definition",
              "satisfied_by_caller_scope",
            ].includes(c?.result)
          ? "passed"
          : c?.result === "violated"
            ? "violated"
            : "not_checked";
    add(
      id,
      status,
      c
        ? {
            verifier: "private_ast_declared_rules",
            result: c.result,
            codes: (shadow.violations ?? []).filter(
              (v) => v === id || v.startsWith(id + ":"),
            ),
          }
        : { reason: shadow?.reason ?? "no_bound_sql_verdict" },
      hint,
      c?.applicable ?? null,
    );
  }
  const table = response.result;
  const width = table.columns.length,
    rows = table.rows.length;
  add(
    "frozen_output_column_count",
    width === outputContract.length ? "passed" : "violated",
    {
      expected: outputContract.length,
      actual: width,
      scope: "width_only_not_meaning",
    },
    "Return only the frozen requested output columns; preserve all analytical semantics.",
  );
  if (/\bjust the quarter label\b/i.test(question)) {
    add(
      "original_question_label_only",
      width === 1 && rows === 1 ? "passed" : "violated",
      {
        expected_columns: 1,
        expected_rows: 1,
        actual_columns: width,
        actual_rows: rows,
      },
      "Return one winning quarter label only, without a count or other quarters.",
    );
  }
  const top = question.match(
    /\b(?:top\s+(\d+)|(three)\s+(?:products|categories))\b/i,
  );
  if (top) {
    const k = top[1] ? Number(top[1]) : 3;
    add(
      "requested_top_k_row_cap",
      rows <= k ? "passed" : "violated",
      {
        maximum_rows: k,
        actual_rows: rows,
        scope: "row_cap_only_not_ranking_or_completeness",
      },
      "Return at most the requested top-K entities in the requested ranking order.",
    );
    add("ranking_measure_and_order", "not_checked", {
      reason: "row_count_does_not_verify_ranking",
    });
  }
  if (/\bMRR\b/i.test(question))
    add("average_month_end_totals", "not_checked", {
      reason: "no_independent_aggregation_semantics_verifier",
    });
  if (/\bFacebook\b/i.test(question))
    add("canonical_marketing_channel", "not_checked", {
      reason: "no_independent_channel_predicate_verifier",
    });
  if (/\bphysically returned\b/i.test(question))
    add("return_disposition_grouping", "not_checked", {
      reason:
        "question_does_not_explicitly_resolve_total_vs_per_disposition; do_not_infer_from_benchmark",
    });
  if (/\b(?:20\d\d|fiscal|quarter)\b/i.test(question))
    add("original_requested_period_and_grouping", "not_checked", {
      reason: "no_complete_original_question_period_and_grouping_verifier",
      service_period_available: !!evidence?.applied_period,
    });
  return {
    version: "advisory-rule-feedback/1",
    result_ref: response.result_ref,
    evidence_ref: response.evidence_ref,
    mode: "shadow_feedback_only",
    rules,
    interpretation:
      "Passed applies only to the named check and scope, not overall answer correctness. Not_checked means unknown, not incorrect. Non-applicable rules need no repair. An absent warning is not proof of business-rule compliance. Repair hints identify known violations; preserve the original metric, period, filters, grouping and frozen outputs. Do not repeat a query merely to remove unknown flags or rename columns. No new enforcement or automatic selection is performed.",
  };
}

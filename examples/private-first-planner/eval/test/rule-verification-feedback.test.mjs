import test from "node:test";
import assert from "node:assert/strict";
import { buildRuleFeedback } from "../rule-verification-feedback.mjs";
import { runPlannerCase } from "../cloud-model-planner.mjs";
const response = (width = 1, rows = 1) => ({
  result_ref: "r",
  evidence_ref: "e",
  result: {
    kind: "table",
    columns: Array.from({ length: width }, (_, i) => ({ key: "c" + i })),
    rows: Array.from({ length: rows }, () => ({})),
  },
});
const feedback = (args = {}) =>
  buildRuleFeedback({
    question: "How much in USD?",
    response: response(),
    evidence: { checks_summary: "all_satisfied" },
    outputContract: ["value"],
    ...args,
  });
test("summary-only clean evidence never grants unverified business rules", () => {
  const r = feedback();
  assert.equal(
    r.rules.find((x) => x.id === "usd-transaction-fx").status,
    "not_checked",
  );
});
test("per-rule verdicts remain scoped, failed rules have repair hints, non-applicable is distinct", () => {
  const r = feedback({
    shadow: {
      checks: {
        "usd-transaction-fx": { applicable: true, result: "violated" },
        "exclude-test-accounts": { applicable: true, result: "satisfied" },
        "legacy-calendar-utc": { applicable: false, result: "not_applicable" },
      },
      violations: ["usd-transaction-fx:base_currency_dropped"],
    },
  });
  assert.equal(r.rules[0].status, "passed");
  assert.equal(r.rules[1].status, "violated");
  assert.match(r.rules[1].repair_hint, /preserve USD/);
  assert.deepEqual(r.rules[1].support.codes, [
    "usd-transaction-fx:base_currency_dropped",
  ]);
  assert.equal(r.rules[2].applicable, false);
  assert.equal(r.rules[2].repair_hint, null);
});
test("original label-only requirement can fail despite planner width contract passing", () => {
  const r = feedback({
    question: "Which fiscal quarter? Answer with just the quarter label.",
    response: response(2, 4),
    outputContract: ["quarter", "count"],
  });
  assert.equal(
    r.rules.find((x) => x.id === "frozen_output_column_count").status,
    "passed",
  );
  assert.equal(
    r.rules.find((x) => x.id === "original_question_label_only").status,
    "violated",
  );
});
test("top K checks only row cap, not whether fewer rows or ordering are correct", () => {
  for (const [count, status] of [
    [34, "violated"],
    [3, "passed"],
    [1, "passed"],
  ]) {
    const r = feedback({
      question: "What were the top 3 categories?",
      response: response(2, count),
      outputContract: ["category", "units"],
    });
    assert.equal(
      r.rules.find((x) => x.id === "requested_top_k_row_cap").status,
      status,
    );
    assert.equal(
      r.rules.find((x) => x.id === "ranking_measure_and_order").status,
      "not_checked",
    );
  }
});
test("ambiguous disposition wording does not obtain grouping from benchmark", () => {
  const r = feedback({
    question:
      "How many units physically returned were restocked, damaged, or disposed?",
  });
  assert.equal(
    r.rules.find((x) => x.id === "return_disposition_grouping").status,
    "not_checked",
  );
});
test("real loop exposes advisory feedback without changing eligibility or worker request", async () => {
  let revision = 0,
    seen;
  const t = response().result;
  const port = {
    async call(name, args) {
      if (name === "capabilities")
        return { capabilities: [], metadata_documents: [] };
      if (name === "open_session") return { session_id: "s", revision: 0 };
      if (name === "close_session") return { status: "closed" };
      if (name === "ask_data") {
        assert.equal(args.request.question, "Original delegation");
        return { ...response(), status: "completed", revision: ++revision };
      }
      if (name === "get_evidence")
        return { result: t, evidence: { checks: {} } };
      throw Error(name);
    },
  };
  let turn = 0;
  const planner = {
    async decide({ input }) {
      if (turn++) seen = JSON.parse(input.at(-1).output);
      const call =
        turn === 1
          ? {
              name: "delegate_data",
              args: {
                request: "Original delegation",
                output_columns: ["value"],
              },
              call_id: "c1",
            }
          : {
              name: "finish_result",
              args: { result_ref: "r", assessment: "choose" },
              call_id: "c2",
            };
      return {
        call,
        output: [
          {
            type: "function_call",
            name: call.name,
            call_id: call.call_id,
            arguments: JSON.stringify(call.args),
          },
        ],
      };
    },
  };
  const r = await runPlannerCase({
    port,
    planner,
    question: "Original question",
    feedbackProvider: async () => ({
      rules: [{ id: "x", status: "violated" }],
    }),
  });
  assert.equal(r.status, "completed");
  assert.equal(r.worker_requests, 1);
  assert.equal(seen.rule_verification.rules[0].status, "violated");
  assert.deepEqual(r.selected.response.result, t);
});

import { privateRuleFeedback } from "../private-rule-feedback.mjs";
test("only matching private SQL contributes to feedback, and conflicting verdicts stay unknown", async () => {
  const candidate = {
    question: "Revenue",
    response: response(),
    requestId: "a",
    outputContract: ["value"],
  };
  const events = [
    { event: "private_sql_attempt", request_id: "b" },
    { event: "private_sql", sql: "other", result: candidate.response.result },
    { event: "private_sql_attempt", request_id: "a" },
    { event: "private_sql", sql: "wrong", result: response(2).result },
  ];
  const seen = [];
  const provider = privateRuleFeedback({
    readEvents: async () => events,
    verify: async (sql) => {
      seen.push(sql);
      return sql.map((_, i) => ({
        checks: {
          "exclude-test-accounts": {
            applicable: true,
            result: i ? "violated" : "satisfied",
          },
        },
      }));
    },
  });
  assert.equal((await provider(candidate)).rules[0].status, "not_checked");
  assert.equal(seen.length, 0);
  events.push({
    event: "private_sql",
    sql: "private query",
    result: candidate.response.result,
  });
  const result = await provider(candidate);
  assert.equal(result.rules[0].status, "passed");
  assert.deepEqual(seen, [["private query"]]);
  assert.ok(!JSON.stringify(result).includes("private query"));
  events.push({
    event: "private_sql",
    sql: "different query",
    result: candidate.response.result,
  });
  assert.equal((await provider(candidate)).rules[0].status, "not_checked");
});

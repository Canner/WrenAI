import test from "node:test";
import assert from "node:assert/strict";
import {
  checkPlannerRetry,
  retryPlannerTools,
  retryTool,
} from "../planner-retry-policy.mjs";
import { runPlannerCase, plannerTools } from "../cloud-model-planner.mjs";
import { NemotronPlannerTransport } from "../nemotron-planner.mjs";

const question =
  "How many merchandise returns resulted in the items being restocked?";
const table = (width = 1, rows = 1) => ({
  kind: "table",
  timezone: "UTC",
  columns: Array.from({ length: width }, (_, i) => ({ key: "c" + i })),
  rows: Array.from({ length: rows }, () =>
    Object.fromEntries(
      Array.from({ length: width }, (_, i) => ["c" + i, 10 + i]),
    ),
  ),
});
const candidate = (width = 1, rows = 1) => ({
  response: {
    status: "completed",
    result_ref: "r1",
    evidence_ref: "e1",
    result: table(width, rows),
  },
  evidence: {
    checks_summary: "none_applicable",
    checks: {},
    unverified: ["date_window_unverified"],
  },
  shape_check: {
    pass: width === 1,
    expected_columns: ["count"],
    actual_column_count: width,
  },
});
const args = (overrides = {}) => ({
  target_ref: "r1",
  issue_type: "output_shape_mismatch",
  observed_problem: "The result contains an extra verification column.",
  expected_change: "Remove the extra column, retaining the requested count.",
  preserve_metric: "Count merchandise return records",
  preserve_filters: "Restock disposition and non-test customers",
  preserve_period: "All time; no date cutoff",
  preserve_grouping: "None; one scalar",
  preserve_ordering: "None; scalar output",
  original_question: question,
  request: "Count restocked returns. Return the count only.",
  output_columns: ["count"],
  ...overrides,
});
const check = (a = {}, c = candidate(2), extra = {}) =>
  checkPlannerRetry({
    args: args(a),
    observations: new Map([["r1", c]]),
    question,
    metadata: null,
    outputContract: ["count"],
    acceptedRepairs: new Set(),
    ...extra,
  });
const delegate = {
  name: "delegate_data",
  args: {
    request: "Count restocked returns. Return the count only.",
    output_columns: ["count"],
  },
};
const retry = (a = {}) => ({ name: "retry_data", args: args(a) });
const finish = (ref) => ({
  name: "finish_result",
  args: { result_ref: ref, assessment: "Choose the bound result" },
});

function portFor(tables, customEvidence = { checks: {} }) {
  const calls = [];
  let i = 0;
  return {
    calls,
    async call(name, a) {
      calls.push({ name, args: a });
      if (name === "capabilities")
        return { capabilities: [], metadata_documents: [] };
      if (name === "open_session") return { session_id: "s", revision: 0 };
      if (name === "close_session") return { status: "closed" };
      if (name === "ask_data")
        return {
          status: "completed",
          revision: ++i,
          result_ref: "r" + i,
          evidence_ref: "e" + i,
          result: tables[i - 1],
        };
      if (name === "get_evidence")
        return {
          result: tables[Number(a.request.evidence_ref.slice(1)) - 1],
          evidence: customEvidence,
        };
      throw Error(name);
    },
  };
}
function scripted(actions, observe = () => {}) {
  let i = 0;
  return {
    async decide(options) {
      observe(options, i);
      const action = actions[i++];
      assert.ok(action);
      const call = { ...action, call_id: "c" + i };
      return {
        call,
        output: [
          {
            type: "function_call",
            call_id: call.call_id,
            name: call.name,
            arguments: JSON.stringify(call.args),
          },
        ],
      };
    },
  };
}

test("no change to initial tools; retry tool is scoped to real observations and original task", () => {
  assert.equal(
    retryPlannerTools({
      tools: plannerTools,
      observations: new Map(),
      question,
    }),
    plannerTools,
  );
  const tools = retryPlannerTools({
    tools: plannerTools,
    observations: new Map([["r1", candidate()]]),
    question,
    outputContract: ["count"],
  });
  assert.equal(tools[0].name, "retry_data");
  assert.deepEqual(tools[0].parameters.properties.target_ref.enum, ["r1"]);
  assert.deepEqual(tools[0].parameters.properties.original_question.enum, [
    question,
  ]);
  assert.equal(tools[0].parameters.properties.request.enum, undefined);
  assert.equal(retryTool.parameters.properties.target_ref.enum, undefined);
  assert.deepEqual(tools[1], plannerTools[1]); // finish remains unchanged
});
test("cosmetic retries and invented width errors are rejected", () => {
  assert.equal(
    check({ expected_change: "Rename the column to count_total." }, candidate())
      .error,
    "retry_cosmetic_only",
  );
  assert.equal(check({}, candidate()).error, "retry_issue_not_grounded");
  assert.equal(
    check(
      { expected_change: "Correct the column name to total." },
      candidate(2),
    ).error,
    "retry_cosmetic_only",
  );
});
test("unknown warnings alone and fake refs cannot authorize retries", () => {
  assert.equal(check({ target_ref: "invented" }).error, "retry_unknown_target");
  assert.equal(
    check({ issue_type: "explicit_rule_violation" }, candidate()).error,
    "retry_issue_not_grounded",
  );
  assert.equal(
    check({ issue_type: "period_mismatch" }, candidate()).error,
    "retry_issue_not_grounded",
  );
});
test("vague reasons and changed frozen requirements are rejected", () => {
  assert.equal(
    check({ preserve_metric: "same" }).error,
    "retry_reason_not_specific",
  );
  assert.equal(
    check({ expected_change: "fix the issue" }).error,
    "retry_reason_not_specific",
  );
  assert.equal(
    check({ original_question: "Changed task" }).error,
    "retry_task_or_contract_changed",
  );
  assert.equal(
    check({ output_columns: ["count", "extra"] }).error,
    "retry_task_or_contract_changed",
  );
});
test("real width mismatch authorizes a projection correction", () => {
  const r = check();
  assert.equal(r.ok, true);
  assert.equal(r.witness.actual.actual_column_count, 2);
});
test("same request without a new observed issue is blocked even when result ref changes", () => {
  const first = check();
  const acceptedRepairs = new Set([first.fingerprint]);
  assert.equal(
    check(
      { request: "  COUNT restocked RETURNS. Return the count only.  " },
      candidate(2),
      { acceptedRepairs },
    ).error,
    "retry_duplicate_without_new_evidence",
  );
  assert.equal(check({}, candidate(3), { acceptedRepairs }).ok, true);
});
test("top-K and label-only claims require observable original-question mismatch", () => {
  const q =
    "What were the top 3 product categories by units sold in 2025, in order?";
  assert.equal(
    check(
      { original_question: q, issue_type: "top_k_exceeded" },
      candidate(1, 34),
      { question: q },
    ).ok,
    true,
  );
  assert.equal(
    check(
      { original_question: q, issue_type: "top_k_exceeded" },
      candidate(1, 3),
      { question: q },
    ).error,
    "retry_issue_not_grounded",
  );
  const label =
    "Which fiscal quarter had most orders? Answer with just the quarter label.";
  assert.equal(
    check(
      { original_question: label, issue_type: "label_only_mismatch" },
      candidate(1, 4),
      { question: label },
    ).ok,
    true,
  );
});
test("missing-test exclusion requires declared rule and disclosed absence, not redacted evidence", () => {
  const c = candidate();
  c.evidence.observed = { models: ["subscription_snapshots"], filters: [] };
  const options = {
    metadata: "Exclude test accounts from EVERY business metric",
  };
  assert.equal(
    check({ issue_type: "missing_test_exclusion" }, c, options).ok,
    true,
  );
  assert.equal(
    check({ issue_type: "missing_test_exclusion" }, c).error,
    "retry_issue_not_grounded",
  );
  c.evidence.observed.filters = [
    { column: "customers.is_test", operator: "=" },
  ];
  assert.equal(
    check({ issue_type: "missing_test_exclusion" }, c, options).error,
    "retry_issue_not_grounded",
  );
  delete c.evidence.observed.filters;
  assert.equal(
    check({ issue_type: "missing_test_exclusion" }, c, options).error,
    "retry_issue_not_grounded",
  );
});
test("unrequested timestamp filters can justify a concrete removal, not arbitrary periods", () => {
  const c = candidate();
  c.evidence.observed = {
    models: ["returns"],
    filters: [{ column: "returns.received_at", operator: "<=" }],
  };
  assert.equal(
    check(
      {
        issue_type: "unrequested_date_filter",
        expected_change: "Remove the unrequested date cutoff.",
      },
      c,
    ).ok,
    true,
  );
  assert.equal(
    check(
      {
        issue_type: "unrequested_date_filter",
        original_question: "How many returns in 2025?",
      },
      c,
      { question: "How many returns in 2025?" },
    ).error,
    "retry_issue_not_grounded",
  );
});
test("period mismatch requires a complete UTC bound; fiscal and unknown periods stay unknown", () => {
  const c = candidate();
  c.evidence.applied_period = {
    lower: "2025-01-01",
    upper: "2025-12-31",
    lower_inclusive: true,
    upper_inclusive: false,
  };
  const q = "How much in calendar 2025?";
  assert.equal(
    check({ original_question: q, issue_type: "period_mismatch" }, c, {
      question: q,
    }).ok,
    true,
  );
  c.evidence.applied_period.upper = "2026-01-01";
  assert.equal(
    check({ original_question: q, issue_type: "period_mismatch" }, c, {
      question: q,
    }).error,
    "retry_issue_not_grounded",
  );
});
test("only an actual unavailable response can justify unavailable recovery", () => {
  const c = { response: { status: "unavailable" } };
  assert.equal(check({ issue_type: "worker_unavailable" }, c).ok, true);
  assert.equal(
    check({ issue_type: "worker_unavailable" }, candidate()).error,
    "retry_issue_not_grounded",
  );
});
test("an explicit failed rule is a witness; none-applicable and unknown are not", () => {
  const c = candidate();
  c.evidence.checks = { r: { applicable: true, result: "violated" } };
  assert.equal(check({ issue_type: "explicit_rule_violation" }, c).ok, true);
  c.evidence.checks.r.result = "undetermined";
  assert.equal(
    check({ issue_type: "explicit_rule_violation" }, c).error,
    "retry_issue_not_grounded",
  );
});
test("real loop blocks renamed-column retry and can finish the retained original candidate", async () => {
  const p = portFor([table()]);
  const r = await runPlannerCase({
    port: p,
    question,
    retryGate: true,
    planner: scripted([
      delegate,
      retry({ expected_change: "Rename the column to count_total." }),
      finish("r1"),
    ]),
  });
  assert.equal(r.status, "completed");
  assert.equal(r.steps[1].rejected, "retry_cosmetic_only");
  assert.equal(p.calls.filter((c) => c.name === "ask_data").length, 1);
  assert.equal(r.worker_requests, 1);
  assert.deepEqual(r.selected.response.result, table());
});
test("provider cannot bypass gate with the obsolete delegation tool", async () => {
  const p = portFor([table()]);
  const r = await runPlannerCase({
    port: p,
    question,
    retryGate: true,
    planner: scripted([delegate, delegate, finish("r1")]),
  });
  assert.equal(r.steps[1].rejected, "retry_reason_required");
  assert.equal(r.worker_requests, 1);
});
test("baseline never accepts the treatment-only retry tool", async () => {
  const p = portFor([table()]);
  await assert.rejects(
    runPlannerCase({ port: p, question, planner: scripted([retry()]) }),
    /planner_unknown_tool/,
  );
  assert.equal(p.calls.filter((c) => c.name === "ask_data").length, 0);
});
test("real loop permits evidenced repair, preserving original contract and worker budget", async () => {
  const p = portFor([table(2), table()]);
  const r = await runPlannerCase({
    port: p,
    question,
    retryGate: true,
    planner: scripted([delegate, retry(), finish("r2")]),
  });
  assert.equal(r.status, "completed");
  assert.equal(r.steps[1].retry_check.ok, true);
  assert.equal(r.worker_requests, 2);
  assert.equal(
    p.calls.filter((c) => c.name === "ask_data")[1].args.request.question,
    args().request,
  );
});
test("rejected duplicate uses a planner turn but no extra worker request", async () => {
  const p = portFor([table(2), table(2)]);
  const r = await runPlannerCase({
    port: p,
    question,
    retryGate: true,
    maxTurns: 3,
    planner: scripted([delegate, retry(), retry({ target_ref: "r2" })]),
  });
  assert.equal(r.status, "planner_turn_limit");
  assert.equal(r.worker_requests, 2);
  assert.equal(r.steps[2].rejected, "retry_duplicate_without_new_evidence");
});
test("partial host-step trace survives a later provider failure", async () => {
  const p = portFor([table()]),
    steps = [];
  let turn = 0;
  const base = scripted([delegate]);
  await assert.rejects(
    runPlannerCase({
      port: p,
      question,
      retryGate: true,
      observeStep: (s) => steps.push(s),
      planner: {
        async decide(o) {
          if (turn++) throw Error("provider_failed");
          return base.decide(o);
        },
      },
    }),
    /provider_failed/,
  );
  assert.equal(steps.length, 1);
  assert.equal(steps[0].worker_response.response.result_ref, "r1");
});
test("Nemotron transport accepts dynamic retry schema with unchanged model settings", async () => {
  const t = new NemotronPlannerTransport({
    apiKey: "offline",
    fetchImpl: async (_, options) => {
      const body = JSON.parse(options.body);
      assert.equal(body.max_tokens, 4096);
      assert.equal(body.tools[0].function.name, "retry_data");
      return Response.json({
        choices: [
          {
            finish_reason: "tool_calls",
            message: {
              role: "assistant",
              tool_calls: [
                {
                  id: "retry",
                  type: "function",
                  function: {
                    name: "retry_data",
                    arguments: JSON.stringify(args()),
                  },
                },
              ],
            },
          },
        ],
      });
    },
  });
  const r = await t.decide({
    input: [],
    instructions: "test",
    tools: [retryTool],
  });
  assert.equal(r.call.name, "retry_data");
  assert.equal(r.call.args.target_ref, "r1");
});

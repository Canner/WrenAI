import { createHash } from "node:crypto";
import { isDeepStrictEqual } from "node:util";

const issueTypes = [
  "output_shape_mismatch",
  "top_k_exceeded",
  "label_only_mismatch",
  "period_mismatch",
  "unrequested_date_filter",
  "missing_test_exclusion",
  "explicit_rule_violation",
  "worker_unavailable",
];
const text = { type: "string" };
export const retryTool = {
  type: "function",
  name: "retry_data",
  strict: true,
  description:
    "Retry a prior worker retrieval only to repair a concrete, observed issue. Identify its host-issued target_ref, describe the observed problem and expected analytical change, and state the metric, filters, period, grouping and ordering to preserve. Host checks the issue against existing authorized result/evidence, not your assertion. Cosmetic column renaming, identical requests without new evidence, and unknown/unverified flags alone are insufficient. Do not invent a numerical mismatch or an expected answer. If no grounded correction is available, assess an existing candidate or request a genuine clarification. Worker and planner budgets are unchanged.",
  parameters: {
    type: "object",
    additionalProperties: false,
    properties: {
      target_ref: text,
      issue_type: { type: "string", enum: issueTypes },
      observed_problem: text,
      expected_change: text,
      preserve_metric: text,
      preserve_filters: text,
      preserve_period: text,
      preserve_grouping: text,
      preserve_ordering: text,
      original_question: text,
      request: text,
      output_columns: { type: "array", items: text, minItems: 1, maxItems: 20 },
    },
    required: [
      "target_ref",
      "issue_type",
      "observed_problem",
      "expected_change",
      "preserve_metric",
      "preserve_filters",
      "preserve_period",
      "preserve_grouping",
      "preserve_ordering",
      "original_question",
      "request",
      "output_columns",
    ],
  },
};

export function retryPlannerTools({
  tools,
  observations,
  question,
  outputContract,
}) {
  if (!observations.size) return tools;
  const retry = structuredClone(retryTool);
  retry.parameters.properties.target_ref = {
    ...retry.parameters.properties.target_ref,
    enum: [...observations.keys()],
  };
  retry.parameters.properties.original_question = {
    ...retry.parameters.properties.original_question,
    enum: [question],
  };
  retry.parameters.properties.output_columns.enum = [
    structuredClone(outputContract),
  ];
  return tools.map((t) => (t.name === "delegate_data" ? retry : t));
}

function topK(question) {
  const m = question.match(
    /\b(?:top\s+(\d+)|(three)\s+(?:products|categories))\b/i,
  );
  return m ? (m[1] ? Number(m[1]) : 3) : null;
}
function issueWitness(type, candidate, question, metadata) {
  const { response, evidence, shape_check } = candidate;
  const observed = evidence?.observed;
  if (type === "worker_unavailable")
    return response.status === "unavailable"
      ? { source: "response.status", actual: response.status }
      : null;
  if (response.status !== "completed") return null;
  if (type === "output_shape_mismatch")
    return shape_check?.pass === false
      ? { source: "shape_check", actual: shape_check }
      : null;
  if (type === "top_k_exceeded") {
    const k = topK(question),
      n = response.result.rows.length;
    return k !== null && n > k
      ? {
          source: "result.rows.length + original_question",
          actual: n,
          maximum: k,
        }
      : null;
  }
  if (type === "label_only_mismatch") {
    const columns = response.result.columns.length,
      rows = response.result.rows.length;
    return /\bjust the quarter label\b/i.test(question) &&
      (columns !== 1 || rows !== 1)
      ? {
          source: "result shape + original_question",
          columns,
          rows,
          expected_columns: 1,
          expected_rows: 1,
        }
      : null;
  }
  if (type === "explicit_rule_violation") {
    const failed = Object.entries(evidence?.checks ?? {}).filter(
      ([, c]) =>
        c?.applicable !== false &&
        ["violated", "failed", "unsatisfied"].includes(c?.result),
    );
    return failed.length
      ? { source: "evidence.checks", failed: Object.fromEntries(failed) }
      : null;
  }
  if (type === "period_mismatch") {
    if (/\b(?:FY\d{4}|fiscal)\b/i.test(question)) return null;
    const year = question.match(/\b(20\d{2})\b/)?.[1],
      p = evidence?.applied_period;
    if (!year || !p?.lower || !p?.upper || response.result.timezone !== "UTC")
      return null;
    const start = year + "-01-01",
      end = Number(year) + 1 + "-01-01";
    const lo = p.lower.slice(0, 10),
      hi = p.upper.slice(0, 10);
    if (lo !== start || hi !== end || !p.lower_inclusive || p.upper_inclusive)
      return {
        source: "evidence.applied_period + original_question",
        actual: p,
        expected: {
          lower: start,
          upper: end,
          lower_inclusive: true,
          upper_inclusive: false,
        },
      };
    return null;
  }
  if (type === "unrequested_date_filter") {
    const explicitPeriod =
      /\b(?:20\d{2}|FY\d{4}|current|as of|today|last|year|month|quarter|since|before|after)\b/i.test(
        question,
      );
    const historicalCount =
      /\ball[ -]time\b/i.test(question) ||
      /^How many (?:merchandise returns|customers|legacy customers|orders)\b/i.test(
        question,
      );
    if (explicitPeriod || !historicalCount || !Array.isArray(observed?.filters))
      return null;
    const filters = observed.filters.filter((f) =>
      /\.(?:received_at|placed_at|captured_at|created_at|ord_dt|snapshot_date)$/i.test(
        f.column ?? "",
      ),
    );
    return filters.length
      ? { source: "evidence.observed.filters + original_question", filters }
      : null;
  }
  if (type === "missing_test_exclusion") {
    // Deployment-specific, declared prose rule. Absence of an observed predicate is
    // useful only when that evidence is disclosed and the source has a customer link.
    if (
      !/exclude test accounts from every business metric/i.test(
        JSON.stringify(metadata),
      )
    )
      return null;
    if (
      /\b(?:including|only|count(?:ing)?|how many)\s+(?:internal|test)\b/i.test(
        question,
      )
    )
      return null;
    if (!Array.isArray(observed?.models) || !Array.isArray(observed.filters))
      return null;
    const linked = observed.models.some((m) =>
      [
        "customers",
        "orders",
        "payments",
        "refunds",
        "returns",
        "order_items",
        "subscription_snapshots",
      ].includes(m),
    );
    if (
      !linked ||
      observed.filters.some((f) => f.column === "customers.is_test")
    )
      return null;
    return {
      source: "authorized project convention + evidence.observed.filters",
      missing: "customers.is_test",
      models: observed.models,
    };
  }
  return null;
}
const normalized = (s) => s.toLowerCase().replace(/\s+/g, " ").trim();
export function checkPlannerRetry({
  args,
  observations,
  question,
  metadata,
  outputContract,
  acceptedRepairs,
}) {
  const reject = (error, witness = null) => ({ ok: false, error, witness });
  if (
    retryTool.parameters.required.some((k) =>
      k === "output_columns"
        ? !Array.isArray(args?.[k]) ||
          !args[k].length ||
          args[k].some((v) => typeof v !== "string" || !v.trim())
        : typeof args?.[k] !== "string" || !args[k].trim(),
    )
  )
    return reject("retry_reason_incomplete");
  if (
    [
      "preserve_metric",
      "preserve_filters",
      "preserve_period",
      "preserve_grouping",
      "preserve_ordering",
    ].some((k) =>
      /^(?:same|unchanged|as before|original|preserve everything|n\/a)$/i.test(
        args[k].trim(),
      ),
    ) ||
    args.observed_problem.trim().length < 12 ||
    args.expected_change.trim().length < 12 ||
    /^(?:fix (?:it|the issue)|try again|verify (?:it|the answer))\.?$/i.test(
      args.expected_change.trim(),
    )
  )
    return reject("retry_reason_not_specific");
  const candidate = observations.get(args.target_ref);
  if (!candidate) return reject("retry_unknown_target");
  if (
    args.original_question !== question ||
    !isDeepStrictEqual(args.output_columns, outputContract)
  )
    return reject("retry_task_or_contract_changed");
  if (!issueTypes.includes(args.issue_type))
    return reject("retry_unsupported_issue");
  const cosmeticOnly =
    /\b(?:rename|renaming|column (?:name|label)|label(?:led|ed)? (?:as|the)|name the column)\b/i.test(
      args.expected_change,
    ) &&
    !/\b(?:remove|drop|reduce|exclude|include|filter|limit|convert|aggregate|group|period|extra|missing|only one|one column)\b/i.test(
      args.expected_change,
    );
  if (cosmeticOnly) return reject("retry_cosmetic_only");
  const witness = issueWitness(args.issue_type, candidate, question, metadata);
  if (!witness) return reject("retry_issue_not_grounded");
  const fingerprint = createHash("sha256")
    .update(
      JSON.stringify({
        issue: args.issue_type,
        witness,
        request: normalized(args.request),
      }),
    )
    .digest("hex");
  if (acceptedRepairs.has(fingerprint))
    return reject("retry_duplicate_without_new_evidence", witness);
  return { ok: true, witness, fingerprint };
}

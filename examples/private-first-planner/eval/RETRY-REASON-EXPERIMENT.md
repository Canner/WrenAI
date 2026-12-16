# Grounded retry-reason experiment

Opt-in `runPlannerCase({retryGate:true})`; all other intervention flags remain off.
This is a Host-enforced retrieval policy in the evaluation loop, not a production
service change or an extra worker SQL gate. The first planner request is unchanged.
After the first worker response, `retry_data` replaces `delegate_data`. It requires
a known target, an observed issue, expected change, the exact original question,
the frozen output columns, and named metric/filter/period/grouping/order invariants.

The Host checks the claimed issue against the already-authorized candidate and
evidence. Scoped witnesses cover output-width mismatch, requested top-K row cap,
explicit quarter-label-only shape, complete UTC calendar-year bounds, unrequested
timestamp filters in historical-count questions, an explicit failed evidence rule,
an actual unavailable response, and missing test-filter evidence under the
authorized Driftwood convention. Redacted or unknown facts do not prove violations.
Test-filter presence is not proof of the predicate's value or complete correctness.

Pure renaming and vague retry reasons are rejected. An identical normalized request
for the same witnessed failure cannot be submitted again without a changed witness.
This does not prove paraphrased requests semantically equivalent. Invariant prose
is a declaration, not proof that resulting SQL preserves every business requirement.
Approved natural-language requests go to Wren unchanged. There is no SQL inspection,
golden lookup, new per-rule feedback package, automatic candidate selection, or new
delivery gate. Wrong first answers may still be delivered.

Rejected retries consume a planner decision but no Wren request. Candidates remain
available. Finish/clarification behavior, existing frozen-width checks, six planner
decisions, and three worker requests are unchanged. Host enforcement rejects obsolete
`delegate_data` bypass attempts even if a provider ignores the offered tool schema.

## Run with the 120B planner

Supply an authorized Wren host port and the original question. For baseline,
omit the optional intervention from runPlannerCase.

```js
import { NemotronPlannerTransport } from "./nemotron-planner.mjs";
import { runPlannerCase } from "./cloud-model-planner.mjs";
const planner = new NemotronPlannerTransport({
  apiKey: process.env.NVIDIA_INFERENCE_API_KEY,
  model: "nvidia/nemotron-3.5-super-vl-120b-a12b",
  timeoutMs: 600000,
});
await runPlannerCase({ port, planner, question, retryGate: true });
```

## Driftwood experiment

Baseline scored 23/33 (69.7%) and the gate scored 29/33 (87.9%).
First responses already differed before the gate applied (22 versus 27
correct). Each arm recovered two cases. One correct baseline result was
lost during sleep, compared with zero losses among 27 correct gate results.
A second baseline interruption occurred before a first response. Both
failures stayed in the denominator. The six additional passes cannot be
attributed to the gate alone.

The worker stayed on Nemotron 3.5 Lightning 30B. Each arm used three
independent runs on each of 11 historically difficult questions with six
planner decisions and up to three worker requests. The original evaluation
used the execution service at 413af547. These scores describe that subset
only. They do not estimate accuracy across all 53 questions.

Run the offline tests from this directory with
`node --test test/{cloud-model-planner,nemotron-planner,planner-retry-policy}.test.mjs`.

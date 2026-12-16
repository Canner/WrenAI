# Advisory rule-verification feedback experiment

This is an opt-in evaluation experiment, not a production service or Host policy.
`runPlannerCase({ feedbackProvider })` adds an advisory `rule_verification` field
to each completed, evidence-bound candidate after the existing binding check.
It does not alter the question sent to the worker, system prompt, tool schemas,
budgets, output contract, result values, or delivery eligibility. Without the
callback the original wire payload is unchanged.

`rule-verification-feedback.mjs` projects trusted private verifier judgments into
per-rule `passed`, `violated`, and `not_checked` states, with applicability,
scoped support, result/evidence references, and repair hints for known violations.
It does not interpret `all_satisfied` or an absent warning as universal correctness.
Non-applicable rules need no repair. Unknown evidence alone is not a reason to
repeat a query. Original-question label-only and top-K row-cap checks are distinct
from the planner's own frozen column-count contract. Row caps do not verify
ranking; ambiguous return-disposition grouping remains unknown.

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
import { privateRuleFeedback } from "./private-rule-feedback.mjs";
const feedbackProvider = privateRuleFeedback({ auditPath, project, python });
await runPlannerCase({ port, planner, question, feedbackProvider });
```

## Driftwood experiment

Give each episode a separate private JSONL audit file. Point project at the
verifier project with its declared rules and python at an environment using
this branch's core/wren/src, SQLGlot and the Wren context loader. Keep the
execution service and its project separate from this verifier. The shared Wren
checker now recognizes require_timezone, unique_union and disjoint_sources.
Declaring them on the execution service can also affect enforcement. The
experiment used them only for a read-only assessment after execution.
Only use this projection where the rule identifiers and hints are authorized.
Missing or conflicting SQL matches leave the declared checks unknown.

Both arms scored 30/33 (90.9%). First responses passed 25/33 versus 28/33.
Neither arm lost a correct first response. The feedback arm recovered two
cases versus five in baseline. This run showed no net accuracy gain.

The worker stayed on Nemotron 3.5 Lightning 30B. Each arm used three
independent runs on each of 11 historically difficult questions with six
planner decisions and up to three worker requests. The original evaluation
used the execution service at 413af547. These scores describe that subset
only. They do not estimate accuracy across all 53 questions.

Run the offline tests from this directory with
`node --test test/{cloud-model-planner,nemotron-planner,rule-verification-feedback}.test.mjs`.

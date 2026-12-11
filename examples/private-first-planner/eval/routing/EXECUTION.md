# Bounded plan execution

`plan-runtime.mjs` is an opt-in execution boundary for `planner-decision/2`.
It addresses the execution portion of the [dependent-step investigation](https://app.notion.com/p/canner/Worker-42892976d0bf812ea69de675f8a3d3ac).
The existing `stepQuestion` deliberately rejects dependent steps; this module
does not turn them into unrelated worker questions or catch that rejection and
silently skip the step.

This is an experimental evaluation path. The application host, its
`WorkerSession`, and `wren-data-task/2` retain their existing scalar/week support.
This module does not promote monthly or dimension queries into that product
contract, change authorization/defaults, select a provider, or call a cloud model.

## Reproduce the contract cases

From `examples/private-first-planner`, using Node 22:

```sh
node eval/routing/execute-scripted.mjs /absolute/path/to/new-execution-run
node --test eval/test/plan-runtime.test.mjs eval/test/routing-execute.test.mjs
```

The execution command is also part of `collaboration/check.mjs offline` in CI.
It runs four fixed synthetic cases:

| Case | Execution | Answer score |
| --- | --- | --- |
| Twelve monthly values, then their mean | Both steps completed; runtime computes 155 | Both tables match |
| Top N products, then those members' monthly trend | Retrieval completes; dependent retrieval is unsupported | Incomplete, never a match |
| Source retrieval fails | Source failed; mean blocked | Failed |
| Source returns the wrong shape | Source failed; mean blocked | Failed |

An expected refusal passes its **contract** case while remaining a failed or
unsupported execution and an unsuccessful answer. These fields stay separate.
There are no model calls, SQL calls or real Wren service calls in these cases.
Synthetic source rows come from the scripted worker; the mean comes from the
runtime, and expected answers are supplied only to the scorer afterward.

Each new directory contains a manifest, individual private execution records,
and a summary. Existing/partial directories are refused. Files have mode 0600;
the directory has mode 0700. The manifest freezes source fingerprints, input and
oracle identities, vocabulary, Node version, synthetic worker profile/contract
and source-data identity. It is separate from historical/live denominators.

## Runtime integration

`executePlan` takes these explicit inputs:

```js
await executePlan({
  decision, vocabulary,
  worker, // async (request, {signal}) => a local worker response
  environment: {worker_profile, worker_contract, runtime, data_version},
  filterBindings, // existing admitted filter/default bindings, or null
  derivationBindings: [{id: 'mean', operator: 'arithmetic_mean'}],
  signal
});
```

The caller supplies a trusted **local** adapter. For actual Wren use, that
adapter must own the authorized session, revisions, request budget/deadline,
evidence retrieval and cleanup. It must honor cancellation and perform the real
service/gate calls; it must not substitute oracle data or execute SQL outside
Wren. The runtime provides no implicit credentials, network adapter, timeout
enforcement, clarification/resumption, or new permission. `environment` contains
operator-supplied identities; an adapter must bind them to its actual deployment.

Independent retrieval requests contain the admitted step, a unique request ID,
and `stepQuestion`'s metric, period, filter and output-column instructions.
Successful responses must contain `status: 'completed'`, a table, and nonempty
`result_ref`/`evidence_ref`. The runtime checks the declared column positions,
width, numeric value types and native calendar bucket starts. This checks shape,
not metric truth or authorization. Numeric NULLs stay NULL.

Every admitted step gets a private trace, including unsupported, failed,
clarification, blocked and cancelled steps. It retains the request, requested
scope, result shape/table, result/evidence references and worker response
(including any supplied gate diagnostics). Applied scope is **null** unless the
trusted adapter supplies `effective_scope`; the request alone is not proof of
applied scope. A derived step inherits any such source observation. Raw thrown
exceptions are replaced with a fixed failure reason. Late responses after
cancellation do not become completed results or feed downstream steps.

A dependency must be completed before a downstream step can execute. A failed
branch does not erase independent later retrievals, but the plan remains
unsuccessful and has no final result. A completed execution means all admitted
steps ran; it does not mean their business answers were verified.

## Supported derivation

An operator must explicitly bind an advertised derivation ID to
`arithmetic_mean`. Neither a derivation's name nor a scoring option selects the
operation. This operator means **the equally weighted mean of the returned
bucket values**. It is not a row-weighted average, average over missing months,
or a decision about an unresolved metric definition.

The source must be one independent series without dimensions, comparison,
ranking, cohort or another derivation. The dependent mean has scalar grain,
one dependency, and no changed source metric/period/filter scope. A null target
metric/period or empty filters inherit the source scope. The runtime refuses
empty, NULL, duplicate-bucket and nonnumeric inputs; it never fills missing
months with zero, drops NULLs, or coerces decimal strings. Values use finite
JavaScript numbers. Per-step oracle comparison still needs to establish that
the source returned every required bucket and the right metric values.

Member selection, joins between step results, multiple-input derivations and
other operations remain `unsupported`, with dependent descendants `blocked`.
In particular, Top N followed by a trend is not broadened to all products.

## Strict evaluation and remaining work

`scoreExecution(execution, expectedByStep)` uses the existing positional table
scorer. Every admitted step needs its own trace and oracle. It never computes a
mean, grants success for one matching intermediate result, or accepts a missing
dependency. Plan coverage against the original user request must still pass the
separate planner scorer; executing an incomplete proposal does not make it a
complete answer. SQL/scope verification remains the local adapter/evaluator's
responsibility.

The synthetic monthly-mean case demonstrates the runtime mechanism needed by
historical L2-05. It is not a rerun of L2-05, L4-01 or L4-05. Their exact archived
plans/data/profile and an authorized real worker adapter still need a separate
versioned replay. No historical score or oracle is changed, and this change does
not establish live model quality or close the entire Notion investigation.

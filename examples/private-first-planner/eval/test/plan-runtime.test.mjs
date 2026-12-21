import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, readFile, stat, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { executePlan } from '../routing/plan-runtime.mjs';
import { runScriptedExecution } from '../routing/execute-scripted.mjs';
import { scoreExecution } from '../routing/execute.mjs';
import { fullStep } from '../routing/score.mjs';

const vocabulary = { metrics: [{ id: 'mrr', name: 'MRR', definition: 'Monthly recurring revenue.', kind: 'point_in_time' }],
  dimensions: [{ id: 'product', name: 'Product' }], filters: [{ id: 'region', values: ['north'] }], cohorts: [],
  derivations: [{ id: 'mean', name: 'Arithmetic mean of the returned bucket values; missing values are unsupported.' }] };
const environment = { worker_profile: 'synthetic-scripted/1', worker_contract: 'scripted-table/1', runtime: process.version,
  data_version: 'synthetic-months/1' };
const table = (keys, rows) => ({ kind: 'table', columns: keys.map(key => ({ key })),
  rows: rows.map(row => Object.fromEntries(keys.map((key, i) => [key, row[i]]))) });
const series = table(['c1', 'c2'], [['2025-01-01', 10], ['2025-02-01', 30]]);
const response = result => ({ status: 'completed', result, result_ref: 'result:1', evidence_ref: 'evidence:1' });
const source = fullStep({ id: 'months', metric: 'mrr', grain: 'month', period: ['2025-01-01', '2025-03-01'] }, 0);
const mean = fullStep({ id: 'average', derive: 'mean', depends_on: ['months'] }, 1);
const plan = steps => ({ name: 'plan', args: { objective: 'Monthly MRR and its arithmetic mean.', request_kind: 'specified',
  presentation: 'local_answer', steps } });
const run = (options = {}) => executePlan({ decision: plan([source, mean]), vocabulary, environment,
  derivationBindings: [{ id: 'mean', operator: 'arithmetic_mean' }], worker: async () => response(series), ...options });
const expected = { months: { match: 'ordered', rows: [['2025-01-01', 10], ['2025-02-01', 30]] },
  average: { match: 'scalar', rows: [[20]] } };

test('runtime computes a dependent mean, with a trace and inherited scope, before any scoring', async () => {
  const calls = [];
  const execution = await run({ worker: async request => { calls.push(request); return response(series); } });
  assert.equal(calls.length, 1);
  assert.match(calls[0].question, /calendar month/);
  assert.equal(Object.hasOwn(calls[0], 'expected'), false);
  assert.deepEqual(execution.trace.map(t => t.status), ['completed', 'completed']);
  assert.deepEqual(execution.result, table(['c1'], [[20]]));
  assert.equal(execution.trace[1].request.operation, 'arithmetic_mean');
  assert.equal(execution.trace[1].request.input_step, 'months');
  assert.equal(execution.trace[1].requested_scope.metric, 'mrr');
  assert.deepEqual(execution.trace[1].requested_scope.period, source.period);
  assert.equal(execution.trace[0].effective_scope, null);
  assert.equal(execution.trace[1].effective_scope, null);
  assert.deepEqual(execution.environment, environment);
  assert.equal(scoreExecution(execution, expected).passed, true);
  assert.equal(scoreExecution(execution, { ...expected, average: { match: 'scalar', rows: [[999]] } }).passed, false);
});

test('a derived step retains source scope observations only when the trusted adapter supplies them', async () => {
  const effective_scope = { metric: 'mrr', grain: 'month', period: source.period };
  const execution = await run({ worker: async () => ({ ...response(series), effective_scope }) });
  assert.deepEqual(execution.trace[0].effective_scope, effective_scope);
  assert.deepEqual(execution.trace[1].effective_scope, { ...effective_scope, grain: 'scalar' });
});

test('Top N member-dependent retrieval is unsupported, never silently broadened to all members', async () => {
  const top = { ...source, id: 'top', grain: 'scalar', dimensions: ['product'], top_n: 1 };
  const trend = { ...source, id: 'trend', dimensions: ['product'], depends_on: ['top'] };
  const downstream = { ...mean, id: 'next', depends_on: ['trend'] };
  let calls = 0;
  const execution = await run({ decision: plan([top, trend, downstream]),
    worker: async () => { calls++; return response(table(['p', 'v'], [['A', 100]])); } });
  assert.equal(calls, 1);
  assert.equal(execution.status, 'unsupported');
  assert.equal(execution.result, null);
  assert.deepEqual(execution.trace.map(t => t.status), ['completed', 'unsupported', 'blocked']);
  assert.equal(execution.trace[1].reason, 'dependent_retrieval_not_supported');
  assert.equal(execution.trace[2].reason, 'dependency_not_completed');
  assert.equal(scoreExecution(execution, { top: { match: 'set', rows: [['A', 100]] } }).outcome, 'incomplete');
});

for (const status of ['failed', 'needs_clarification', 'unsupported']) test(`${status} blocks every dependent step`, async () => {
  let calls = 0;
  const execution = await run({ decision: plan([source, mean, { ...mean, id: 'after', depends_on: ['average'] }]),
    worker: async () => { calls++; return { status }; } });
  assert.equal(calls, 1);
  assert.equal(execution.status, status);
  assert.deepEqual(execution.trace.map(t => t.status), [status, 'blocked', 'blocked']);
  assert.equal(execution.result, null);
  assert.equal(scoreExecution(execution, expected).passed, false);
});

test('a throwing worker is recorded without propagating a raw private exception', async () => {
  const execution = await run({ worker: async () => { throw Error('PRIVATE_SQL_PATH'); } });
  assert.equal(execution.status, 'failed');
  assert.equal(execution.trace[0].reason, 'worker_failed');
  assert.equal(JSON.stringify(execution).includes('PRIVATE_SQL_PATH'), false);
  assert.equal(execution.trace[1].status, 'blocked');
});

test('worker rejection causes remain in the private trace', async () => {
  const failed = { status: 'failed', code: 'unsupported_query', sub_code: 'unresolved_column' };
  const execution = await run({ worker: async () => failed });
  assert.deepEqual(execution.trace[0].worker_response, failed);
  assert.equal(execution.trace[1].status, 'blocked');
});

for (const result of [
  table(['date', 'value', 'extra'], [['2025-01-01', 10, 30]]),
  table(['value', 'date'], [[10, '2025-01-01']]),
  table(['date', 'value'], [['2025-02-30', 10]]),
  table(['date', 'value'], [['2025-01-15', 10]]),
  table(['date', 'value'], [['2025-01-01', '10']]),
]) test('a malformed retrieval shape cannot feed a derived result', async () => {
  const execution = await run({ worker: async () => response(result) });
  assert.equal(execution.trace[0].reason, 'invalid_result');
  assert.equal(execution.trace[1].status, 'blocked');
  assert.equal(execution.result, null);
});

for (const rows of [[], [['2025-01-01', null]], [['2025-01-01', 10], ['2025-01-01', 30]]]) {
  test('empty, NULL and duplicate-bucket inputs do not turn into a misleading mean', async () => {
    const execution = await run({ worker: async () => response(table(['date', 'value'], rows)) });
    assert.equal(execution.trace[0].status, 'completed');
    assert.equal(execution.trace[1].status, 'unsupported');
    assert.equal(execution.result, null);
  });
}

test('mean requires an authored operator binding and an unchanged source scope', async () => {
  assert.equal((await run({ derivationBindings: [] })).trace[1].status, 'unsupported');
  for (const change of [{ metric: 'mrr', period: { lower: '2024-01-01', upper: '2025-01-01' } },
    { filters: ['region=north'] }, { dimensions: ['product'] }, { grain: 'month' }]) {
    const execution = await run({ decision: plan([source, { ...mean, ...change }]) });
    assert.equal(execution.trace[1].status, 'unsupported');
  }
});

test('an unbound filter is traced as unsupported before reaching a worker', async () => {
  const execution = await run({ decision: plan([{ ...source, filters: ['region=north'] }, mean]),
    worker: async () => { assert.fail('unbound scope reached a worker'); } });
  assert.equal(execution.trace[0].reason, 'unrenderable_step');
  assert.equal(execution.trace[1].status, 'blocked');
});

test('a failed branch does not erase the trace of an independent later retrieval', async () => {
  const decisions = plan([source, mean, { ...source, id: 'independent' }]);
  let calls = 0;
  const execution = await run({ decision: decisions, worker: async () => ++calls === 1 ? { status: 'failed' } : response(series) });
  assert.equal(calls, 2);
  assert.deepEqual(execution.trace.map(t => t.status), ['failed', 'blocked', 'completed']);
  assert.equal(execution.status, 'failed');
  assert.equal(execution.result, null);
});

test('the admitted plan and environment cannot be mutated while a worker awaits', async () => {
  const input = plan([structuredClone(source), structuredClone(mean)]), pin = structuredClone(environment);
  const execution = await run({ decision: input, environment: pin, worker: async () => {
    input.args.steps[1].period = { lower: '2024-01-01', upper: '2025-01-01' };
    pin.data_version = 'mutated';
    return response(series);
  } });
  assert.equal(execution.status, 'completed');
  assert.equal(execution.environment.data_version, environment.data_version);
  assert.equal(execution.decision.args.steps[1].period, null);
});

test('cancellation discards late worker results and retains a record for each remaining step', async () => {
  const controller = new AbortController();
  const execution = await run({ signal: controller.signal, worker: async () => {
    controller.abort(); return response(series);
  } });
  assert.equal(execution.status, 'cancelled');
  assert.deepEqual(execution.trace.map(t => t.status), ['cancelled', 'cancelled']);
  assert.equal(execution.result, null);
  assert.equal(execution.trace[0].worker_response, null);
});

test('invalid dependency graphs and operator bindings fail before any worker invocation', async () => {
  for (const options of [{ decision: plan([mean, source]) }, { derivationBindings: [{ id: 'mean', operator: 'sum' }] },
    { environment: { ...environment, runtime: '' } }]) await assert.rejects(run({ ...options,
    worker: async () => { assert.fail('invalid contract reached a worker'); } }), /invalid_contract/);
});

test('scoring requires each admitted step and its oracle, including intermediate truth', async () => {
  const execution = await run();
  assert.equal(scoreExecution(execution, { average: expected.average }).outcome, 'missing');
  assert.equal(scoreExecution(execution, { ...expected, months: { match: 'scalar', rows: [[20]] } }).passed, false);
  assert.equal(scoreExecution({ ...execution, trace: execution.trace.slice(0, 1) }, expected).outcome, 'incomplete');
  assert.throws(() => scoreExecution({ ...execution, trace: [...execution.trace, execution.trace[0]] }, expected));
  assert.equal(scoreExecution({ ...execution, status: 'unsupported' }, expected).outcome, 'incomplete');
});

test('scripted execution gate retains private records, source/data identities and negative outcomes', async () => {
  const root = await mkdtemp(join(tmpdir(), 'planner-execution-test-'));
  try {
    const out = join(root, 'run');
    const { summary, records } = await runScriptedExecution({ out });
    assert.equal(summary.passed, true);
    assert.equal(summary.product_path, false);
    assert.equal(summary.model_quality_measured, false);
    const manifest = JSON.parse(await readFile(join(out, 'manifest.json'), 'utf8'));
    assert.match(manifest.environment.data_version, /^[a-f0-9]{64}$/);
    assert.match(manifest.sources['plan-runtime.mjs'], /^[a-f0-9]{64}$/);
    assert.equal(manifest.environment.runtime, `node:${process.version}`);
    assert.equal(records.find(r => r.case_id === 'monthly-mean').execution.result.rows[0].c1, 155);
    const refused = JSON.parse(await readFile(join(out, 'dependent-members.json'), 'utf8'));
    assert.equal(refused.execution.status, 'unsupported');
    assert.equal(refused.score.passed, false);
    assert.equal(refused.contract_passed, true);
    assert.equal((await stat(join(out, 'failed-source.json'))).mode & 0o777, 0o600);
    await assert.rejects(runScriptedExecution({ out }), { code: 'EEXIST' });
    assert.equal((JSON.parse(await readFile(join(out, 'summary.json'), 'utf8'))).passed, true);
  } finally { await rm(root, { recursive: true, force: true }); }
});

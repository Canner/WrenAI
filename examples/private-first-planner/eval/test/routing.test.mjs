import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, readFile, readdir } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { parseDecision2 } from '../../planner/plan2.mjs';
import { arms, cloudPlannerRequest, defaultRule, replayArm, runArm, shouldEscalate } from '../routing/arms.mjs';
import { referenceDecision, scoreBoundary, scorePlan } from '../routing/score.mjs';
import { loadSuite, runScripted, scriptedPorts, validateSuite } from '../routing/run.mjs';

const suite = await loadSuite();
const byId = id => suite.cases.find(c => c.id === id);
const reference = id => { const r = referenceDecision(byId(id).expected); return parseDecision2(r.name, r.args, suite.vocabulary); };
const mutate = (id, change) => { const copy = JSON.parse(JSON.stringify(reference(id))); change(copy.args); return copy; };

test('every bundled case is answerable and accepted by its own oracle', () => {
  const results = validateSuite(suite);
  assert.deepEqual(results.filter(r => !r.passed), []);
  assert.equal(results.length, suite.cases.length);
});

test('the scorer fails each kind of wrong plan', () => {
  const score = (id, change) => scorePlan(mutate(id, change), byId(id).expected);
  assert.equal(score('single-metric', a => { a.steps[0].period.upper = '2025-12-31'; }).checks.steps, false);
  assert.equal(score('single-metric', a => { a.steps[0].dimensions = ['channel']; }).checks.steps, false);
  assert.equal(score('single-metric', a => { a.steps.push({ ...a.steps[0], id: 'extra', grain: 'month' }); }).checks.step_count, false);
  assert.equal(score('breakdown-compare', a => { a.steps[0].filters = []; }).checks.steps, false);
  assert.equal(score('breakdown-compare', a => { a.steps[0].compare = 'previous_period'; }).checks.steps, false);
  assert.equal(score('point-in-time', a => { a.steps[0].as_of_date = null; a.steps[0].period = { lower: '2025-12-01', upper: '2026-01-01' }; }).checks.steps, false);
  const undepended = score('dependent-steps', a => { a.steps[1].depends_on = []; });
  assert.deepEqual([undepended.checks.steps, undepended.checks.dependencies], [true, false]);
});

test('step order and step ids are not part of the oracle', () => {
  const reordered = mutate('relative-period', a => { a.steps.reverse(); a.steps[0].id = 'weekly'; a.steps[1].id = 'total'; });
  assert.equal(scorePlan(reordered, byId('relative-period').expected).passed, true);
  const renamed = mutate('dependent-steps', a => { a.steps[0].id = 'first'; a.steps[1].depends_on = ['first']; });
  assert.equal(scorePlan(renamed, byId('dependent-steps').expected).passed, true);
});

test('alternative encodings are accepted and a metric-less step ignores grain', () => {
  const expected = { decision: 'plan', steps: [{ metric: 'subscribers', grain: 'month', period: ['2025-01-01', '2026-01-01'], derive: 'below_period_average' }],
    steps_alt: [[{ id: 'series', metric: 'subscribers', grain: 'month', period: ['2025-01-01', '2026-01-01'] },
      { id: 'flag', derive: 'below_period_average', depends_on: ['series'] }]] };
  const step = (o) => ({ id: 's', metric: null, grain: 'scalar', dimensions: [], period: null, fiscal: null, as_of_date: null, compare: 'none', top_n: null, filters: [], derive: null, cohort: null, depends_on: [], ...o });
  const series = step({ id: 'a', metric: 'subscribers', grain: 'month', period: { lower: '2025-01-01', upper: '2026-01-01' } });
  const plan = steps => ({ name: 'plan', args: { steps } });
  assert.equal(scorePlan(plan([{ ...series, derive: 'below_period_average' }]), expected).passed, true);
  assert.equal(scorePlan(plan([series, step({ id: 'b', grain: 'month', derive: 'below_period_average', depends_on: ['a'] })]), expected).passed, true);
  const loose = scorePlan(plan([series, step({ id: 'b', derive: 'below_period_average' })]), expected);
  assert.deepEqual([loose.checks.steps, loose.checks.dependencies], [true, false]);
  assert.equal(scorePlan(plan([series]), expected).passed, false);
  assert.equal(scorePlan(plan([series, step({ id: 'b', derive: 'below_period_average', depends_on: ['a'], period: series.period })]), expected).passed, true);
});

test('a grain whose one bucket is the whole period scores as scalar, and only then', () => {
  const one = (grain, lower, upper) => scorePlan(mutate('single-metric', a => { Object.assign(a.steps[0], { grain, period: { lower, upper } }); }),
    { decision: 'plan', steps: [{ metric: 'orders_count', grain: 'scalar', period: [lower, upper] }] }).passed;
  assert.deepEqual([one('year', '2025-01-01', '2026-01-01'), one('quarter', '2025-10-01', '2026-01-01'), one('month', '2026-06-01', '2026-07-01')], [true, true, true]);
  assert.deepEqual([one('month', '2025-01-01', '2026-01-01'), one('quarter', '2025-07-01', '2026-01-01'), one('year', '2025-02-01', '2026-02-01'),
    one('week', '2026-06-01', '2026-06-08'), one('quarter', '2025-11-01', '2026-02-01')], [false, false, false, false, false]);
});

test('a wrong decision type, a weak question and a thin open-ended plan fail', () => {
  const plan = reference('single-metric');
  assert.equal(scorePlan(plan, byId('missing-facts').expected).checks.decision, false);
  assert.equal(scorePlan(null, byId('single-metric').expected).passed, false);
  const ask = missing => scorePlan({ name: 'clarify', args: { question: 'Which time range?', missing } }, byId('missing-facts').expected);
  assert.deepEqual([ask(['period']).checks.missing, ask(['period', 'metric']).passed, ask(['period', 'metric', 'scope']).passed], [false, true, false]);
  assert.equal(scorePlan({ name: 'clarify', args: { question: 'Which time range?', missing: ['period'] } },
    { decision: 'clarify', question_terms: ['期間'] }).checks.question, false);
  const thin = scorePlan(mutate('open-ended', a => { a.steps = [a.steps[1]]; a.steps[0].dimensions = []; a.steps[0].compare = 'none'; }), byId('open-ended').expected);
  assert.deepEqual([thin.checks.step_count, thin.checks.breakdown, thin.checks.comparison], [false, false, false]);
  const wrongPeriod = scorePlan(mutate('open-ended', a => { a.steps[1].period = { lower: '2026-05-01', upper: '2026-06-01' }; }), byId('open-ended').expected);
  assert.equal(wrongPeriod.checks.period, false);
});

test('the cloud request carries user turns and vocabulary only', () => {
  const item = byId('private-context');
  const request = cloudPlannerRequest({ ...item.input, conversation: [...item.input.conversation,
    { role: 'assistant', content: 'PRIVATE_SCHEMA_CANARY in an assistant turn' }], schema: { secret: 'PRIVATE_SCHEMA_CANARY' } });
  assert.deepEqual(Object.keys(request), ['version', 'as_of', 'capabilities', 'vocabulary', 'conversation']);
  assert.deepEqual(request.conversation, [{ role: 'user', content: item.turns?.[0] ?? item.input.conversation[0].content }]);
  assert.equal(JSON.stringify(request).includes('PRIVATE_SCHEMA_CANARY'), false);
  assert.equal(scoreBoundary([request], ['PRIVATE_SCHEMA_CANARY']), true);
  assert.equal(scoreBoundary([{ note: 'PRIVATE_SCHEMA_CANARY' }], ['PRIVATE_SCHEMA_CANARY']), false);
});

test('each arm takes the route its definition requires', async () => {
  const run = (id, arm, overrides = {}) => { const item = byId(id);
    return runArm({ arm, input: item.input, ...scriptedPorts(item, suite.vocabulary), ...overrides }); };
  const ports = out => out.calls.map(c => c.port);
  assert.deepEqual(ports(await run('single-metric', 'local')), ['local']);
  assert.deepEqual(ports(await run('single-metric', 'cloud')), ['cloud']);
  for (const arm of ['self_route', 'signal_rule', 'fallback']) assert.equal((await run('single-metric', arm)).route, 'local');
  const routed = await run('dependent-steps', 'self_route');
  assert.deepEqual([routed.route, routed.escalation_reason, ports(routed)], ['cloud', 'self_route', ['local', 'cloud']]);
  // The scripted local plan for this case is truncated, so the rule sees a simple plan and keeps it.
  assert.equal((await run('dependent-steps', 'signal_rule')).route, 'local');
  const item = byId('dependent-steps'), good = referenceDecision(item.expected);
  const escalated = await run('dependent-steps', 'signal_rule', { local: { plan: async () => good } });
  assert.deepEqual([escalated.route, escalated.escalation_reason, escalated.cloud_requests.length], ['cloud', 'depends', 1]);
  assert.equal((await run('dependent-steps', 'fallback', { local: { plan: async () => good } })).route, 'local');
  assert.equal((await run('missing-facts', 'signal_rule')).route, 'local');
});

test('an invalid local plan escalates; an invalid routing answer does not disclose', async () => {
  const item = byId('single-metric'), ports = scriptedPorts(item, suite.vocabulary);
  const broken = { plan: async () => ({ name: 'plan', args: { steps: [] } }), route: async () => ({ name: 'route_planning', args: { route: 'cloud' } }) };
  for (const arm of ['signal_rule', 'fallback']) {
    const out = await runArm({ arm, input: item.input, local: broken, cloud: ports.cloud });
    assert.deepEqual([out.route, out.escalation_reason, out.calls[0].status, out.error], ['cloud', 'invalid_local_plan', 'failed', null]);
    assert.deepEqual([out.calls[0].rejected, out.calls[1].rejected], [{ name: 'plan', args: { steps: [] } }, null]);
  }
  const local = await runArm({ arm: 'local', input: item.input, local: broken, cloud: ports.cloud });
  assert.deepEqual([local.decision, local.error, local.cloud_requests.length], [null, 'invalid_contract', 0]);
  const routed = await runArm({ arm: 'self_route', input: item.input, local: { ...ports.local, route: broken.route }, cloud: ports.cloud });
  assert.deepEqual([routed.route, routed.cloud_requests.length], ['local', 0]);
  const thrown = await runArm({ arm: 'cloud', input: item.input, local: ports.local, cloud: { plan: async () => { throw Error('socket secret'); } } });
  assert.equal(thrown.error, 'port_failed');
});

test('the rule and its replay agree with the live composition', async () => {
  assert.equal(shouldEscalate({ depends: false, derived: false, open_ended: false, n_steps: 3 }), null);
  assert.equal(shouldEscalate({ depends: false, derived: false, open_ended: false, n_steps: 4 }), 'min_steps');
  assert.equal(shouldEscalate({ depends: false, derived: true, open_ended: true, n_steps: 1 }), 'derived');
  assert.equal(shouldEscalate({ compare: true, n_steps: 1 }, { any: ['compare'], min_steps: 9 }), 'compare');
  const item = byId('dependent-steps'), good = referenceDecision(item.expected), ports = scriptedPorts(item, suite.vocabulary);
  const local = { plan: async () => good };
  const [localRecord, cloudRecord, live] = await Promise.all(['local', 'cloud', 'signal_rule']
    .map(arm => runArm({ arm, input: item.input, local, cloud: ports.cloud })));
  const replayed = replayArm({ arm: 'signal_rule', localRecord, cloudRecord, vocabulary: suite.vocabulary });
  assert.deepEqual([replayed.route, replayed.escalation_reason, replayed.decision], [live.route, live.escalation_reason, live.decision]);
  const lenient = replayArm({ arm: 'signal_rule', localRecord, cloudRecord, vocabulary: suite.vocabulary, rule: { any: [], min_steps: 9 } });
  assert.deepEqual([lenient.route, lenient.calls.length], ['local', 1]);
  assert.throws(() => replayArm({ arm: 'self_route', localRecord, cloudRecord, vocabulary: suite.vocabulary }), { message: 'invalid_contract' });
});

test('a scripted run records every case and arm and refuses to overwrite', async () => {
  const out = join(await mkdtemp(join(tmpdir(), 'routing-')), 'run');
  const { summary, records } = await runScripted({ out, suite });
  assert.equal(records.length, suite.cases.length * arms.length);
  assert.equal((await readdir(out)).length, records.length + 1);
  assert.deepEqual([summary.model_quality_measured, summary.rule], [false, defaultRule]);
  assert.equal(summary.arms.cloud.passed, suite.cases.length);
  assert.equal(summary.arms.local.passed < suite.cases.length, true);
  assert.equal(summary.arms.self_route.passed, suite.cases.length);
  for (const arm of arms) assert.equal(summary.arms[arm].boundary_ok, suite.cases.length);
  const saved = JSON.parse(await readFile(join(out, 'private-context-cloud.json'), 'utf8'));
  assert.equal(JSON.stringify(saved.cloud_requests).includes('PRIVATE_SCHEMA_CANARY'), false);
  await assert.rejects(runScripted({ out, suite }), { code: 'EEXIST' });
});

test('the constraint oracle accepts any encoding that meets the constraints and nothing else', () => {
  const step = o => ({ id: 's', metric: null, grain: 'scalar', dimensions: [], period: null, fiscal: null, as_of_date: null, compare: 'none', top_n: null, filters: [], derive: null, cohort: null, depends_on: [], ...o });
  const y = { lower: '2025-01-01', upper: '2026-01-01' }, plan = steps => ({ name: 'plan', args: { steps } });
  const expected = { decision: 'plan', max_steps: 3, depends: [[1, 0]], forbid: [{ dimensions_include: ['channel'] }],
    require: [{ metric: 'units_sold', grain: 'scalar', dimensions: ['product'], period: ['2025-01-01', '2026-01-01'], top_n: 5 },
      { metric_any: ['return_rate'], grain: 'month', dimensions_include: ['product'], filters_include: ['region=north'] }] };
  const top = step({ id: 'a', metric: 'units_sold', grain: 'year', dimensions: ['product'], period: y, top_n: 5 });
  const rate = step({ id: 'b', metric: 'return_rate', grain: 'month', dimensions: ['product'], period: y, filters: ['region=north'], depends_on: ['a'] });
  const check = steps => scorePlan(plan(steps), expected);
  assert.equal(check([top, rate]).passed, true);
  const bridge = step({ id: 'm', metric: 'orders_count', depends_on: ['a'] });
  assert.equal(check([top, bridge, { ...rate, depends_on: ['m'] }]).passed, true); // transitive dependency, extra step within the limit
  assert.equal(check([top, { ...rate, depends_on: [] }]).checks.dependencies, false);
  assert.equal(check([top, { ...rate, filters: [] }]).checks.required, false);
  assert.equal(check([{ ...top, top_n: 3 }, rate]).checks.required, false);
  assert.equal(check([top, { ...rate, dimensions: ['product', 'channel'] }]).checks.forbidden, false);
  assert.equal(check([top, bridge, { ...bridge, id: 'n' }, rate]).checks.step_count, false);
  const either = { decision: 'plan', require_any: [{ patterns: [{ metric: 'subscribers', as_of_date: '2025-12-31', compare: 'year_over_year' }] },
    { patterns: [{ metric: 'subscribers', as_of_date: '2025-12-31' }, { metric: 'subscribers', as_of_date: '2024-12-31' }] }] };
  assert.equal(scorePlan(plan([step({ metric: 'subscribers', as_of_date: '2025-12-31' }), step({ id: 't', metric: 'subscribers', as_of_date: '2024-12-31' })]), either).passed, true);
  assert.equal(scorePlan(plan([step({ metric: 'subscribers', as_of_date: '2025-12-31' })]), either).passed, false);
  const built = referenceDecision(expected);
  assert.equal(scorePlan(parseDecision2(built.name, built.args, suite.vocabulary), expected).passed, true);
  assert.throws(() => scorePlan(plan([top]), { decision: 'plan', require: [{ sql: 'x' }] }), { message: 'invalid_contract' });
});

test('a pattern that names a series grain is matched literally', () => {
  const june = { lower: '2026-06-01', upper: '2026-07-01' }, plan = steps => ({ name: 'plan', args: { steps } });
  const step = o => ({ id: 's', metric: 'orders_count', grain: 'scalar', dimensions: [], period: june, fiscal: null, as_of_date: null, compare: 'none', top_n: null, filters: [], derive: null, cohort: null, depends_on: [], ...o });
  const monthly = step({ grain: 'month' });
  // One monthly bucket over exactly that month is a monthly step, and it still counts as one value.
  assert.equal(scorePlan(plan([monthly]), { decision: 'plan', require: [{ metric: 'orders_count', grain: 'month' }] }).passed, true);
  assert.equal(scorePlan(plan([monthly]), { decision: 'plan', require: [{ metric: 'orders_count', grain: 'scalar' }] }).passed, true);
  assert.equal(scorePlan(plan([step({})]), { decision: 'plan', require: [{ metric: 'orders_count', grain: 'month' }] }).checks.required, false);
  assert.equal(scorePlan(plan([monthly]), { decision: 'plan', require: [{ metric: 'orders_count' }], forbid: [{ grain: 'month' }] }).checks.forbidden, false);
});

test('a check shared by two oracles holds only when both hold', () => {
  const step = { id: 's', metric: 'orders_count', grain: 'scalar', dimensions: [], period: { lower: '2026-06-01', upper: '2026-07-01' }, fiscal: null, as_of_date: null, compare: 'none', top_n: null, filters: [], derive: null, cohort: null, depends_on: [] };
  const expected = { decision: 'plan', rubric: { min_steps: 2 }, require: [{ metric: 'orders_count' }] };
  const one = scorePlan({ name: 'plan', args: { steps: [step] } }, expected);
  assert.deepEqual([one.checks.step_count, one.checks.required, one.passed], [false, true, false]);
  assert.equal(scorePlan({ name: 'plan', args: { steps: [step, { ...step, id: 't', grain: 'week' }] } }, expected).passed, true);
});

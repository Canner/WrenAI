import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { admitVocabulary, parseDecision2, parseRoute, planSignals, plannerTools } from '../plan2.mjs';

const vocabulary = admitVocabulary(JSON.parse(readFileSync(new URL('../../eval/routing/fixtures/vocabulary.json', import.meta.url), 'utf8')));
const step = (overrides = {}) => ({ id: 's1', metric: 'orders_count', grain: 'scalar', dimensions: [],
  period: { lower: '2025-01-01', upper: '2026-01-01' }, fiscal: null, as_of_date: null, compare: 'none',
  top_n: null, filters: [], derive: null, cohort: null, depends_on: [], ...overrides });
const plan = (steps, overrides = {}) => ({ objective: 'Orders', request_kind: 'specified', presentation: 'local_answer', steps, ...overrides });
const rejects = (name, args) => assert.throws(() => parseDecision2(name, args, vocabulary), { message: 'invalid_contract' });

test('admits a multi-step plan and freezes it', () => {
  const decision = parseDecision2('plan', plan([step({ id: 'top', metric: 'units_sold', dimensions: ['product'], top_n: 5 }),
    step({ id: 'rate', metric: 'return_rate', grain: 'month', dimensions: ['product'], depends_on: ['top'] })]), vocabulary);
  assert.equal(decision.args.steps.length, 2);
  assert.ok(Object.isFrozen(decision.args.steps[1].depends_on));
});

test('rejects names the vocabulary did not advertise', () => {
  rejects('plan', plan([step({ metric: 'profit' })]));
  rejects('plan', plan([step({ dimensions: ['customer_email'] })]));
  rejects('plan', plan([step({ filters: ['region=west'] })]));
  rejects('plan', plan([step({ filters: ['region'] })]));
  rejects('plan', plan([step({ derive: 'forecast' })]));
});

test('rejects malformed periods and more than one time anchor', () => {
  rejects('plan', plan([step({ period: { lower: '2026-01-01', upper: '2025-01-01' } })]));
  rejects('plan', plan([step({ period: { lower: '2025-02-30', upper: '2025-03-01' } })]));
  rejects('plan', plan([step({ as_of_date: '2025-12-31' })]));
  rejects('plan', plan([step({ fiscal: 'FY2024-Q5', period: null })]));
  assert.equal(parseDecision2('plan', plan([step({ fiscal: 'FY2024-Q3', period: null })]), vocabulary).args.steps[0].fiscal, 'FY2024-Q3');
  assert.equal(parseDecision2('plan', plan([step({ period: null })]), vocabulary).args.steps[0].period, null);
});

test('dependencies may only point at earlier steps', () => {
  rejects('plan', plan([step({ depends_on: ['s1'] })]));
  rejects('plan', plan([step({ depends_on: ['later'] }), step({ id: 'later' })]));
  rejects('plan', plan([step(), step()]));
});

test('a step needs a metric, a derivation or a cohort', () => {
  rejects('plan', plan([step({ metric: null })]));
  parseDecision2('plan', plan([step({ metric: null, cohort: 'signup_month', period: null })]), vocabulary);
});

test('rejects unknown keys, empty plans and oversized plans', () => {
  rejects('plan', plan([{ ...step(), sql: 'select 1' }]));
  rejects('plan', plan([]));
  rejects('plan', plan(Array.from({ length: 9 }, (_, i) => step({ id: `s${i}` }))));
  rejects('plan', { ...plan([step()]), authorize_export: true });
  rejects('plan', plan([step()], { request_kind: 'urgent' }));
});

test('clarify and unsupported have strict shapes', () => {
  assert.equal(parseDecision2('clarify', { question: 'Which period?', missing: ['period'] }, vocabulary).name, 'clarify');
  rejects('clarify', { question: 'Which period?', missing: [] });
  rejects('clarify', { question: 'Which period?', missing: ['budget'] });
  assert.equal(parseDecision2('unsupported', { reason: 'Read-only.' }, vocabulary).name, 'unsupported');
  rejects('delete_orders', {});
});

test('routing decisions are a separate strict contract', () => {
  assert.equal(parseRoute('route_planning', { route: 'escalate', reason: 'dependent steps' }).args.route, 'escalate');
  assert.throws(() => parseRoute('route_planning', { route: 'cloud', reason: 'x' }), { message: 'invalid_contract' });
  assert.throws(() => parseRoute('plan', { route: 'local', reason: 'x' }), { message: 'invalid_contract' });
});

test('signals are computed from the plan, not asserted by the model', () => {
  const simple = planSignals(plan([step()]), vocabulary);
  assert.deepEqual({ n_steps: simple.n_steps, depends: simple.depends, derived: simple.derived, open_ended: simple.open_ended },
    { n_steps: 1, depends: false, derived: false, open_ended: false });
  const complex = planSignals(plan([step({ id: 'top', metric: 'units_sold', dimensions: ['product'], top_n: 5 }),
    step({ id: 'rate', metric: 'return_rate', grain: 'month', compare: 'year_over_year', depends_on: ['top'] })],
  { request_kind: 'open_ended' }), vocabulary);
  assert.deepEqual(complex, { n_steps: 2, n_metrics: 2, dimension: true, compare: true, top_n: true, derived: true,
    depends: true, fiscal: false, cohort: false, open_ended: true });
});

test('the tool schema enumerates exactly the vocabulary', () => {
  const tools = plannerTools(vocabulary), item = tools[0].function.parameters.properties.steps.items.properties;
  assert.deepEqual(tools.map(t => t.function.name), ['plan', 'clarify', 'unsupported']);
  assert.deepEqual(item.metric.anyOf[0].enum, vocabulary.metrics.map(m => m.id));
  assert.deepEqual(item.filters.items.enum, ['region=north', 'region=south']);
});

test('a vocabulary with duplicate or malformed entries is refused', () => {
  const copy = JSON.parse(JSON.stringify(vocabulary));
  assert.throws(() => admitVocabulary({ ...copy, metrics: [copy.metrics[0], copy.metrics[0]] }), { message: 'invalid_contract' });
  assert.throws(() => admitVocabulary({ ...copy, metrics: [{ ...copy.metrics[0], kind: 'estimate' }] }), { message: 'invalid_contract' });
  assert.throws(() => admitVocabulary({ ...copy, schema: [] }), { message: 'invalid_contract' });
});

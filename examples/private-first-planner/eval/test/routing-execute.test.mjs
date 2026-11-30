import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import * as execute from '../routing/execute.mjs';
const { stepQuestion, scoreAnswer } = execute;
import { fullStep } from '../routing/score.mjs';
import { admitVocabulary } from '../../planner/plan2.mjs';

const vocabulary = admitVocabulary(JSON.parse(await readFile(new URL('../routing/fixtures/vocabulary.json', import.meta.url), 'utf8')));
const metric = vocabulary.metrics[0].id, dimension = vocabulary.dimensions[0].id;
const table = (keys, rows) => ({ kind: 'table', columns: keys.map(key => ({ key })), rows: rows.map(r => Object.fromEntries(keys.map((k, i) => [k, r[i]]))) });

test('a scalar step is rendered with its period, filters and a one-value shape', () => {
  const question = stepQuestion(fullStep({ metric, period: ['2025-01-01', '2026-01-01'] }, 0), vocabulary);
  assert.match(question, new RegExp(`^Metric: ${metric} `));
  assert.match(question, /Period: 2025-01-01 inclusive to 2026-01-01 exclusive, UTC\./);
  assert.match(question, /Required shape: Exactly one row and one numeric column\./);
  assert.doesNotMatch(question, /Break down by|Ranking|Comparison|Derivation/);
});

test('breakdown, series grain and ranking each change the question', () => {
  const question = stepQuestion(fullStep({ metric, grain: 'month', dimensions: [dimension], period: ['2025-01-01', '2026-01-01'], top_n: 3 }, 0), vocabulary);
  assert.match(question, new RegExp(`Break down by: ${dimension}`));
  assert.match(question, /one value per calendar month/);
  assert.match(question, /only the top 3 rows/);
  assert.match(question, /One row per calendar month .* and /);
});

test('a step without a period says so instead of inventing one', () => {
  assert.match(stepQuestion(fullStep({ metric }, 0), vocabulary), /Period: none stated/);
  assert.match(stepQuestion(fullStep({ metric, as_of_date: '2025-12-31' }, 0), vocabulary), /As of: 2025-12-31/);
  assert.match(stepQuestion(fullStep({ metric, fiscal: 'FY2024-Q3' }, 0), vocabulary), /Fiscal period: FY2024-Q3/);
});

test('steps that need an earlier result or name no metric are not rendered', () => {
  assert.throws(() => stepQuestion(fullStep({ id: 's2', metric, depends_on: ['s1'] }, 1), vocabulary));
  assert.throws(() => stepQuestion(fullStep({ derive: vocabulary.derivations[0].id }, 0), vocabulary));
  assert.throws(() => stepQuestion(fullStep({ metric: 'not_in_vocabulary' }, 0), vocabulary));
  assert.throws(() => stepQuestion(fullStep({ cohort: vocabulary.cohorts[0].id }, 0), vocabulary));
  assert.match(stepQuestion(fullStep({ metric, grain: 'month', cohort: vocabulary.cohorts[0].id }, 0), vocabulary), new RegExp(`Cohort: ${vocabulary.cohorts[0].id}`));
});

test('a scalar answer is scored on its value within the tolerance', () => {
  const expected = { match: 'scalar', rows: [[100.5]], tolerance: { numeric: 0.01 } };
  assert.deepEqual(scoreAnswer(table(['a'], [[100.505]]), expected), { passed: true, checks: { table: true, value: true, shape: true } });
  assert.equal(scoreAnswer(table(['a'], [[100.6]]), expected).passed, false);
  assert.equal(scoreAnswer(table(['a'], [['100.50']]), expected).passed, true);
  assert.equal(scoreAnswer(table(['a'], [[100.5], [100.5]]), expected).passed, false);
  assert.deepEqual(scoreAnswer(table(['a', 'b'], [[7, 100.5]]), expected).checks, { table: true, value: true, shape: false });
  assert.equal(scoreAnswer({ kind: 'text', text: '100.5' }, expected).passed, false);
});

test('set answers ignore row order and column names but not column positions; ordered answers do not ignore order', () => {
  const rows = [['Google', 5], ['Email', 3]];
  assert.equal(scoreAnswer(table(['x', 'y'], [['email', 3], ['google', 5]]), { match: 'set', rows }).passed, true);
  assert.equal(scoreAnswer(table(['x', 'y'], [[3, 'email'], [5, 'google']]), { match: 'set', rows }).passed, false);
  assert.equal(scoreAnswer(table(['x', 'y'], [['Email', 3], ['Google', 5]]), { match: 'ordered', rows }).passed, false);
  assert.equal(scoreAnswer(table(['x', 'y'], [['Google', 5], ['Email', 3]]), { match: 'ordered', rows }).passed, true);
  assert.equal(scoreAnswer(table(['x', 'y'], [['Google', 5], ['Email', 4]]), { match: 'set', rows }).passed, false);
  assert.deepEqual(scoreAnswer(table(['x', 'y'], [['Google', 5]]), { match: 'set', rows }).checks, { table: true, row_count: false, value: false });
  assert.equal(scoreAnswer(table(['x', 'y'], [['Google', 5], ['Google', 5]]), { match: 'set', rows: [['Google', 5], ['Google', 5]] }).passed, true);
  assert.equal(scoreAnswer(table(['x', 'y'], [['Google', 5], ['Email', 3]]), { match: 'set', rows: [['Google', 5], ['Google', 5]] }).passed, false);
});

test('a bucket label matches as a date or as the midnight timestamp of that day', () => {
  const expected = { match: 'ordered', rows: [['2025-01-01', 10], ['2025-02-01', 20]] };
  assert.equal(scoreAnswer(table(['m', 'v'], [['2025-01-01T00:00:00', 10], ['2025-02-01 00:00:00', 20]]), expected).passed, true);
  assert.equal(scoreAnswer(table(['m', 'v'], [['2025-01-01', 10], ['2025-03-01', 20]]), expected).passed, false);
  assert.equal(scoreAnswer(table(['m', 'v'], [['2025-01-01T08:00:00', 10], ['2025-02-01', 20]]), expected).passed, false);
});

test('a ratio is accepted at a declared alternative scale, with the tolerance scaled alike, and not otherwise', () => {
  const rows = [['2025-01-01', 1.5], ['2025-02-01', 2.5]];
  const fraction = table(['m', 'v'], [['2025-01-01', 0.015], ['2025-02-01', 0.025]]);
  assert.equal(scoreAnswer(fraction, { match: 'ordered', rows }).passed, false);
  assert.equal(scoreAnswer(fraction, { match: 'ordered', rows, scales: [1, 0.01] }).passed, true);
  assert.equal(scoreAnswer(table(['m', 'v'], [['2025-01-01', 0.015], ['2025-02-01', 2.5]]), { match: 'ordered', rows, scales: [1, 0.01] }).passed, false);
  assert.equal(scoreAnswer(table(['m', 'v'], [['2025-01-01', 0.0159], ['2025-02-01', 0.025]]), { match: 'ordered', rows, tolerance: { numeric: 0.05 }, scales: [1, 0.01] }).passed, false);
  assert.equal(scoreAnswer(table(['m', 'v'], [['2025-01-01', 0.0154], ['2025-02-01', 0.025]]), { match: 'ordered', rows, tolerance: { numeric: 0.05 }, scales: [1, 0.01] }).passed, true);
});

test('a scalar passes only as exactly one row and one column', () => {
  const expected = { match: 'scalar', rows: [[100.5]], tolerance: { numeric: 0.01 } };
  assert.equal(scoreAnswer(table(['a', 'b'], [[7, 100.5]]), expected).passed, false);
  assert.equal(scoreAnswer(table(['a', 'b'], [[100.5, 7]]), expected).passed, false);
  assert.equal(scoreAnswer(table(['a'], [[100.5], [3]]), expected).passed, false);
  assert.equal(scoreAnswer(table(['a'], [[100.5]]), expected).passed, true);
});

test('table cells are matched by column position, and the column count must equal the expected width', () => {
  const rows = [['2025-01-01', 120, 100], ['2025-04-01', 130, 90]];
  assert.equal(scoreAnswer(table(['q', 'cur', 'prev'], [['2025-01-01', 120, 100], ['2025-04-01', 130, 90]]), { match: 'ordered', rows }).passed, true);
  assert.equal(scoreAnswer(table(['q', 'cur', 'prev'], [['2025-01-01', 100, 120], ['2025-04-01', 90, 130]]), { match: 'ordered', rows }).passed, false);
  assert.equal(scoreAnswer(table(['q', 'cur', 'prev'], [['2025-04-01', 90, 130], ['2025-01-01', 100, 120]]), { match: 'set', rows }).passed, false);
  assert.equal(scoreAnswer(table(['q', 'cur', 'prev', 'n'], [['2025-01-01', 120, 100, 1], ['2025-04-01', 130, 90, 1]]), { match: 'ordered', rows }).passed, false);
  assert.equal(scoreAnswer(table(['v', 'q'], [[5, 'Google'], [3, 'Email']]), { match: 'ordered', rows: [['Google', 5], ['Email', 3]] }).passed, false);
});

test('mean reduction never passes a series; it only reports whether the evaluator-computed mean would match', () => {
  const expected = { match: 'scalar', rows: [[20]] }, series = table(['month', 'v'], [['2025-01-01', 10], ['2025-02-01', 30]]);
  assert.deepEqual(scoreAnswer(series, expected, { reduce: 'mean' }), { passed: false, checks: { table: true, value: false, shape: false, evaluator_derived_would_match: true } });
  assert.equal(scoreAnswer(table(['v'], [[10], [31]]), expected, { reduce: 'mean' }).checks.evaluator_derived_would_match, false);
  assert.equal(scoreAnswer(table(['v', 'w'], [[10, 1], [30, 1]]), expected, { reduce: 'mean' }).checks.evaluator_derived_would_match, false);
  assert.equal(scoreAnswer(series, expected).passed, false);
  assert.equal(scoreAnswer(table(['v'], [[20]]), expected, { reduce: 'mean' }).passed, true);
});

test('a plan matches only when every step matches; an unexecuted step leaves it incomplete', () => {
  const { scorePlan } = execute;
  assert.deepEqual(scorePlan(['match', 'match']), { outcome: 'match', passed: true, matched: 2, steps: 2 });
  assert.equal(scorePlan(['match', 'wrong']).outcome, 'wrong_answer');
  assert.equal(scorePlan(['match', 'wrong']).passed, false);
  assert.equal(scorePlan(['match', 'not_executed']).outcome, 'incomplete');
  assert.equal(scorePlan(['match', 'not_executed']).passed, false);
  assert.equal(scorePlan(['not_executed']).outcome, 'not_executed');
  assert.equal(scorePlan([]).passed, false);
  assert.equal(scorePlan(['match', 'worker_failed']).outcome, 'worker_failed');
  assert.equal(scorePlan(['wrong', 'missing']).outcome, 'missing');
  assert.throws(() => scorePlan(['pass']));
});

test('every multi-column shape states its column order', () => {
  const series = stepQuestion(fullStep({ metric, grain: 'month', dimensions: [dimension], period: ['2025-01-01', '2026-01-01'] }, 0), vocabulary);
  assert.match(series, new RegExp(`Columns in this order: 1\\) the calendar month bucket start date, 2\\) ${dimension} .*, 3\\) the metric value\\.`));
  const compare = stepQuestion(fullStep({ metric, grain: 'quarter', compare: 'year_over_year', period: ['2025-01-01', '2026-01-01'] }, 0), vocabulary);
  assert.match(compare, /Columns in this order: 1\) the calendar quarter bucket start date, 2\) the metric value, 3\) the comparison period's metric value\./);
  const scalarCompare = stepQuestion(fullStep({ metric, compare: 'year_over_year', period: ['2025-01-01', '2026-01-01'] }, 0), vocabulary);
  assert.match(scalarCompare, /Required shape: Exactly one row\. Columns in this order: 1\) the metric value, 2\) the comparison period's metric value\./);
  assert.doesNotMatch(stepQuestion(fullStep({ metric, period: ['2025-01-01', '2026-01-01'] }, 0), vocabulary), /Columns in this order/);
});

const bindingsJson = JSON.parse(await readFile(new URL('../routing/fixtures/filter-bindings.json', import.meta.url), 'utf8'));
const admitBindings = value => execute.admitFilterBindings(value, vocabulary);
const north = 'region=north', overridden = bindingsJson.bindings[0].overrides.default;

test('filter bindings are admitted only in their exact shape, once per filter value, for advertised filter values', () => {
  assert.equal(admitBindings(bindingsJson).bindings.length, 1);
  const one = bindingsJson.bindings[0], { overrides, ...plainBinding } = one;
  assert.equal(admitBindings({ bindings: [plainBinding] }).bindings.length, 1);
  for (const bad of [
    {}, { bindings: [] , extra: 1 }, { bindings: {} },
    { bindings: [{ ...one, note: 'x' }] },
    { bindings: [{ ...one, overrides: { ...overrides, why: 'x' } }] },
    { bindings: [{ ...one, overrides: { ...overrides, mode: 'ignore' } }] },
    { bindings: [{ ...one, overrides: { mode: 'invert' } }] },
    { bindings: [{ ...one, constraint: '' }] },
    { bindings: [{ ...one, constraint: 'two\nlines' }] },
    { bindings: [one, one] },
    { bindings: [{ ...one, value: 'east' }] },
    { bindings: [{ ...one, filter: 'country' }] },
  ]) assert.throws(() => admitBindings(bad), undefined, JSON.stringify(bad));
});

test('an overriding filter is stated as an explicit override and its default is not also prescribed', () => {
  const bindings = admitBindings(bindingsJson);
  const question = stepQuestion(fullStep({ metric, filters: [north], period: ['2025-01-01', '2026-01-01'] }, 0), vocabulary, bindings);
  assert.match(question, /^Filters: Only rows from the north region\.$/m);
  assert.match(question, new RegExp(`^Override: "Only rows from the north region" inverts the declared default ${overridden}\\. Do not apply ${overridden};`, 'm'));
  assert.match(question, new RegExp(`^Use the project definition of the metric and its other declared defaults; do not apply ${overridden}, which this request overrides\\.`, 'm'));
  assert.doesNotMatch(question, /declared defaults of the metric/);
  assert.doesNotMatch(question, /region=north/);
  const lines = question.split('\n');
  assert.ok(lines.findIndex(l => l.startsWith('Override:')) > lines.findIndex(l => l.startsWith('Metric:')));
});

test('a non-overriding bound filter is rendered as its constraint and keeps every declared default', () => {
  const bindings = admitBindings({ bindings: [{ filter: 'region', value: 'south', constraint: 'Only rows from the south region.' }] });
  const question = stepQuestion(fullStep({ metric, filters: ['region=south'] }, 0), vocabulary, bindings);
  assert.match(question, /^Filters: Only rows from the south region\.$/m);
  assert.doesNotMatch(question, /Override:/);
  assert.match(question, /Use the project definition and declared defaults of the metric\./);
});

test('a filter value without a binding is not rendered as a bare token', () => {
  const bindings = admitBindings(bindingsJson);
  assert.throws(() => stepQuestion(fullStep({ metric, filters: ['region=south'] }, 0), vocabulary, bindings));
  assert.throws(() => stepQuestion(fullStep({ metric, filters: [north] }, 0), vocabulary));
});

test('a step without filters renders the same text with or without bindings', () => {
  const step = fullStep({ metric: 'orders_count', grain: 'month', dimensions: ['channel'], compare: 'year_over_year', period: ['2025-01-01', '2026-01-01'] }, 0);
  const text = "Metric: orders_count (Orders). Count of orders placed in the period.\nPeriod: 2025-01-01 inclusive to 2026-01-01 exclusive, UTC.\nGrain: one value per calendar month.\nBreak down by: channel (Marketing channel).\nFilters: none beyond the project declared defaults.\nComparison: year_over_year; also return the comparison period's value.\nRequired shape: One row per calendar month (UTC, native date of the bucket start) and channel (Marketing channel), with one numeric column for the metric. Columns in this order: 1) the calendar month bucket start date, 2) channel (Marketing channel), 3) the metric value, 4) the comparison period's metric value.\nUse the project definition and declared defaults of the metric. Execute only this retrieval step.";
  assert.equal(stepQuestion(step, vocabulary), text);
  assert.equal(stepQuestion(step, vocabulary, admitBindings(bindingsJson)), text);
});

test('the scope check flags a default reported as applied when the request overrides it, and never reports an unconfirmed filter as ok', () => {
  const { checkScope } = execute, bindings = admitBindings(bindingsJson);
  const step = fullStep({ metric, filters: [north] }, 0);
  const evidence = result => ({ checks_summary: 'all_satisfied', checks: { [overridden]: result, 'other-default': { applicable: true, result: 'satisfied' } },
    observed: { filters: [{ column: 'sales.region', operator: '=' }] } });
  assert.deepEqual(checkScope(step, bindings, evidence({ applicable: true, result: 'satisfied' })), { outcome: 'mismatch',
    filters: [{ filter: north, outcome: 'mismatch', default: overridden, reason: `the request inverts ${overridden}, but evidence reports ${overridden} applied and satisfied` }] });
  assert.equal(checkScope(step, bindings, evidence({ applicable: false, result: 'not_applicable' })).outcome, 'unverifiable');
  assert.equal(checkScope(step, bindings, evidence({ applicable: true, result: 'violated' })).outcome, 'unverifiable');
  assert.equal(checkScope(step, bindings, { checks: {} }).outcome, 'unverifiable');
  assert.equal(checkScope(step, bindings, null).outcome, 'unverifiable');
  assert.equal(checkScope(fullStep({ metric, filters: ['region=south'] }, 0), bindings, evidence({ applicable: true, result: 'satisfied' })).filters[0].reason, 'no binding for this filter value');
  assert.deepEqual(checkScope(fullStep({ metric }, 0), bindings, evidence({ applicable: true, result: 'satisfied' })), { outcome: 'ok', filters: [] });
});

test('a plan with a step whose applied scope contradicts its filters is not a match', () => {
  assert.equal(execute.scorePlan(['match', 'scope_mismatch']).outcome, 'scope_mismatch');
  assert.equal(execute.scorePlan(['scope_mismatch']).passed, false);
});

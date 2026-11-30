import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { stepQuestion, scoreAnswer } from '../routing/execute.mjs';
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

test('mean reduction accepts a series only when asked and only with one number per row', () => {
  const expected = { match: 'scalar', rows: [[20]] }, series = table(['month', 'v'], [['2025-01-01', 10], ['2025-02-01', 30]]);
  assert.equal(scoreAnswer(series, expected).passed, false);
  assert.equal(scoreAnswer(series, expected, { reduce: 'mean' }).passed, true);
  assert.equal(scoreAnswer(table(['v', 'w'], [[10, 1], [30, 1]]), expected, { reduce: 'mean' }).passed, false);
  assert.equal(scoreAnswer(table(['v'], [[20]]), expected, { reduce: 'mean' }).passed, true);
});

test('set answers ignore order and column names; ordered answers do not ignore order', () => {
  const rows = [['Google', 5], ['Email', 3]];
  assert.equal(scoreAnswer(table(['x', 'y'], [[3, 'email'], [5, 'google']]), { match: 'set', rows }).passed, true);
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

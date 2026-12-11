// A reproducible, synthetic execution gate, separate from historical/live model scores.
import { mkdir, readFile, writeFile } from 'node:fs/promises';
import { join, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { digest, requireThat } from '../../contracts.mjs';
import { decisionContract } from '../../planner/plan2.mjs';
import { fullStep } from './score.mjs';
import { scoreExecution } from './execute.mjs';
import { executePlan, executionContract } from './plan-runtime.mjs';

const table = (keys, rows) => ({ kind: 'table', columns: keys.map(key => ({ key })),
  rows: rows.map(row => Object.fromEntries(keys.map((key, i) => [key, row[i]]))) });
const months = Array.from({ length: 12 }, (_, i) => [`2025-${String(i + 1).padStart(2, '0')}-01`, 100 + 10 * i]);
const products = [['A', 42], ['B', 21]];
const vocabulary = { metrics: [{ id: 'mrr', name: 'MRR', definition: 'Synthetic recurring revenue at each month end.', kind: 'point_in_time' }],
  dimensions: [{ id: 'product', name: 'Product' }], filters: [], cohorts: [],
  derivations: [{ id: 'mean', name: 'Arithmetic mean of all returned bucket values. NULL/empty inputs are unsupported.' }] };
const source = fullStep({ id: 'months', metric: 'mrr', grain: 'month', period: ['2025-01-01', '2026-01-01'] }, 0);
const mean = fullStep({ id: 'average', derive: 'mean', depends_on: ['months'] }, 1);
const top = { ...source, id: 'top', grain: 'scalar', dimensions: ['product'], top_n: 2 };
const trend = { ...source, id: 'trend', dimensions: ['product'], depends_on: ['top'] };
const decision = steps => ({ name: 'plan', args: { objective: 'Synthetic execution regression.', request_kind: 'specified',
  presentation: 'local_answer', steps } });
const expectedMean = { months: { match: 'ordered', rows: months }, average: { match: 'scalar', rows: [[155]] } };
const cases = [
  { id: 'monthly-mean', decision: decision([source, mean]), expected: expectedMean,
    statuses: ['completed', 'completed'], status: 'completed', passed: true },
  { id: 'dependent-members', decision: decision([top, trend]), expected: { top: { match: 'ordered', rows: products } },
    statuses: ['completed', 'unsupported'], status: 'unsupported', passed: false },
  { id: 'failed-source', decision: decision([source, mean]), expected: expectedMean,
    statuses: ['failed', 'blocked'], status: 'failed', passed: false },
  { id: 'wrong-source-shape', decision: decision([source, mean]), expected: expectedMean,
    statuses: ['failed', 'blocked'], status: 'failed', passed: false },
];

export async function runScriptedExecution({ out }) {
  requireThat(Number(process.versions.node.split('.')[0]) >= 22);
  const sources = Object.fromEntries(await Promise.all(['plan-runtime.mjs', 'execute.mjs', 'execute-scripted.mjs', 'score.mjs',
    '../../planner/plan2.mjs', '../../contracts.mjs'].map(async path => [path, digest(await readFile(new URL(path, import.meta.url), 'utf8'))])));
  const environment = { worker_profile: 'synthetic-scripted-table/1', worker_contract: 'scripted-table/1',
    runtime: `node:${process.version}`, data_version: digest({ months, products }) };
  await mkdir(out, { mode: 0o700 }); // Never replace an old, partial or failed run.
  const write = (name, value) => writeFile(join(out, name), JSON.stringify(value, null, 2) + '\n', { flag: 'wx', mode: 0o600 });
  await write('manifest.json', { version: 'planner-execution-run/1', mode: 'scripted', product_path: false,
    model_quality_measured: false, decision_contract: decisionContract, execution_contract: executionContract,
    environment, sources, cases_digest: digest(cases), vocabulary_digest: digest(vocabulary) });
  const records = [];
  for (const item of cases) {
    let calls = 0;
    // The worker has synthetic source rows, not the hidden expected mean or score. No model/DB calls.
    const worker = async ({ step }) => {
      calls++;
      if (item.id === 'failed-source') return { status: 'failed', code: 'unsupported_query', sub_code: 'unresolved_column' };
      const result = item.id === 'wrong-source-shape' ? table(['value'], [[100]])
        : step.id === 'top' ? table(['product', 'value'], products) : table(['month', 'value'], months);
      return { status: 'completed', result, result_ref: `synthetic:${item.id}`, evidence_ref: `synthetic-evidence:${item.id}` };
    };
    const execution = await executePlan({ decision: item.decision, vocabulary, environment, worker,
      derivationBindings: [{ id: 'mean', operator: 'arithmetic_mean' }] });
    const score = scoreExecution(execution, item.expected);
    const contractPassed = execution.status === item.status && score.passed === item.passed && calls === 1
      && digest(execution.trace.map(t => t.status)) === digest(item.statuses);
    const record = { case_id: item.id, execution, score, worker_calls: calls, contract_passed: contractPassed };
    records.push(record); await write(`${item.id}.json`, record);
  }
  const summary = { version: 'planner-execution-summary/1', mode: 'scripted', product_path: false,
    model_quality_measured: false, cases: records.length, passed: records.every(r => r.contract_passed),
    // A negative case passes its refusal contract while remaining an unsuccessful execution/answer.
    records: records.map(r => ({ case_id: r.case_id, status: r.execution.status,
      answer_passed: r.score.passed, contract_passed: r.contract_passed })) };
  await write('summary.json', summary);
  return { summary, records };
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  Promise.resolve().then(async () => {
    requireThat(process.argv.length === 3);
    const { summary } = await runScriptedExecution({ out: resolve(process.argv[2]) });
    console.log(JSON.stringify(summary));
    if (!summary.passed) process.exitCode = 1;
  }).catch(error => { console.error(error.message); process.exitCode = 1; });
}

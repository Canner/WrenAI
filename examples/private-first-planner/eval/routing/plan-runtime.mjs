// Opt-in planner-decision/2 execution. No oracle, provider discovery or SQL shortcut.
import { randomUUID } from 'node:crypto';
import { digest, immutable, requireThat } from '../../contracts.mjs';
import { admitVocabulary, parseDecision2 } from '../../planner/plan2.mjs';
import { admitFilterBindings, stepQuestion } from './execute.mjs';

export const executionContract = 'planner-execution/1';
const environmentKeys = ['worker_profile', 'worker_contract', 'runtime', 'data_version'];
const same = (a, b) => digest(a) === digest(b);
const numeric = v => typeof v === 'number' && Number.isFinite(v);
const bucket = v => {
  if (typeof v !== 'string' || !/^\d{4}-\d{2}-\d{2}(?:[T ]00:00:00(?:\.0+)?Z?)?$/.test(v)) return null;
  const day = v.slice(0, 10), ms = Date.parse(day);
  return Number.isFinite(ms) && new Date(ms).toISOString().slice(0, 10) === day ? day : null;
};
const scopeOf = step => Object.fromEntries(['metric', 'grain', 'dimensions', 'period', 'fiscal', 'as_of_date',
  'compare', 'top_n', 'filters', 'cohort'].map(key => [key, step[key]]));
const isBucketStart = (value, grain) => {
  const day = bucket(value);
  if (!day) return false;
  const date = new Date(day);
  if (grain === 'week') return date.getUTCDay() === 1;
  if (['month', 'quarter', 'year'].includes(grain) && date.getUTCDate() !== 1) return false;
  if (grain === 'quarter') return date.getUTCMonth() % 3 === 0;
  if (grain === 'year') return date.getUTCMonth() === 0;
  return true;
};

// Admission checks shape only, not metric truth or source authorization. Those still belong to Wren and
// the separate scorer. NULL is retained, never converted to zero or silently omitted from a mean.
function tableMatches(result, step) {
  if (result?.kind !== 'table' || !Array.isArray(result.columns) || !Array.isArray(result.rows)) return false;
  const keys = result.columns.map(c => c?.key), series = step.grain !== 'scalar';
  const width = Number(series) + step.dimensions.length + 1 + Number(step.compare !== 'none');
  if (keys.length !== width || new Set(keys).size !== width || keys.some(k => typeof k !== 'string' || !k)) return false;
  if (!series && !step.dimensions.length && result.rows.length !== 1) return false;
  if (step.top_n !== null && result.rows.length > step.top_n) return false;
  return result.rows.every(row => row && Object.keys(row).length === width && keys.every(k => Object.hasOwn(row, k))
    && (!series || isBucketStart(row[keys[0]], step.grain))
    && keys.slice(Number(series) + step.dimensions.length).every(k => row[k] === null || numeric(row[k])));
}

function meanShape(step, source) {
  return step.depends_on.length === 1 && step.grain === 'scalar' && !step.dimensions.length
    && step.compare === 'none' && step.top_n === null && step.cohort === null
    && step.fiscal === null && step.as_of_date === null
    && (step.metric === null || step.metric === source.metric)
    && (step.period === null || same(step.period, source.period))
    && (!step.filters.length || same(step.filters, source.filters))
    && source.metric !== null && source.derive === null && source.grain !== 'scalar'
    && !source.dimensions.length && source.compare === 'none' && source.top_n === null && source.cohort === null;
}

export async function executePlan({ decision, vocabulary, worker, environment, filterBindings = null,
  derivationBindings = [], signal }) {
  vocabulary = admitVocabulary(vocabulary);
  decision = parseDecision2(decision.name, decision.args, vocabulary);
  requireThat(decision.name === 'plan' && typeof worker === 'function');
  requireThat(environment && Object.keys(environment).length === environmentKeys.length
    && environmentKeys.every(k => typeof environment[k] === 'string' && environment[k].length > 0));
  if (filterBindings !== null) filterBindings = admitFilterBindings(filterBindings, vocabulary);
  requireThat(Array.isArray(derivationBindings) && new Set(derivationBindings.map(b => b.id)).size === derivationBindings.length);
  for (const binding of derivationBindings) requireThat(Object.keys(binding).sort().join(',') === 'id,operator'
    && vocabulary.derivations.some(d => d.id === binding.id) && binding.operator === 'arithmetic_mean');
  // Freeze operator-owned bindings before the first await. A worker cannot mutate the remaining plan.
  ({ environment, filterBindings, derivationBindings } = immutable({ environment, filterBindings, derivationBindings }));
  const trace = [], byId = new Map(), steps = decision.args.steps;
  for (const step of steps) {
    const item = { step_id: step.id, depends_on: step.depends_on, status: null, reason: null,
      request: null, requested_scope: scopeOf(step), effective_scope: null, worker_response: null,
      result: null, result_ref: null, evidence_ref: null };
    const dependencies = step.depends_on.map(id => byId.get(id));
    if (signal?.aborted) { item.status = 'cancelled'; item.reason = 'cancelled'; }
    else if (dependencies.some(d => d.status !== 'completed')) {
      item.status = 'blocked'; item.reason = 'dependency_not_completed';
    } else if (step.derive !== null) {
      const binding = derivationBindings.find(b => b.id === step.derive);
      const source = steps.find(s => s.id === step.depends_on[0]);
      if (!binding || !source || !meanShape(step, source)) {
        item.status = 'unsupported'; item.reason = 'unsupported_derivation';
      } else {
        const input = dependencies[0], keys = input.result.columns.map(c => c.key), rows = input.result.rows;
        const dates = rows.map(r => bucket(r[keys[0]])), values = rows.map(r => r[keys[1]]);
        item.request = { operation: binding.operator, input_step: source.id, input_digest: digest(input.result) };
        item.requested_scope = { ...scopeOf(source), grain: 'scalar' };
        item.effective_scope = input.effective_scope ? { ...input.effective_scope, grain: 'scalar' } : null;
        if (!values.length || !values.every(numeric) || new Set(dates).size !== dates.length) {
          item.status = 'unsupported'; item.reason = 'mean_requires_nonempty_unique_numeric_buckets';
        } else {
          // Divide before summing to avoid an intermediate overflow for finite inputs.
          const value = values.reduce((sum, v) => sum + v / values.length, 0);
          if (!Number.isFinite(value)) { item.status = 'failed'; item.reason = 'nonfinite_derivation'; }
          else {
            item.status = 'completed'; item.result_ref = `derived:${step.id}:${digest(input.result)}`;
            item.result = { kind: 'table', columns: [{ key: 'c1' }], rows: [{ c1: value }] };
          }
        }
      }
    } else if (step.depends_on.length || step.metric === null) {
      item.status = 'unsupported'; item.reason = 'dependent_retrieval_not_supported';
    } else {
      let question;
      try { question = stepQuestion(step, vocabulary, filterBindings); }
      catch { item.status = 'unsupported'; item.reason = 'unrenderable_step'; }
      if (question !== undefined) {
        item.request = { request_id: randomUUID(), question, step };
        try {
          const response = immutable(await worker(immutable(item.request), { signal }));
          if (!signal?.aborted) item.worker_response = response;
          if (signal?.aborted) { item.status = 'cancelled'; item.reason = 'cancelled'; }
          else if (response?.status === 'completed' && tableMatches(response.result, step)
            && typeof response.result_ref === 'string' && response.result_ref.length > 0
            && typeof response.evidence_ref === 'string' && response.evidence_ref.length > 0) {
            item.status = 'completed'; item.result = response.result;
            item.result_ref = response.result_ref; item.evidence_ref = response.evidence_ref;
            // A question does not prove applied scope. Only the trusted local adapter may report it.
            item.effective_scope = response.effective_scope && typeof response.effective_scope === 'object'
              && !Array.isArray(response.effective_scope) ? response.effective_scope : null;
          } else {
            item.status = response?.status === 'needs_clarification' ? 'needs_clarification'
              : response?.status === 'unsupported' ? 'unsupported' : 'failed';
            item.reason = response?.status === 'completed' ? 'invalid_result' : 'worker_not_completed';
          }
        } catch { item.status = signal?.aborted ? 'cancelled' : 'failed'; item.reason = 'worker_failed'; }
      }
    }
    const saved = immutable(item); trace.push(saved); byId.set(step.id, saved);
  }
  const has = status => trace.some(t => t.status === status);
  const status = trace.every(t => t.status === 'completed') ? 'completed'
    : has('cancelled') ? 'cancelled' : has('failed') ? 'failed'
    : has('needs_clarification') ? 'needs_clarification' : has('unsupported') ? 'unsupported' : 'incomplete';
  return immutable({ version: executionContract, status, decision, environment,
    vocabulary_digest: digest(vocabulary), filter_bindings_digest: digest(filterBindings),
    derivation_bindings: derivationBindings, trace,
    // A partial plan never supplies a final answer. Completed intermediate results remain in the private trace.
    result: status === 'completed' ? trace.at(-1).result : null });
}

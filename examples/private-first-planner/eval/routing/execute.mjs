// Turns one planner-decision/2 step into the natural-language task a data worker receives, and scores
// the returned table against an evaluator-only expected result. The expected result never reaches a model.
import { immutable, requireThat } from '../../contracts.mjs';

const named = (list, id) => { const item = list.find(x => x.id === id); requireThat(item); return item.name ? `${id} (${item.name})` : id; };
const isId = x => typeof x === 'string' && /^[a-z][a-z0-9_]{0,63}$/.test(x);
const isDefaultId = x => typeof x === 'string' && /^[a-z][a-z0-9_-]{0,63}$/.test(x);
const isText = x => typeof x === 'string' && x.trim().length > 0 && x.length <= 512 && !x.includes('\n');
const plain = x => x && Object.getPrototypeOf(x) === Object.prototype;
const exact = (value, keys) => requireThat(plain(value) && Object.keys(value).length === keys.length && keys.every(k => Object.hasOwn(value, k)));

// Evaluator-side meaning of each planner filter value. The planner vocabulary names a filter value only; a binding
// states the constraint the data worker receives and, when the value overrides a declared project default, which
// default (by the id the worker's evidence reports) and whether it inverts or suspends it, and optionally the boolean
// predicate the filter requires in executed SQL (see checkScope). Bindings never reach the
// planner. A filter value without a binding cannot be rendered.
export const overrideModes = Object.freeze(['invert', 'suspend']);
export function admitFilterBindings(value, vocabulary = null) {
  exact(value, ['bindings']); requireThat(Array.isArray(value.bindings));
  const seen = new Set();
  for (const binding of value.bindings) {
    requireThat(plain(binding));
    exact(binding, ['filter', 'value', 'constraint', ...['overrides', 'predicate'].filter(k => Object.hasOwn(binding, k))]);
    requireThat(isId(binding.filter) && isId(binding.value) && isText(binding.constraint));
    if (binding.overrides) {
      exact(binding.overrides, ['default', 'mode']);
      requireThat(isDefaultId(binding.overrides.default) && overrideModes.includes(binding.overrides.mode));
    }
    if (Object.hasOwn(binding, 'predicate')) {
      exact(binding.predicate, ['column', 'equals']);
      const [model, column, ...rest] = typeof binding.predicate.column === 'string' ? binding.predicate.column.split('.') : [];
      requireThat(isId(model) && isId(column) && rest.length === 0 && typeof binding.predicate.equals === 'boolean');
    }
    const key = `${binding.filter}=${binding.value}`; requireThat(!seen.has(key)); seen.add(key);
    if (vocabulary) requireThat(vocabulary.filters.some(f => f.id === binding.filter && f.values.includes(binding.value)));
  }
  return immutable(value);
}
const bindingOf = (bindings, filter) => {
  const [id, value] = filter.split('=');
  return bindings?.bindings.find(b => b.filter === id && b.value === value) ?? null;
};

// Only a step that names a metric and stands alone is a single retrieval. A step with no metric, or one
// that builds on another step, needs the earlier result and is not rendered here. Each requested filter is rendered
// from its binding (admitFilterBindings); a filter without one throws rather than reach the worker as a bare token.
export function stepQuestion(step, vocabulary, bindings = null) {
  const metric = vocabulary.metrics.find(m => m.id === step.metric);
  requireThat(metric && step.depends_on.length === 0);
  const bound = step.filters.map(filter => { const binding = bindingOf(bindings, filter); requireThat(binding); return binding; });
  const overrides = bound.filter(b => b.overrides);
  const dimensions = step.dimensions.map(id => named(vocabulary.dimensions, id));
  const when = step.period ? `Period: ${step.period.lower} inclusive to ${step.period.upper} exclusive, UTC.`
    : step.fiscal ? `Fiscal period: ${step.fiscal}, by the project's fiscal calendar.`
    : step.as_of_date ? `As of: ${step.as_of_date} (the point-in-time value on that date).`
    : 'Period: none stated. Use the current state or all available data, as the metric definition implies.';
  const per = [...(step.grain === 'scalar' ? [] : [`calendar ${step.grain} (UTC, native date of the bucket start)`]), ...dimensions];
  // Answers are scored by column position, so every multi-column shape names its column order.
  const columns = [...(step.grain === 'scalar' ? [] : [`the calendar ${step.grain} bucket start date`]), ...dimensions,
    `the metric value`, ...(step.compare !== 'none' ? ["the comparison period's metric value"] : [])];
  const order = columns.length > 1 ? ` Columns in this order: ${columns.map((c, i) => `${i + 1}) ${c}`).join(', ')}.` : '';
  const shape = step.derive ? 'Return only the derived result.'
    : per.length ? `One row per ${per.join(' and ')}, with one numeric column for the metric.${order}`
    : columns.length > 1 ? `Exactly one row.${order}` : 'Exactly one row and one numeric column.';
  return [`Metric: ${metric.id} (${metric.name}). ${metric.definition}`, when,
    `Grain: ${step.grain === 'scalar' ? 'one value for the whole period' : `one value per calendar ${step.grain}`}.`,
    ...(dimensions.length ? [`Break down by: ${dimensions.join(', ')}.`] : []),
    ...(step.cohort ? [`Cohort: ${named(vocabulary.cohorts, step.cohort)}; the period selects the cohort, and each bucket is one cohort.`] : []),
    `Filters: ${bound.length ? bound.map(b => b.constraint.replace(/\.$/, '')).join('; ') : 'none beyond the project declared defaults'}.`,
    // An override is stated after the metric definition so it visibly wins over any default that definition mentions.
    ...overrides.map(b => `Override: "${b.constraint.replace(/\.$/, '')}" ${b.overrides.mode === 'invert' ? 'inverts' : 'suspends'} the declared default ${b.overrides.default}. `
      + `Do not apply ${b.overrides.default}; where the metric definition above describes that default, this filter replaces it.`),
    ...(step.compare !== 'none' ? [`Comparison: ${step.compare}; also return the comparison period's value.`] : []),
    ...(step.top_n ? [`Ranking: only the top ${step.top_n} rows by the metric, descending.`] : []),
    ...(step.derive ? [`Derivation: ${named(vocabulary.derivations, step.derive)}, computed over the values above.`] : []),
    `Required shape: ${shape}`,
    overrides.length ? `Use the project definition of the metric and its other declared defaults; do not apply ${overrides.map(b => b.overrides.default).join(', ')}, `
      + 'which this request overrides. Execute only this retrieval step.'
      : 'Use the project definition and declared defaults of the metric. Execute only this retrieval step.'].join('\n');
}

const number = value => typeof value === 'number' && Number.isFinite(value) ? value
  : typeof value === 'string' && /^-?\d+(\.\d+)?$/.test(value.trim()) ? Number(value) : null;
const day = /^(\d{4}-\d{2}-\d{2})(?:[T ]00:00:00(?:\.0+)?Z?)?$/;
// A date and the midnight timestamp of the same day are the same bucket label.
const text = value => typeof value !== 'string' || number(value) !== null ? null : (day.exec(value.trim())?.[1] ?? value.trim().toLowerCase());

// `expected` follows the golden format: match scalar | set | ordered, rows of [label..., number], and an
// absolute numeric tolerance. Cells are compared by position: result column i against expected cell i, and the
// result has exactly the expected number of columns. A scalar is exactly one row and one column.
// `reduce: 'mean'` marks a case whose truth is a mean of a series. The scorer never computes that mean to grant a
// pass: a series fails, and `checks.evaluator_derived_would_match` only reports whether its mean would have matched.
// `scales` lists factors under which the numbers are the same answer (a ratio as a percentage or a fraction).
// Column names are never compared: the host, not the worker, labels columns.
// Explicit expected NULL matches only an actual NULL; zero, missing cells and strings are distinct.
export function scoreAnswer(result, expected, options = {}) {
  const scales = expected.scales ?? [1]; let last;
  for (const scale of scales) {
    const scaled = scale === 1 ? expected : { ...expected, rows: expected.rows.map(row => row.map(cell => typeof cell === 'number' ? cell * scale : cell)),
      tolerance: expected.tolerance ? { numeric: expected.tolerance.numeric * scale } : expected.tolerance };
    last = scoreTable(result, scaled, options); if (last.passed) return last;
  }
  return last;
}
function scoreTable(result, expected, { reduce = null } = {}) {
  if (result?.kind !== 'table' || !Array.isArray(result.columns) || !Array.isArray(result.rows)) return { passed: false, checks: { table: false } };
  const keys = result.columns.map(c => c.key), rows = result.rows.map(row => keys.map(k => row[k]));
  const tolerance = (expected.tolerance?.numeric ?? 0) + 1e-9;
  const close = (a, b) => a !== null && typeof b === 'number' && Number.isFinite(b) && Math.abs(a - b) <= tolerance;
  const matchesNumber = (value, want) => want === null ? value === null : close(number(value), want);
  if (expected.match === 'scalar') {
    const want = expected.rows[0][0];
    if (reduce === 'mean' && rows.length > 1) {
      const series = rows.map(row => row.map(number).filter(v => v !== null));
      const derived = series.every(v => v.length === 1) && close(series.reduce((sum, v) => sum + v[0], 0) / series.length, want);
      return { passed: false, checks: { table: true, value: false, shape: false, evaluator_derived_would_match: derived } };
    }
    // `value` reports whether the lone row holds the number anywhere; only the one-row, one-column shape passes.
    const value = rows.length === 1 && rows[0].some(cell => matchesNumber(cell, want)), shape = rows.length === 1 && keys.length === 1;
    return { passed: value && shape, checks: { table: true, value, shape } };
  }
  requireThat(['set', 'ordered'].includes(expected.match));
  const fits = (row, want) => row.length === want.length
    && want.every((cell, i) => cell === null || typeof cell === 'number' ? matchesNumber(row[i], cell) : text(row[i]) !== null && text(row[i]) === text(cell));
  const count = rows.length === expected.rows.length;
  let value = count;
  if (value && expected.match === 'ordered') value = expected.rows.every((want, i) => fits(rows[i], want));
  else if (value) {
    const used = new Set();
    value = expected.rows.every(want => { const i = rows.findIndex((row, n) => !used.has(n) && fits(row, want)); if (i < 0) return false; used.add(i); return true; });
  }
  return { passed: value, checks: { table: true, row_count: count, value } };
}

// A plan answers its question only when every one of its steps returned its truth. A step that was not run (it
// needs an earlier result, names no metric, or could not be rendered) leaves the plan unanswered, never matched.
export const stepOutcomes = Object.freeze(['match', 'wrong', 'scope_mismatch', 'worker_failed', 'missing', 'not_executed']);
export function scorePlan(steps) {
  requireThat(Array.isArray(steps) && steps.every(s => stepOutcomes.includes(s)));
  const has = outcome => steps.includes(outcome), ran = steps.filter(s => s !== 'not_executed').length;
  const outcome = steps.length === 0 || ran === 0 ? 'not_executed' : has('missing') ? 'missing' : has('wrong') ? 'wrong_answer'
    : has('scope_mismatch') ? 'scope_mismatch' : has('worker_failed') ? 'worker_failed' : has('not_executed') ? 'incomplete' : 'match';
  return { outcome, passed: outcome === 'match', matched: steps.filter(s => s === 'match').length, steps: steps.length };
}

// Execution and correctness are separate. Every admitted step needs its own trace and oracle; an
// unsupported/blocked step never becomes a match because another step happened to return the final truth.
export function scoreExecution(execution, expectedByStep) {
  const steps = execution.decision.args.steps, trace = execution.trace;
  requireThat(Array.isArray(trace) && new Set(trace.map(t => t.step_id)).size === trace.length
    && trace.every(t => steps.some(s => s.id === t.step_id)));
  const outcomes = steps.map(step => {
    const record = trace.find(t => t.step_id === step.id);
    if (!record || ['unsupported', 'blocked', 'cancelled'].includes(record.status)) return 'not_executed';
    if (record.status !== 'completed') return 'worker_failed';
    const expected = expectedByStep[step.id];
    if (!expected) return 'missing';
    return scoreAnswer(record.result, expected).passed ? 'match' : 'wrong';
  });
  const score = scorePlan(outcomes);
  return { ...score, outcome: score.passed && execution.status !== 'completed' ? 'incomplete' : score.outcome,
    passed: score.passed && execution.status === 'completed',
    step_outcomes: Object.fromEntries(steps.map((s, i) => [s.id, outcomes[i]])) };
}

// Whether a completed result's applied scope contradicts the requested filters. Evidence alone cannot tell: a default
// that a request overrides is reported `applicable` and `satisfied` both when the worker applied it and when the
// worker overrode it (the default's own exemptions report satisfied too), so evidence never yields `mismatch`.
// The discriminating input is the executed SQL that produced the returned result. A binding may declare the
// predicate its filter requires, `{column: 'model.column', equals: true|false}`; then, per filter:
//   ok           the required predicate is a top-level WHERE conjunct of the executed SQL;
//   mismatch     the explicit opposite predicate is a top-level WHERE conjunct, and the required one is not;
//   unverifiable anything else: no binding, no declared predicate, no SQL, the column absent, or a form not recognised.
// The step is `mismatch` if any filter is, `ok` if every filter is (or it has none), and `unverifiable` otherwise.
export const scopeOutcomes = Object.freeze(['ok', 'mismatch', 'unverifiable']);
export function checkScope(step, bindings, executedSql, evidence = null) {
  const checks = plain(evidence) && plain(evidence.checks) ? evidence.checks : null;
  const filters = step.filters.map(filter => {
    const binding = bindingOf(bindings, filter);
    if (!binding) return { filter, outcome: 'unverifiable', reason: 'no binding for this filter value' };
    const id = binding.overrides?.default ?? null, check = id ? checks?.[id] : null;
    const evidenceNote = check?.applicable === true && check.result === 'satisfied'
      ? `; evidence reports ${id} satisfied, which does not distinguish the default applied from the default overridden` : '';
    if (!binding.predicate) return { filter, outcome: 'unverifiable', reason: `the binding declares no predicate${evidenceNote}` };
    if (typeof executedSql !== 'string') return { filter, outcome: 'unverifiable', reason: `no executed SQL for the returned result${evidenceNote}` };
    const found = predicateIn(executedSql, binding.predicate);
    return { filter, outcome: found.outcome, predicate: binding.predicate, reason: `${found.reason}${found.outcome === 'unverifiable' ? evidenceNote : ''}` };
  });
  const outcome = filters.some(f => f.outcome === 'mismatch') ? 'mismatch' : filters.every(f => f.outcome === 'ok') ? 'ok' : 'unverifiable';
  return { outcome, filters };
}

// A narrow matcher over the service's normalised SQL (double-quoted identifiers, upper-case keywords, `AS` aliases),
// not a parser. Recognised: one SELECT with one WHERE whose top-level conjuncts are joined by AND, the model introduced
// as `FROM|JOIN "model" AS "alias"`, and the conjunct `"alias"."column" = TRUE|FALSE` exactly. Anything else is left
// unverifiable: OR, NOT, CASE, subqueries or CTEs, set operations, unquoted or schema-qualified names, an unqualified
// column, `IS TRUE`, `<>`, a bare boolean column, `= 1`, and a predicate in an ON clause.
const quote = name => `"${name}"`;
function predicateIn(sql, { column, equals }) {
  const [model, name] = column.split('.');
  if ((sql.match(/\bSELECT\b/g) ?? []).length !== 1 || /\b(OR|NOT|CASE|WITH|UNION|INTERSECT|EXCEPT)\b/.test(sql))
    return { outcome: 'unverifiable', reason: 'the executed SQL is not a single plain-AND query the matcher recognises' };
  const where = sql.split(' WHERE ');
  if (where.length !== 2) return { outcome: 'unverifiable', reason: 'the executed SQL has no single WHERE clause' };
  const aliases = [...where[0].matchAll(/\b(?:FROM|JOIN) "([^"]+)" AS "([^"]+)"/g)].filter(m => m[1] === model).map(m => m[2]);
  if (!aliases.length) return { outcome: 'unverifiable', reason: `${model} is not introduced in a recognised form` };
  const conjuncts = where[1].split(/ (?:GROUP BY|HAVING|ORDER BY|LIMIT) /)[0].split(' AND ');
  const has = value => aliases.some(a => conjuncts.includes(`${quote(a)}.${quote(name)} = ${value ? 'TRUE' : 'FALSE'}`));
  const required = has(equals), opposite = has(!equals);
  if (required && !opposite) return { outcome: 'ok', reason: `executed SQL applies ${column} = ${equals}` };
  if (opposite && !required) return { outcome: 'mismatch', reason: `executed SQL applies ${column} = ${!equals}, the opposite of the request` };
  return { outcome: 'unverifiable', reason: required ? `executed SQL applies both ${column} = true and = false` : `no recognised ${column} predicate in the executed SQL` };
}

// Turns one planner-decision/2 step into the natural-language task a data worker receives, and scores
// the returned table against an evaluator-only expected result. The expected result never reaches a model.
import { requireThat } from '../../contracts.mjs';

const named = (list, id) => { const item = list.find(x => x.id === id); requireThat(item); return item.name ? `${id} (${item.name})` : id; };

// Only a step that names a metric and stands alone is a single retrieval. A step with no metric, or one
// that builds on another step, needs the earlier result and is not rendered here.
export function stepQuestion(step, vocabulary) {
  const metric = vocabulary.metrics.find(m => m.id === step.metric);
  requireThat(metric && step.depends_on.length === 0);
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
    `Filters: ${step.filters.length ? step.filters.join('; ') : 'none beyond the project declared defaults'}.`,
    ...(step.compare !== 'none' ? [`Comparison: ${step.compare}; also return the comparison period's value.`] : []),
    ...(step.top_n ? [`Ranking: only the top ${step.top_n} rows by the metric, descending.`] : []),
    ...(step.derive ? [`Derivation: ${named(vocabulary.derivations, step.derive)}, computed over the values above.`] : []),
    `Required shape: ${shape}`,
    'Use the project definition and declared defaults of the metric. Execute only this retrieval step.'].join('\n');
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
  const tolerance = (expected.tolerance?.numeric ?? 0) + 1e-9, close = (a, b) => a !== null && Math.abs(a - b) <= tolerance;
  if (expected.match === 'scalar') {
    const want = expected.rows[0][0];
    if (reduce === 'mean' && rows.length > 1) {
      const series = rows.map(row => row.map(number).filter(v => v !== null));
      const derived = series.every(v => v.length === 1) && close(series.reduce((sum, v) => sum + v[0], 0) / series.length, want);
      return { passed: false, checks: { table: true, value: false, shape: false, evaluator_derived_would_match: derived } };
    }
    // `value` reports whether the lone row holds the number anywhere; only the one-row, one-column shape passes.
    const value = rows.length === 1 && rows[0].some(cell => close(number(cell), want)), shape = rows.length === 1 && keys.length === 1;
    return { passed: value && shape, checks: { table: true, value, shape } };
  }
  requireThat(['set', 'ordered'].includes(expected.match));
  const fits = (row, want) => row.length === want.length
    && want.every((cell, i) => typeof cell === 'number' ? close(number(row[i]), cell) : text(row[i]) !== null && text(row[i]) === text(cell));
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
export const stepOutcomes = Object.freeze(['match', 'wrong', 'worker_failed', 'missing', 'not_executed']);
export function scorePlan(steps) {
  requireThat(Array.isArray(steps) && steps.every(s => stepOutcomes.includes(s)));
  const has = outcome => steps.includes(outcome), ran = steps.filter(s => s !== 'not_executed').length;
  const outcome = steps.length === 0 || ran === 0 ? 'not_executed' : has('missing') ? 'missing' : has('wrong') ? 'wrong_answer'
    : has('worker_failed') ? 'worker_failed' : has('not_executed') ? 'incomplete' : 'match';
  return { outcome, passed: outcome === 'match', matched: steps.filter(s => s === 'match').length, steps: steps.length };
}

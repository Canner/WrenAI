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
  const shape = step.derive ? 'Return only the derived result.'
    : per.length ? `One row per ${per.join(' and ')}, with one numeric column for the metric.` : 'Exactly one row and one numeric column.';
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
// absolute numeric tolerance. `reduce: 'mean'` accepts a one-number-per-row series whose mean is the value.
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
      const value = series.every(v => v.length === 1) && close(series.reduce((sum, v) => sum + v[0], 0) / series.length, want);
      return { passed: value, checks: { table: true, value, shape: false } };
    }
    const value = rows.length === 1 && rows[0].some(cell => close(number(cell), want));
    return { passed: value, checks: { table: true, value, shape: rows.length === 1 && keys.length === 1 } };
  }
  requireThat(['set', 'ordered'].includes(expected.match));
  const fits = (row, want) => want.every(cell => typeof cell === 'number' ? row.some(v => close(number(v), cell)) : row.some(v => text(v) !== null && text(v) === text(cell)));
  const count = rows.length === expected.rows.length;
  let value = count;
  if (value && expected.match === 'ordered') value = expected.rows.every((want, i) => fits(rows[i], want));
  else if (value) {
    const used = new Set();
    value = expected.rows.every(want => { const i = rows.findIndex((row, n) => !used.has(n) && fits(row, want)); if (i < 0) return false; used.add(i); return true; });
  }
  return { passed: value, checks: { table: true, row_count: count, value } };
}

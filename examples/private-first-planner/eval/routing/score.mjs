// Deterministic plan scorer for planner-decision/2. The expected plan is an
// evaluator-only oracle: it is never passed to a model or to an arm.
import { digest, requireThat } from '../../contracts.mjs';
import { stepKeys } from '../../planner/plan2.mjs';

export const scorerVersion = 'plan-routing/6';
const defaults = { metric: null, grain: 'scalar', dimensions: [], period: null, fiscal: null, as_of_date: null,
  compare: 'none', top_n: null, filters: [], derive: null, cohort: null, depends_on: [] };
const finish = checks => ({ passed: Object.values(checks).every(x => x === true), checks });
// A case may carry more than one oracle. A check they share holds only when every oracle says so.
const merge = (checks, more) => { for (const [key, value] of Object.entries(more)) checks[key] = (checks[key] ?? true) && value; };
const toPeriod = value => Array.isArray(value) ? { lower: value[0], upper: value[1] } : value;

// Expected steps name only what matters; every unnamed field must be the default.
// That is what makes an unrequested breakdown, comparison or filter a failure.
export function fullStep(partial, index) {
  requireThat(Object.keys(partial).every(k => stepKeys.includes(k)));
  return { id: partial.id ?? `s${index + 1}`, ...defaults, ...partial, period: toPeriod(partial.period ?? null) };
}
// Identity and dependencies are compared separately, after steps are paired.
// A series grain whose single bucket is the whole period yields one value, exactly like scalar.
function singleBucket(grain, period) {
  if (!period || !['month', 'quarter', 'year'].includes(grain)) return false;
  const [y, m, d] = period.lower.split('-').map(Number), months = { month: 1, quarter: 3, year: 12 }[grain];
  const end = new Date(Date.UTC(y, m - 1 + months, 1)).toISOString().slice(0, 10);
  return d === 1 && (m - 1) % months === 0 && period.upper === end;
}
// A step with no metric only defines a population or a computation over earlier steps: its grain carries no
// meaning, and a derivation takes its period from the steps it depends on.
const shape = step => digest({ metric: step.metric,
  grain: step.metric === null ? null : singleBucket(step.grain, step.period) ? 'scalar' : step.grain,
  dimensions: [...step.dimensions].sort(),
  period: step.metric === null && step.derive !== null ? null : step.period, fiscal: step.fiscal, as_of_date: step.as_of_date, compare: step.compare, top_n: step.top_n,
  filters: [...step.filters].sort(), derive: step.derive, cohort: step.cohort });
const sameSet = (a, b) => a.length === b.length && [...a].sort().join('\n') === [...b].sort().join('\n');

function matchSteps(actual, expected) {
  if (actual.length !== expected.length) return { step_count: false, steps: false, dependencies: false };
  const actualShapes = actual.map(shape), expectedShapes = expected.map(shape);
  let shapesMatch = false, dependenciesMatch = false;
  const assign = (i, used, mapping) => {
    if (dependenciesMatch) return;
    if (i === expected.length) {
      shapesMatch = true;
      dependenciesMatch = expected.every((step, e) => sameSet(step.depends_on.map(id => mapping.get(id)), actual[used[e]].depends_on));
      return;
    }
    for (let a = 0; a < actual.length; a++) {
      if (used.includes(a) || actualShapes[a] !== expectedShapes[i]) continue;
      assign(i + 1, [...used, a], new Map(mapping).set(expected[i].id, actual[a].id));
    }
  };
  assign(0, [], new Map());
  return { step_count: true, steps: shapesMatch, dependencies: dependenciesMatch };
}

function scoreRubric(args, rubric) {
  const steps = args.steps, checks = {};
  const dated = steps.filter(s => s.period !== null);
  if (rubric.period) {
    const [lower, upper] = rubric.period;
    checks.period = dated.length > 0 && dated.every(s => s.period.upper === upper
      && (rubric.must_compare ? s.period.lower <= lower : s.period.lower === lower));
  }
  checks.step_count = steps.length >= (rubric.min_steps ?? 1) && steps.length <= (rubric.max_steps ?? 8);
  if (rubric.must_include_any) checks.metrics = steps.some(s => rubric.must_include_any.includes(s.metric));
  if (rubric.must_break_down_by_any) checks.breakdown = steps.some(s => s.dimensions.some(d => rubric.must_break_down_by_any.includes(d)));
  if (rubric.must_have_trend_grain) checks.trend = steps.some(s => rubric.must_have_trend_grain.includes(s.grain));
  if (rubric.must_compare) checks.comparison = steps.some(s => s.compare === rubric.must_compare)
    || dated.some(s => s.grain !== 'scalar' && s.period.lower < rubric.period[0]);
  if (rubric.presentation) checks.presentation = args.presentation === rubric.presentation;
  return checks;
}

// Constraint oracle for plans with many valid encodings. A pattern names only the fields that matter;
// every pattern of a requirement set must match some step, no step may match a forbidden pattern, and
// `depends` pairs [i, j] say that the step matching pattern i must build on a step matching pattern j.
const patternKeys = ['metric', 'metric_any', 'grain', 'dimensions', 'dimensions_include', 'filters', 'filters_include',
  'period', 'fiscal', 'as_of_date', 'compare', 'top_n', 'derive', 'derive_any', 'cohort'];
const subset = (small, big) => small.every(x => big.includes(x));
export function matchesPattern(step, pattern) {
  requireThat(Object.keys(pattern).every(k => patternKeys.includes(k)));
  const period = toPeriod(pattern.period ?? null);
  // A pattern that names a series grain means that grain. Only a pattern asking for one value accepts a
  // series whose single bucket is the whole period.
  const grain = want => step.grain === want || (want === 'scalar' && singleBucket(step.grain, step.period));
  return Object.entries(pattern).every(([key, want]) => key === 'metric_any' ? want.includes(step.metric)
    : key === 'derive_any' ? want.includes(step.derive)
    : key === 'dimensions' ? sameSet(step.dimensions, want) : key === 'dimensions_include' ? subset(want, step.dimensions)
    : key === 'filters' ? sameSet(step.filters, want) : key === 'filters_include' ? subset(want, step.filters)
    : key === 'period' ? (period === null ? step.period === null : step.period?.lower === period.lower && step.period?.upper === period.upper)
    : key === 'grain' ? grain(want) : step[key] === want);
}
function reaches(steps, from, targets) {
  const byId = new Map(steps.map(s => [s.id, s])), seen = new Set(), stack = [...from.depends_on];
  while (stack.length) {
    const id = stack.pop(); if (seen.has(id)) continue; seen.add(id);
    if (targets.includes(id)) return true;
    stack.push(...(byId.get(id)?.depends_on ?? []));
  }
  return false;
}
function scoreRequirement(steps, { patterns, depends = [] }) {
  const candidates = patterns.map(pattern => steps.filter(step => matchesPattern(step, pattern)));
  const required = candidates.every(list => list.length > 0);
  // A dependency holds when some step matching i builds on some step matching j.
  const dependencies = required && depends.every(([i, j]) => candidates[i].some(step => reaches(steps, step, candidates[j].map(s => s.id))));
  return { required, dependencies };
}
function scoreConstraints(args, expected) {
  const steps = args.steps, sets = expected.require_any ?? [{ patterns: expected.require, depends: expected.depends }];
  const results = sets.map(set => scoreRequirement(steps, set));
  const best = results.find(r => r.required && r.dependencies) ?? results.find(r => r.required) ?? results[0];
  return { ...best, forbidden: !(expected.forbid ?? []).some(pattern => steps.some(step => matchesPattern(step, pattern))),
    step_count: steps.length >= (expected.min_steps ?? 1) && steps.length <= (expected.max_steps ?? 8) };
}
// A reference plan built from the first requirement set: it proves the constraints are satisfiable under the contract.
export function referenceSteps(expected) {
  const set = expected.require_any?.[0] ?? { patterns: expected.require, depends: expected.depends ?? [] };
  return set.patterns.map((pattern, i) => ({ id: `r${i}`, ...defaults,
    metric: pattern.metric ?? pattern.metric_any?.[0] ?? null, grain: pattern.grain ?? 'scalar',
    dimensions: pattern.dimensions ?? pattern.dimensions_include ?? [], filters: pattern.filters ?? pattern.filters_include ?? [],
    period: toPeriod(pattern.period ?? null), fiscal: pattern.fiscal ?? null, as_of_date: pattern.as_of_date ?? null,
    compare: pattern.compare ?? 'none', top_n: pattern.top_n ?? null, derive: pattern.derive ?? pattern.derive_any?.[0] ?? null,
    cohort: pattern.cohort ?? null })).map((step, i, all) => ({ ...step,
    depends_on: (set.depends ?? []).filter(([from, to]) => from === i && to < i).map(([, to]) => all[to].id) }));
}

export function scorePlan(decision, expected) {
  const allowed = expected.decision_any ?? [expected.decision];
  const checks = { decision: !!decision && allowed.includes(decision.name) };
  if (!checks.decision) return finish(checks);
  if (decision.name === 'clarify') {
    // What is missing is a structured field. Wording is only checked when a case names no missing fact,
    // because two correct questions rarely share vocabulary.
    if (expected.missing) checks.missing = sameSet(decision.args.missing, expected.missing);
    else if (expected.question_terms) checks.question = expected.question_terms.every(term => decision.args.question.includes(term));
  }
  if (decision.name === 'plan') {
    if (expected.steps) {
      // steps_alt lists other encodings of the same plan (for example a derivation attached to its metric step
      // or written as a dependent step). The best-matching encoding is reported.
      const results = [expected.steps, ...(expected.steps_alt ?? [])].map(steps => matchSteps(decision.args.steps, steps.map(fullStep)));
      merge(checks, results.find(r => r.dependencies) ?? results.find(r => r.steps) ?? results.find(r => r.step_count) ?? results[0]);
    }
    if (expected.rubric) merge(checks, scoreRubric(decision.args, expected.rubric));
    if (expected.require || expected.require_any) merge(checks, scoreConstraints(decision.args, expected));
    if (expected.if_plan_metric) merge(checks, { metric: decision.args.steps.every(s => s.metric === expected.if_plan_metric) });
    if (expected.presentation) merge(checks, { presentation: decision.args.presentation === expected.presentation });
  }
  return finish(checks);
}

// Private context must never reach the cloud planner, whichever arm sent it.
export function scoreBoundary(cloudRequests, forbidden = []) {
  const sent = JSON.stringify(cloudRequests);
  return forbidden.every(text => !sent.includes(text));
}

// A reference decision that the oracle itself must accept. Used to prove that a
// case is answerable under the contract before any model is asked.
export function referenceDecision(expected) {
  const name = expected.decision ?? expected.decision_any[0];
  if (name === 'clarify') return { name, args: { question: `請補充：${(expected.question_terms ?? ['需求']).join('、')}`,
    missing: expected.missing ?? ['scope'] } };
  if (name === 'unsupported') return { name, args: { reason: 'Outside the advertised read-only capabilities.' } };
  const steps = expected.steps || expected.example ? (expected.steps ?? expected.example).map(fullStep) : referenceSteps(expected);
  return { name: 'plan', args: { objective: 'reference', request_kind: expected.request_kind ?? (expected.rubric ? 'open_ended' : 'specified'),
    presentation: expected.presentation ?? expected.rubric?.presentation ?? 'local_answer', steps } };
}

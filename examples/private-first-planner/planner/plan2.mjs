// planner-decision/2: multi-step analytic plans over an explicit vocabulary.
// Experimental and additive. planner-decision/1 and its release are unchanged.
import { immutable, requireThat } from '../contracts.mjs';

export const decisionContract = 'planner-decision/2';
export const grains = Object.freeze(['scalar', 'day', 'week', 'month', 'quarter', 'year']);
export const comparisons = Object.freeze(['none', 'previous_period', 'year_over_year']);
export const metricKinds = Object.freeze(['additive', 'point_in_time', 'ratio']);
export const stepKeys = Object.freeze(['id', 'metric', 'grain', 'dimensions', 'period', 'fiscal', 'as_of_date',
  'compare', 'top_n', 'filters', 'derive', 'cohort', 'depends_on']);
const presentations = ['local_answer', 'dashboard_design'];
const requestKinds = ['specified', 'open_ended'];
const missingKinds = ['metric', 'period', 'scope'];
const maxSteps = 8;

const isText = x => typeof x === 'string' && x.trim().length > 0 && x.length <= 2048;
const isId = x => typeof x === 'string' && /^[a-z][a-z0-9_]{0,63}$/.test(x);
const isDate = x => typeof x === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(x)
  && Number.isFinite(Date.parse(x)) && new Date(x).toISOString().slice(0, 10) === x;
const unique = list => new Set(list).size === list.length;
function exact(value, keys) {
  requireThat(value && Object.getPrototypeOf(value) === Object.prototype
    && Object.keys(value).length === keys.length && keys.every(k => Object.hasOwn(value, k)));
}

export function admitVocabulary(value) {
  exact(value, ['metrics', 'dimensions', 'filters', 'cohorts', 'derivations']);
  for (const key of Object.keys(value)) requireThat(Array.isArray(value[key]) && unique(value[key].map(x => x?.id)));
  requireThat(value.metrics.length > 0);
  for (const metric of value.metrics) {
    exact(metric, ['id', 'name', 'definition', 'kind']);
    requireThat(isId(metric.id) && isText(metric.name) && isText(metric.definition) && metricKinds.includes(metric.kind));
  }
  for (const key of ['dimensions', 'cohorts', 'derivations']) for (const item of value[key]) {
    exact(item, ['id', 'name']); requireThat(isId(item.id) && isText(item.name));
  }
  for (const filter of value.filters) {
    exact(filter, ['id', 'values']);
    requireThat(isId(filter.id) && Array.isArray(filter.values) && filter.values.length > 0
      && unique(filter.values) && filter.values.every(isId));
  }
  return immutable(value);
}

function parseStep(step, vocabulary, earlier) {
  exact(step, stepKeys);
  const has = (key, id) => vocabulary[key].some(x => x.id === id);
  requireThat(isId(step.id) && !earlier.has(step.id)
    && (step.metric === null || has('metrics', step.metric))
    && grains.includes(step.grain) && comparisons.includes(step.compare)
    && Array.isArray(step.dimensions) && step.dimensions.length <= 3 && unique(step.dimensions)
    && step.dimensions.every(d => has('dimensions', d))
    && (step.top_n === null || (Number.isInteger(step.top_n) && step.top_n > 0 && step.top_n <= 100))
    && (step.derive === null || has('derivations', step.derive))
    && (step.cohort === null || has('cohorts', step.cohort))
    && (step.metric !== null || step.derive !== null || step.cohort !== null)
    && Array.isArray(step.depends_on) && unique(step.depends_on) && step.depends_on.every(id => earlier.has(id))
    && Array.isArray(step.filters) && step.filters.length <= 8 && unique(step.filters));
  for (const filter of step.filters) {
    requireThat(typeof filter === 'string');
    const [id, value, ...rest] = filter.split('=');
    requireThat(rest.length === 0 && vocabulary.filters.some(f => f.id === id && f.values.includes(value)));
  }
  // A step is anchored by at most one of: a half-open UTC period, a fiscal label, or a point-in-time date.
  requireThat([step.period, step.fiscal, step.as_of_date].filter(x => x !== null).length <= 1);
  if (step.period !== null) {
    exact(step.period, ['lower', 'upper']);
    requireThat(isDate(step.period.lower) && isDate(step.period.upper) && step.period.lower < step.period.upper);
  }
  requireThat((step.fiscal === null || /^FY\d{4}(-Q[1-4])?$/.test(step.fiscal))
    && (step.as_of_date === null || isDate(step.as_of_date)));
}

export function parseDecision2(name, args, vocabulary) {
  if (name === 'plan') {
    exact(args, ['objective', 'request_kind', 'presentation', 'steps']);
    requireThat(isText(args.objective) && requestKinds.includes(args.request_kind)
      && presentations.includes(args.presentation)
      && Array.isArray(args.steps) && args.steps.length > 0 && args.steps.length <= maxSteps);
    const earlier = new Set();
    for (const step of args.steps) { parseStep(step, vocabulary, earlier); earlier.add(step.id); }
  } else if (name === 'clarify') {
    exact(args, ['question', 'missing']);
    requireThat(isText(args.question) && Array.isArray(args.missing) && args.missing.length > 0
      && unique(args.missing) && args.missing.every(x => missingKinds.includes(x)));
  } else if (name === 'unsupported') {
    exact(args, ['reason']); requireThat(isText(args.reason));
  } else requireThat(false);
  return immutable({ name, args });
}

// A separate, cheaper decision for the self-routing arm.
export function parseRoute(name, args) {
  requireThat(name === 'route_planning');
  exact(args, ['route', 'reason']);
  requireThat(['local', 'escalate'].includes(args.route) && isText(args.reason));
  return immutable({ name, args });
}

// Host-computed complexity signals. Only request_kind is self-reported by the model.
export function planSignals(args, vocabulary) {
  const kind = id => vocabulary.metrics.find(m => m.id === id)?.kind;
  const steps = args.steps;
  return Object.freeze({
    n_steps: steps.length,
    n_metrics: new Set(steps.map(s => s.metric).filter(m => m !== null)).size,
    dimension: steps.some(s => s.dimensions.length > 0),
    compare: steps.some(s => s.compare !== 'none'),
    top_n: steps.some(s => s.top_n !== null),
    derived: steps.some(s => s.derive !== null || kind(s.metric) === 'ratio'),
    depends: steps.some(s => s.depends_on.length > 0),
    fiscal: steps.some(s => s.fiscal !== null),
    cohort: steps.some(s => s.cohort !== null),
    open_ended: args.request_kind === 'open_ended',
  });
}

// Function-calling schema. Enumerations come from the vocabulary so a model
// cannot name a metric, dimension or filter the deployment did not advertise.
export function plannerTools(vocabulary) {
  const text = { type: 'string', minLength: 1, maxLength: 2048 };
  const object = properties => ({ type: 'object', properties, required: Object.keys(properties), additionalProperties: false });
  const ids = key => vocabulary[key].map(x => x.id);
  const nullable = schema => ({ anyOf: [schema, { type: 'null' }] });
  const oneOf = values => values.length ? { type: 'string', enum: values } : { type: 'string', enum: ['__none__'] };
  const date = { type: 'string', pattern: '^\\d{4}-\\d{2}-\\d{2}$' };
  const step = object({
    id: { type: 'string', pattern: '^[a-z][a-z0-9_]{0,63}$' },
    metric: nullable(oneOf(ids('metrics'))),
    grain: { type: 'string', enum: [...grains] },
    dimensions: { type: 'array', maxItems: 3, uniqueItems: true, items: oneOf(ids('dimensions')) },
    period: nullable(object({ lower: date, upper: date })),
    fiscal: nullable({ type: 'string', pattern: '^FY\\d{4}(-Q[1-4])?$' }),
    as_of_date: nullable(date),
    compare: { type: 'string', enum: [...comparisons] },
    top_n: nullable({ type: 'integer', minimum: 1, maximum: 100 }),
    filters: { type: 'array', maxItems: 8, uniqueItems: true,
      items: oneOf(vocabulary.filters.flatMap(f => f.values.map(v => `${f.id}=${v}`))) },
    derive: nullable(oneOf(ids('derivations'))),
    cohort: nullable(oneOf(ids('cohorts'))),
    depends_on: { type: 'array', maxItems: maxSteps, uniqueItems: true, items: { type: 'string' } },
  });
  const tool = (name, description, parameters) => ({ type: 'function', function: { name, description, parameters } });
  return immutable([
    tool('plan', 'Propose the read-only analytic steps that answer the request. The host validates and may reject it.', object({
      objective: text, request_kind: { type: 'string', enum: requestKinds },
      presentation: { type: 'string', enum: presentations },
      steps: { type: 'array', minItems: 1, maxItems: maxSteps, items: step } })),
    tool('clarify', 'Ask the user only for facts that are genuinely missing.', object({
      question: text, missing: { type: 'array', minItems: 1, uniqueItems: true, items: { type: 'string', enum: missingKinds } } })),
    tool('unsupported', 'Decline a request outside the advertised read-only capabilities.', object({ reason: text })),
  ]);
}

// Structured-output form of the same three decisions, for transports that return one JSON object instead of a
// tool call. It is deliberately flat: a nested nullable object per decision was returned as a JSON string by one
// model often enough to matter. Fields that do not belong to the chosen decision are ignored, not trusted.
const decisionNames = ['plan', 'clarify', 'unsupported'];
export function decisionSchema(vocabulary) {
  const [plan, clarify, unsupported] = plannerTools(vocabulary).map(tool => tool.function.parameters.properties);
  const nullable = schema => ({ anyOf: [schema, { type: 'null' }] });
  const properties = { decision: { type: 'string', enum: decisionNames },
    objective: nullable(plan.objective), request_kind: nullable(plan.request_kind), presentation: nullable(plan.presentation),
    steps: { ...plan.steps, minItems: 0 }, question: nullable(clarify.question),
    missing: { ...clarify.missing, minItems: 0 }, reason: nullable(unsupported.reason) };
  return immutable({ type: 'object', properties, required: Object.keys(properties), additionalProperties: false });
}
export function fromStructured(value) {
  requireThat(value && Object.getPrototypeOf(value) === Object.prototype && decisionNames.includes(value.decision));
  const pick = keys => Object.fromEntries(keys.map(key => [key, value[key]]));
  return { name: value.decision, args: value.decision === 'plan' ? pick(['objective', 'request_kind', 'presentation', 'steps'])
    : value.decision === 'clarify' ? pick(['question', 'missing']) : pick(['reason']) };
}

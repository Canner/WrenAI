// Planner routing arms. Each arm answers the same request under the same
// planner-decision/2 parser; only who plans, and who decides that, differs.
import { immutable, requireThat } from '../../contracts.mjs';
import { parseDecision2, parseRoute, planSignals } from '../../planner/plan2.mjs';

export const arms = Object.freeze(['local', 'cloud', 'self_route', 'signal_rule', 'fallback']);
export const portFailures = Object.freeze(['timeout', 'length', 'no_decision', 'transport', 'invalid_output', 'recorded_failure']);
export const defaultRule = Object.freeze({ any: ['depends', 'derived', 'open_ended'], min_steps: 4 });

// The whole disclosure to a cloud planner. Fields are named one by one: private
// metadata, schema, SQL, results and assistant turns have no path into it.
export function cloudPlannerRequest({ conversation, vocabulary, capabilities, asOf }) {
  const named = items => items.map(item => ({ id: item.id, name: item.name }));
  return immutable({
    version: 'cloud-planner-request/1',
    as_of: asOf,
    capabilities: capabilities.map(c => ({ id: c.id, description: c.description })),
    vocabulary: {
      metrics: vocabulary.metrics.map(m => ({ id: m.id, name: m.name, definition: m.definition, kind: m.kind })),
      dimensions: named(vocabulary.dimensions),
      filters: vocabulary.filters.map(f => ({ id: f.id, values: [...f.values] })),
      cohorts: named(vocabulary.cohorts),
      derivations: named(vocabulary.derivations),
    },
    conversation: conversation.filter(m => m.role === 'user').map(m => ({ role: 'user', content: m.content })),
  });
}

export function shouldEscalate(signals, rule = defaultRule) {
  const hit = rule.any.find(key => signals[key] === true);
  if (hit) return hit;
  return signals.n_steps >= rule.min_steps ? 'min_steps' : null;
}

async function attempt(port, calls, call, parse) {
  const started = performance.now(), record = { port, status: 'failed', elapsed_ms: null,
    input_tokens: null, output_tokens: null, reasoning_tokens: null, cost_usd: null, failure: null, rejected: null, repaired: false };
  calls.push(record);
  try {
    const proposed = await call();
    Object.assign(record, { input_tokens: proposed.usage?.input_tokens ?? null,
      output_tokens: proposed.usage?.output_tokens ?? null, reasoning_tokens: proposed.usage?.reasoning_tokens ?? null,
      cost_usd: proposed.cost_usd ?? null, repaired: proposed.repaired === true });
    // Local operator evidence: what a model proposed when the host refused it.
    record.rejected = { name: proposed.name, args: proposed.args };
    const decision = parse(proposed.name, proposed.args);
    record.status = 'completed'; record.rejected = null;
    return { decision, error: null };
  } catch (error) {
    // A port may name a transport failure from a closed list; nothing else is kept.
    if (error?.message !== 'invalid_contract' && portFailures.includes(error?.failure)) record.failure = error.failure;
    return { decision: null, error: error?.message === 'invalid_contract' ? 'invalid_contract' : 'port_failed' };
  } finally { record.elapsed_ms = Math.round(performance.now() - started); }
}

export async function runArm({ arm, input, local, cloud, rule = defaultRule }) {
  requireThat(arms.includes(arm));
  const { vocabulary } = input, calls = [], cloudRequests = [];
  const parse = (name, args) => parseDecision2(name, args, vocabulary);
  const planLocal = () => attempt('local', calls, () => local.plan(input), parse);
  const planCloud = () => {
    const request = cloudPlannerRequest(input); cloudRequests.push(request);
    return attempt('cloud', calls, () => cloud.plan(request), parse);
  };
  const result = (route, outcome, extra = {}) => immutable({ arm, route, escalation_reason: null, signals: null,
    ...extra, decision: outcome.decision, error: outcome.error, calls, cloud_requests: cloudRequests });

  if (arm === 'local') return result('local', await planLocal());
  if (arm === 'cloud') return result('cloud', await planCloud());
  if (arm === 'self_route') {
    const routed = await attempt('local', calls, () => local.route(input), parseRoute);
    // An unusable routing answer never causes a disclosure.
    if (routed.decision?.args.route !== 'escalate') return result('local', await planLocal());
    return result('cloud', await planCloud(), { escalation_reason: 'self_route' });
  }
  const first = await planLocal();
  if (first.error) return result('cloud', await planCloud(), { escalation_reason: 'invalid_local_plan' });
  if (arm === 'fallback' || first.decision.name !== 'plan') return result('local', first);
  const signals = planSignals(first.decision.args, vocabulary), reason = shouldEscalate(signals, rule);
  if (!reason) return result('local', first, { signals });
  return result('cloud', await planCloud(), { signals, escalation_reason: reason });
}

// signal_rule and fallback are functions of what the local and cloud arms
// already produced, so a new rule can be tried without another model call.
export function replayArm({ arm, localRecord, cloudRecord, vocabulary, rule = defaultRule }) {
  requireThat(['signal_rule', 'fallback'].includes(arm) && localRecord.arm === 'local' && cloudRecord.arm === 'cloud');
  const escalate = (reason, signals = null) => immutable({ arm, route: 'cloud', escalation_reason: reason, signals,
    decision: cloudRecord.decision, error: cloudRecord.error, calls: [...localRecord.calls, ...cloudRecord.calls],
    cloud_requests: cloudRecord.cloud_requests, replayed: true });
  const stay = (signals = null) => immutable({ arm, route: 'local', escalation_reason: null, signals,
    decision: localRecord.decision, error: null, calls: localRecord.calls, cloud_requests: [], replayed: true });
  if (localRecord.error) return escalate('invalid_local_plan');
  if (arm === 'fallback' || localRecord.decision.name !== 'plan') return stay();
  const signals = planSignals(localRecord.decision.args, vocabulary), reason = shouldEscalate(signals, rule);
  return reason ? escalate(reason, signals) : stay(signals);
}

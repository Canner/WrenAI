// Live planner ports for the routing evaluation. Both reuse the transports the
// application already ships; nothing here opens a new path to a provider.
import { randomUUID } from 'node:crypto';
import { NemotronPlanner } from '../../planner/model.mjs';
import { ClaudeCode } from '../../design/claude.mjs';
import { decisionSchema, fromStructured, plannerTools } from '../../planner/plan2.mjs';
import { digest, requireThat } from '../../contracts.mjs';
import { localPlanPrompt, planPrompt, routePrompt, routeTools } from './prompt.mjs';

// Small models often return a nested array or object as a JSON string. Decoding
// it is a transport repair, not a judgement about the plan: the host parser
// still admits or rejects the result. The repair is reported on the call.
const containers = ['steps', 'missing', 'dimensions', 'filters', 'depends_on', 'period'];
export function decodeNested(value) {
  let repaired = false;
  const visit = node => {
    if (Array.isArray(node)) return node.map(visit);
    if (!node || typeof node !== 'object') return node;
    return Object.fromEntries(Object.entries(node).map(([key, item]) => {
      if (containers.includes(key) && typeof item === 'string' && /^\s*[[{]/.test(item)) {
        // Observed quirk: the encoded string can carry one or two surplus closing brackets.
        for (let text = item.trim(), trimmed = 0; trimmed <= 2; text = text.slice(0, -1), trimmed++) {
          try { item = JSON.parse(text); repaired = true; break; } catch { if (!/[\]}]$/.test(text)) break; }
        }
      }
      return [key, visit(item)];
    }));
  };
  const args = visit(value);
  return { args, repaired };
}

const failed = failure => Object.assign(Error('port_failed'), { failure });
const raw = (name, args) => ({ name, args }); // The arm, not the transport, admits a decision.

// The private planner sees the vocabulary and any private context the host holds.
export function nemotronPort(config, { apiKey, fetchImpl = fetch, prompt = 'shared', normalize = false, thinking = false,
  spacingMs = 0, rateLimitWaitMs = 60_000, wait = ms => new Promise(resolve => setTimeout(resolve, ms)) } = {}) {
  requireThat(['shared', 'tuned'].includes(prompt) && typeof normalize === 'boolean' && typeof thinking === 'boolean'
    && Number.isSafeInteger(spacingMs) && spacingMs >= 0 && Number.isSafeInteger(rateLimitWaitMs) && rateLimitWaitMs >= 0);
  let rateLimited = 0;
  // The shipped transport pins thinking off. The evaluation flips it on the wire only, so the
  // product binding and its release are untouched.
  const send = !thinking ? fetchImpl : (url, request) => fetchImpl(url, { ...request,
    body: JSON.stringify({ ...JSON.parse(request.body), chat_template_kwargs: { enable_thinking: true } }) });
  const systemPrompt = prompt === 'tuned' ? localPlanPrompt : planPrompt;
  // A 429 carries no model output, so waiting and asking again is not a second sample of the model.
  const call = async (contract, input) => {
    for (let attempt = 0; ; attempt++) {
      if (spacingMs) await wait(spacingMs);
      try { return await once(contract, input); } catch (error) {
        if (error.status !== 429 || attempt >= 3) throw error;
        rateLimited++; await wait(rateLimitWaitMs);
      }
    }
  };
  const once = async (contract, input) => {
    // One transport object per decision: its call ledger is bounded per instance.
    const model = new NemotronPlanner(config, { apiKey, fetchImpl: send, decisionContract: contract });
    try {
      const proposed = await model.decide({ conversation: input.conversation, capabilities: input.capabilities,
        metadata: { as_of: input.asOf, vocabulary: input.vocabulary, private_context: input.metadata ?? null },
        timeoutMs: config.timeoutMs ?? 45_000 });
      const usage = model.calls.at(-1)?.usage;
      const decoded = normalize ? decodeNested(proposed.args) : { args: proposed.args, repaired: false };
      return { name: proposed.name, args: decoded.args, repaired: decoded.repaired, usage: { input_tokens: usage?.prompt_tokens ?? null, output_tokens: usage?.completion_tokens ?? null,
        reasoning_tokens: usage?.completion_tokens_details?.reasoning_tokens ?? usage?.reasoning_tokens ?? null },
        cost_usd: null };
    } catch (error) {
      const record = model.calls.at(-1);
      throw Object.assign(failed(error?.name === 'PlannerTimeout' ? 'timeout'
        : record?.http_status !== 200 ? 'transport' : record.finish_reason === 'length' ? 'length'
          : record.tool_count === 1 ? 'invalid_output' : 'no_decision'), { status: record?.http_status ?? null });
    }
  };
  return {
    id: config.id, get rateLimited() { return rateLimited; },
    plan: input => call({ tools: plannerTools(input.vocabulary), parse: raw, systemPrompt }, input),
    route: input => call({ tools: routeTools, parse: raw, systemPrompt: routePrompt }, input),
  };
}

// The cloud planner receives exactly the cloud-planner-request built by the arm.
// The CLI gateway re-checks that the bytes on the wire are that request and
// nothing else; `wire` keeps what was actually sent, for the boundary check.
export function claudePort(config, { apiKey, authorize = async () => {} } = {}) {
  const wire = [];
  return {
    id: config.model, wire,
    async plan(request) {
      requireThat(request?.version === 'cloud-planner-request/1' && request.vocabulary);
      const cloud = new ClaudeCode(config, { apiKey, observeRequest: async body => { wire.push(body); },
        contract: { systemPrompt: planPrompt, schema: decisionSchema(request.vocabulary), maxOutputTokens: 4096 } });
      let result;
      try {
        result = await cloud.design({ export_id: randomUUID(), data_version: digest(request), payload: request,
          recipient: cloud.recipient }, { beforeSend: authorize, timeoutMs: config.timeoutMs ?? 90_000 });
      } catch (error) {
        // The adapter reports an unadmitted structured output as cloud_unavailable; a CLI that exited cleanly with a
        // success envelope answered, so that case is the model's output, not the transport.
        const answered = error?.diagnostic?.exit_code === 0 && error.diagnostic.subtype === 'success';
        throw failed(error?.code === 'cloud_timeout' ? 'timeout'
          : error?.code === 'cloud_invalid_output' || error?.message === 'invalid_contract' || (error?.code === 'cloud_unavailable' && answered)
            ? 'invalid_output' : 'transport');
      }
      return { ...fromStructured(result.spec), cost_usd: result.cost_usd,
        usage: { input_tokens: result.usage?.input_tokens ?? null, output_tokens: result.usage?.output_tokens ?? null } };
    },
  };
}

// Replays a saved arm record as a port, so a composed arm reuses a model's
// answer instead of asking again.
export function recordedPort(record) {
  return { plan: async () => {
    if (!record.decision) throw record.error === 'invalid_contract' ? Error('invalid_contract') : failed('recorded_failure');
    return { name: record.decision.name, args: record.decision.args };
  } };
}

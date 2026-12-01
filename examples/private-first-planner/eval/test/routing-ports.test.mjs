import test from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { mkdtemp, readFile, readdir, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { decisionSchema, fromStructured, parseDecision2 } from '../../planner/plan2.mjs';
import { cloudPlannerRequest, runArm } from '../routing/arms.mjs';
import { claudePort, decodeNested, nemotronPort, recordedPort } from '../routing/ports.mjs';
import { localPlanPrompt, planPrompt, routePrompt } from '../routing/prompt.mjs';
import { referenceDecision } from '../routing/score.mjs';
import { livePorts, loadSuite, runLive } from '../routing/run.mjs';

const suite = await loadSuite();
const byId = id => suite.cases.find(c => c.id === id);
const nemotron = { id: 'nvidia/nemotron-test', baseUrl: 'https://offline.invalid/v1' };
const toolReply = (name, args) => Response.json({ choices: [{ finish_reason: 'tool_calls', message: { tool_calls: [
  { type: 'function', function: { name, arguments: JSON.stringify(args) } }] } }], usage: { prompt_tokens: 31, completion_tokens: 7 } });

test('the local port sends the shared prompt, the plan tools and the private context', async () => {
  const item = byId('private-context'), reference = referenceDecision(item.expected), seen = [];
  const port = nemotronPort(nemotron, { apiKey: 'synthetic', fetchImpl: async (_url, request) => {
    seen.push(JSON.parse(request.body)); return toolReply(reference.name, reference.args); } });
  const proposed = await port.plan(item.input);
  assert.deepEqual([proposed.name, proposed.usage, proposed.cost_usd], ['plan', { input_tokens: 31, output_tokens: 7, reasoning_tokens: null }, null]);
  parseDecision2(proposed.name, proposed.args, suite.vocabulary);
  const [body] = seen, context = JSON.parse(body.messages[1].content).authorized_context;
  assert.equal(body.messages[0].content, planPrompt);
  assert.deepEqual(body.tools.map(t => t.function.name), ['plan', 'clarify', 'unsupported']);
  assert.deepEqual([context.metadata.as_of, context.metadata.private_context.note], ['2026-07-01', 'PRIVATE_SCHEMA_CANARY_internal_column']);
  assert.deepEqual(context.metadata.vocabulary.metrics.map(m => m.id), suite.vocabulary.metrics.map(m => m.id));
  assert.equal(body.messages.at(-1).content, item.input.conversation[0].content);
});

test('the routing call uses its own prompt and a single tool', async () => {
  const seen = [], port = nemotronPort(nemotron, { apiKey: 'synthetic', fetchImpl: async (_url, request) => {
    seen.push(JSON.parse(request.body)); return toolReply('route_planning', { route: 'escalate', reason: 'dependent steps' }); } });
  const out = await runArm({ arm: 'self_route', input: byId('dependent-steps').input,
    local: { route: port.route, plan: async () => { throw Error('unused'); } },
    cloud: { plan: async () => referenceDecision(byId('dependent-steps').expected) } });
  assert.deepEqual([out.route, out.escalation_reason, out.calls.map(c => c.port)], ['cloud', 'self_route', ['local', 'cloud']]);
  assert.deepEqual([seen[0].messages[0].content, seen[0].tools.map(t => t.function.name)], [routePrompt, ['route_planning']]);
});

test('local transport failures are labelled from a closed list', async () => {
  const run = fetchImpl => runArm({ arm: 'local', input: byId('single-metric').input,
    local: nemotronPort(nemotron, { apiKey: 'synthetic', fetchImpl }), cloud: {} });
  const text = await run(async () => Response.json({ choices: [{ finish_reason: 'stop', message: { content: 'SECRET prose' } }] }));
  const http = await run(async () => new Response('SECRET body', { status: 500 }));
  const slow = await run(async () => { throw new DOMException('slow', 'TimeoutError'); });
  const badJson = await run(async () => Response.json({ choices: [{ finish_reason: 'tool_calls', message: { tool_calls: [
    { type: 'function', function: { name: 'plan', arguments: '{not json' } }] } }] }));
  const wrongShape = await run(async () => toolReply('plan', { steps: [] }));
  assert.deepEqual([text, http, slow, badJson].map(o => [o.error, o.calls[0].failure]),
    [['port_failed', 'no_decision'], ['port_failed', 'transport'], ['port_failed', 'timeout'], ['port_failed', 'invalid_output']]);
  assert.deepEqual([wrongShape.error, wrongShape.calls[0].failure, wrongShape.calls[0].input_tokens], ['invalid_contract', null, 31]);
  assert.equal(JSON.stringify([text, http]).includes('SECRET'), false);
});

test('the structured form is flat and maps to exactly one decision', () => {
  const schema = decisionSchema(suite.vocabulary);
  assert.deepEqual([schema.type, schema.required], ['object', ['decision', 'objective', 'request_kind', 'presentation', 'steps', 'question', 'missing', 'reason']]);
  assert.equal(Object.values(schema.properties).some(p => p.anyOf?.some(x => x.type === 'object')), false);
  const blank = { objective: null, request_kind: null, presentation: null, steps: [], question: null, missing: [], reason: null };
  assert.deepEqual(fromStructured({ ...blank, decision: 'unsupported', reason: 'x', question: 'ignored' }), { name: 'unsupported', args: { reason: 'x' } });
  assert.deepEqual(fromStructured({ ...blank, decision: 'clarify', question: 'q', missing: ['period'] }), { name: 'clarify', args: { question: 'q', missing: ['period'] } });
  assert.deepEqual(Object.keys(fromStructured({ ...blank, decision: 'plan' }).args), ['objective', 'request_kind', 'presentation', 'steps']);
  for (const bad of [{ ...blank, decision: 'route' }, null, []]) assert.throws(() => fromStructured(bad), { message: 'invalid_contract' });
});

// A stand-in CLI: it posts the request the way the real CLI does, so the
// adapter's gateway sees and checks the bytes that would leave the machine.
async function withCli(reply, fn, { post = true } = {}) {
  let forwarded = 0;
  const upstream = createServer(async (req, res) => { for await (const _ of req) { /* drain */ } forwarded++;
    res.writeHead(200, { 'content-type': 'application/json' }); res.end('{}'); });
  await new Promise(resolve => upstream.listen(0, '127.0.0.1', resolve));
  const dir = await mkdtemp(join(tmpdir(), 'routing-cli-')), command = join(dir, 'cli.mjs');
  await writeFile(command, `#!${process.execPath}
if (process.argv.includes('--version')) { console.log('2.1.309 (Claude Code)'); process.exit(0); }
let prompt = ''; for await (const chunk of process.stdin) prompt += chunk;
const flag = name => process.argv[process.argv.indexOf(name) + 1];
if (${post}) await fetch(process.env.ANTHROPIC_BASE_URL + '/v1/messages', { method: 'POST', headers: { 'content-type': 'application/json' },
  body: JSON.stringify({ model: flag('--model'), max_tokens: 4096, thinking: { type: 'adaptive' }, output_config: { effort: 'medium' },
    messages: [{ role: 'user', content: [{ type: 'text', text: prompt }] }],
    tools: [{ name: 'StructuredOutput', input_schema: JSON.parse(flag('--json-schema')) }],
    system: [{ text: 'x-anthropic-billing-header: cc_version=2.1.309.abc; cc_entrypoint=sdk-cli;' },
      { text: "You are a Claude agent, built on Anthropic's Claude Agent SDK." }, { text: flag('--system-prompt') }] }) });
console.log(JSON.stringify({ type: 'result', subtype: 'success', structured_output: ${JSON.stringify(reply)},
  usage: { input_tokens: 900, output_tokens: 120 }, total_cost_usd: 0.004 }));
`, { mode: 0o700 });
  try { await fn({ command, model: 'claude-test', baseUrl: `http://127.0.0.1:${upstream.address().port}` }, () => forwarded); }
  finally { upstream.closeAllConnections(); await new Promise(resolve => upstream.close(resolve)); await rm(dir, { recursive: true, force: true }); }
}
const structured = decision => ({ decision: decision.name, objective: null, request_kind: null, presentation: null, steps: [], question: null, missing: [], reason: null, ...decision.args });

test('the cloud port sends only the cloud request and returns the decision', async () => {
  const item = byId('private-context'), reference = referenceDecision(item.expected);
  await withCli(structured(reference), async (config, forwarded) => {
    let authorized = 0;
    const port = claudePort(config, { apiKey: 'cloud-only', authorize: async () => { authorized++; } });
    const out = await runArm({ arm: 'cloud', input: item.input, local: {}, cloud: port });
    assert.deepEqual([out.error, out.decision.name, out.calls[0].input_tokens, out.calls[0].cost_usd], [null, 'plan', 900, 0.004]);
    assert.deepEqual([forwarded(), authorized, port.wire.length], [1, 1, 1]);
    const sent = JSON.parse(port.wire[0].messages[0].content[0].text);
    assert.deepEqual(sent.payload, JSON.parse(JSON.stringify(cloudPlannerRequest(item.input))));
    assert.equal(port.wire[0].system[2].text, planPrompt);
    assert.equal(JSON.stringify(port.wire).includes('PRIVATE_SCHEMA_CANARY'), false);
  });
});

test('a refused authorization or a malformed cloud answer never yields a decision', async () => {
  const item = byId('single-metric'), reference = referenceDecision(item.expected);
  await withCli(structured(reference), async (config, forwarded) => {
    const port = claudePort(config, { apiKey: 'cloud-only', authorize: async () => { throw Error('revoked'); } });
    await runArm({ arm: 'cloud', input: item.input, local: {}, cloud: port });
    assert.equal(forwarded(), 0); // The gateway refused; nothing reached the provider.
  });
  await withCli({ decision: 'plan', objective: null, request_kind: null, presentation: null, steps: [], question: null, missing: [], reason: null }, async config => {
    const out = await runArm({ arm: 'cloud', input: item.input, local: {}, cloud: claudePort(config, { apiKey: 'cloud-only' }) });
    assert.deepEqual([out.decision, out.error], [null, 'invalid_contract']);
  }, { post: false });
  await withCli(null, async config => {
    const out = await runArm({ arm: 'cloud', input: item.input, local: {}, cloud: claudePort(config, { apiKey: 'cloud-only' }) });
    assert.deepEqual([out.decision, out.error, out.calls[0].failure], [null, 'port_failed', 'invalid_output']);
  }, { post: false });
  await assert.rejects(claudePort({ command: '/x', model: 'm', baseUrl: 'http://127.0.0.1:1' }, { apiKey: 'k' })
    .plan({ version: 'other' }), { message: 'invalid_contract' });
});

test('a live run asks each model once per case and composes the other arms', async () => {
  const asked = { local: 0, cloud: 0, route: 0 }, hard = byId('dependent-steps');
  const ports = {
    local: { id: 'local-test', plan: async input => { asked.local++;
      const item = suite.cases.find(c => c.input.conversation[0].content === input.conversation[0].content);
      if (item.id === 'dependent-steps') return { name: 'plan', args: { steps: [] } }; // invalid on purpose
      return { ...referenceDecision(item.expected), usage: { input_tokens: 10, output_tokens: 5 } }; },
    route: async () => { asked.route++; return { name: 'route_planning', args: { route: 'local', reason: 'test' } }; } },
    cloud: { id: 'cloud-test', wire: [], plan: async request => { asked.cloud++;
      const item = suite.cases.find(c => c.input.conversation[0].content === request.conversation[0].content);
      return { ...referenceDecision(item.expected), usage: { input_tokens: 100, output_tokens: 50 }, cost_usd: 0.01 }; } },
  };
  const out = join(await mkdtemp(join(tmpdir(), 'routing-live-')), 'run');
  const config = { repeat: 2, case_ids: ['single-metric', 'dependent-steps'] };
  const { summary, records } = await runLive({ out, suite, ports, config });
  assert.deepEqual(asked, { local: 4, cloud: 4, route: 4 });
  assert.equal(records.length, 2 * 2 * 5);
  assert.equal((await readdir(out)).length, records.length + 2);
  const pick = (arm, id = hard.id) => records.find(r => r.arm === arm && r.case_id === id && r.repeat === 1);
  assert.deepEqual([pick('local').score.passed, pick('local').error, pick('cloud').score.passed], [false, 'invalid_contract', true]);
  assert.deepEqual([pick('fallback').route, pick('fallback').escalation_reason, pick('fallback').score.passed], ['cloud', 'invalid_local_plan', true]);
  assert.deepEqual([pick('self_route').route, pick('self_route').error, pick('self_route').composed], ['local', 'invalid_contract', true]);
  assert.deepEqual([summary.mode, summary.model_quality_measured, summary.arms.cloud.passed, summary.arms.local.passed], ['live', true, 4, 2]);
  assert.deepEqual(summary.resources.cloud.cloud, { input_tokens: 400, output_tokens: 200, cost_usd: 0.04 });
  const registered = JSON.parse(await readFile(join(out, 'preregistered.json'), 'utf8'));
  assert.deepEqual([registered.local_model, registered.cloud_model, registered.case_ids.length, registered.repeat], ['local-test', 'cloud-test', 2, 2]);
  await assert.rejects(runLive({ out, suite, ports, config }), { code: 'EEXIST' });
  await assert.rejects(runLive({ out: out + '-b', suite, ports, config: { arms: ['local', 'self_route'] } }), { message: 'invalid_contract' });
  const only = await runLive({ out: out + '-d', suite, ports, config: { arms: ['cloud'], case_ids: ['single-metric'] } });
  assert.deepEqual(only.records.map(r => r.arm), ['cloud']);
  await assert.rejects(runLive({ out: out + '-c', suite, ports, config: { case_ids: ['no-such-case'] } }), { message: 'invalid_contract' });
});

test('a recorded answer replays as a port, including its failure', async () => {
  const reference = referenceDecision(byId('single-metric').expected);
  assert.deepEqual(await recordedPort({ decision: reference }).plan(), reference);
  await assert.rejects(recordedPort({ decision: null, error: 'invalid_contract' }).plan(), { message: 'invalid_contract' });
  await assert.rejects(recordedPort({ decision: null, error: 'port_failed' }).plan(), { failure: 'recorded_failure' });
});

test('live credentials come from named environment variables only', () => {
  const config = { local: { ...nemotron, credentialEnv: 'ROUTING_TEST_LOCAL' },
    cloud: { command: '/usr/bin/false', model: 'claude-test', baseUrl: 'https://example.invalid', credentialEnv: 'ROUTING_TEST_CLOUD' } };
  assert.throws(() => livePorts(config, { ROUTING_TEST_LOCAL: 'a' }), { message: 'invalid_contract' });
  const ports = livePorts(config, { ROUTING_TEST_LOCAL: 'a', ROUTING_TEST_CLOUD: 'b' });
  assert.deepEqual([ports.local.id, ports.cloud.id], ['nvidia/nemotron-test', 'claude-test']);
});

test('string-encoded nested arguments are decoded only when asked, and reported', async () => {
  const item = byId('relative-period'), reference = referenceDecision(item.expected);
  // The shape a small model actually returns: steps as a JSON string with a surplus closing bracket.
  const encoded = { ...reference.args, steps: JSON.stringify(reference.args.steps) + ']' };
  const run = options => runArm({ arm: 'local', input: item.input, cloud: {}, local: nemotronPort(nemotron,
    { apiKey: 'synthetic', fetchImpl: async () => toolReply('plan', encoded), ...options }) });
  const strict = await run({}), repaired = await run({ normalize: true });
  assert.deepEqual([strict.error, strict.calls[0].repaired, typeof strict.calls[0].rejected.args.steps], ['invalid_contract', false, 'string']);
  assert.deepEqual([repaired.error, repaired.calls[0].repaired, repaired.decision.args.steps.length], [null, true, 2]);
  assert.deepEqual(decodeNested({ steps: '[1,2', objective: '[kept as text]' }), { args: { steps: '[1,2', objective: '[kept as text]' }, repaired: false });
  assert.deepEqual(decodeNested({ steps: [{ filters: '["region=north"]' }] }), { args: { steps: [{ filters: ['region=north'] }] }, repaired: true });
  assert.deepEqual(decodeNested({ steps: [] }), { args: { steps: [] }, repaired: false });
});

test('the local prompt is selectable and the cloud prompt is not affected', async () => {
  const seen = [], item = byId('single-metric'), reference = referenceDecision(item.expected);
  const fetchImpl = async (_url, request) => { seen.push(JSON.parse(request.body).messages[0].content); return toolReply(reference.name, reference.args); };
  await nemotronPort(nemotron, { apiKey: 'synthetic', fetchImpl, prompt: 'tuned' }).plan(item.input);
  await nemotronPort(nemotron, { apiKey: 'synthetic', fetchImpl }).plan(item.input);
  assert.deepEqual(seen, [localPlanPrompt, planPrompt]);
  assert.throws(() => nemotronPort(nemotron, { apiKey: 'synthetic', prompt: 'other' }), { message: 'invalid_contract' });
  assert.equal(/L[1-5]-0\d|P-0\d/.test(localPlanPrompt), false);
});

test('a local run can be paired with saved cloud answers', async () => {
  const base = await mkdtemp(join(tmpdir(), 'routing-pair-')), first = join(base, 'first'), second = join(base, 'second');
  const answer = item => referenceDecision(item.expected), find = text => suite.cases.find(c => c.input.conversation[0].content === text);
  let cloudAsked = 0;
  const ports = { local: { id: 'l', plan: async input => answer(find(input.conversation[0].content)), route: async () => ({ name: 'route_planning', args: { route: 'escalate', reason: 't' } }) },
    cloud: { id: 'c', plan: async request => { cloudAsked++; return { ...answer(find(request.conversation[0].content)), cost_usd: 0.02 }; } } };
  const config = { case_ids: ['single-metric', 'dependent-steps'] };
  await runLive({ out: first, suite, ports, config });
  const { records } = await runLive({ out: second, suite, ports: { local: ports.local, cloud: { id: 'recorded:c' } }, config: { ...config, cloud_records: first } });
  assert.equal(cloudAsked, 2);
  const cloud = records.filter(r => r.arm === 'cloud');
  assert.deepEqual(cloud.map(r => [r.reused, r.score.passed, r.calls[0].cost_usd]), [[true, true, 0.02], [true, true, 0.02]]);
  assert.equal(records.filter(r => r.arm === 'self_route').every(r => r.route === 'cloud' && r.score.passed), true);
  await assert.rejects(runLive({ out: join(base, 'third'), suite, ports, config: { ...config, repeat: 2, cloud_records: first } }), { code: 'ENOENT' });
});

test('thinking is switched on the wire only when asked, and a length stop is labelled', async () => {
  const item = byId('single-metric'), reference = referenceDecision(item.expected), seen = [];
  const reply = () => Response.json({ choices: [{ finish_reason: 'tool_calls', message: { tool_calls: [{ type: 'function',
    function: { name: reference.name, arguments: JSON.stringify(reference.args) } }] } }],
    usage: { prompt_tokens: 40, completion_tokens: 300, completion_tokens_details: { reasoning_tokens: 250 } } });
  const fetchImpl = async (_url, request) => { seen.push(JSON.parse(request.body).chat_template_kwargs); return reply(); };
  const on = await runArm({ arm: 'local', input: item.input, cloud: {}, local: nemotronPort(nemotron, { apiKey: 'synthetic', fetchImpl, thinking: true }) });
  await nemotronPort(nemotron, { apiKey: 'synthetic', fetchImpl }).plan(item.input);
  assert.deepEqual(seen, [{ enable_thinking: true }, { enable_thinking: false }]);
  assert.deepEqual([on.calls[0].reasoning_tokens, on.calls[0].output_tokens, on.score], [250, 300, undefined]);
  const cut = await runArm({ arm: 'local', input: item.input, cloud: {}, local: nemotronPort(nemotron, { apiKey: 'synthetic', thinking: true,
    fetchImpl: async () => Response.json({ choices: [{ finish_reason: 'length', message: { content: '' } }] }) }) });
  assert.deepEqual([cut.error, cut.calls[0].failure], ['port_failed', 'length']);
});

test('a rate-limited local call waits and asks again; other failures are never retried', async () => {
  const item = byId('single-metric'), reference = referenceDecision(item.expected), waits = [];
  let n = 0;
  const limited = nemotronPort(nemotron, { apiKey: 'synthetic', spacingMs: 5, rateLimitWaitMs: 70, wait: async ms => { waits.push(ms); },
    fetchImpl: async () => ++n <= 2 ? new Response('slow down', { status: 429 }) : toolReply(reference.name, reference.args) });
  const out = await runArm({ arm: 'local', input: item.input, local: limited, cloud: {} });
  assert.deepEqual([out.error, n, limited.rateLimited, waits], [null, 3, 2, [5, 70, 5, 70, 5]]);
  let m = 0;
  const stuck = nemotronPort(nemotron, { apiKey: 'synthetic', wait: async () => {}, fetchImpl: async () => { m++; return new Response('', { status: 429 }); } });
  const gaveUp = await runArm({ arm: 'local', input: item.input, local: stuck, cloud: {} });
  assert.deepEqual([gaveUp.error, gaveUp.calls[0].failure, m], ['port_failed', 'transport', 4]);
  let k = 0;
  const broken = nemotronPort(nemotron, { apiKey: 'synthetic', wait: async () => {}, fetchImpl: async () => { k++; return new Response('', { status: 500 }); } });
  await runArm({ arm: 'local', input: item.input, local: broken, cloud: {} });
  assert.equal(k, 1);
});

test('a live run refuses a bad suite or a wrong saved answer before any model is asked', async () => {
  const base = await mkdtemp(join(tmpdir(), 'routing-preflight-')), first = join(base, 'first');
  const answer = item => referenceDecision(item.expected), find = text => suite.cases.find(c => c.input.conversation[0].content === text);
  let localAsked = 0;
  const ports = { local: { id: 'l', plan: async input => { localAsked++; return answer(find(input.conversation[0].content)); },
    route: async () => ({ name: 'route_planning', args: { route: 'escalate', reason: 't' } }) },
    cloud: { id: 'c', plan: async request => answer(find(request.conversation[0].content)) } };
  const config = { case_ids: ['single-metric'] }, recorded = { local: ports.local, cloud: { id: 'recorded:c' } };
  await runLive({ out: first, suite, ports, config });
  const before = localAsked, absent = async name => assert.equal((await readdir(base)).includes(name), false);

  // An oracle the scorer cannot read would otherwise fail after the planners had answered.
  const single = byId('single-metric'), broken = { vocabulary: suite.vocabulary,
    cases: [{ ...single, expected: { decision: 'plan', require: [{ metric: 'orders_count' }], forbid: [{ sql: 'x' }] } }] };
  await assert.rejects(runLive({ out: join(base, 'bad-suite'), suite: broken, ports, config }), { message: 'invalid_contract' });
  // A missing repeat is found before repeat 1 is asked for.
  await assert.rejects(runLive({ out: join(base, 'missing'), suite, ports: recorded, config: { ...config, repeat: 2, cloud_records: first } }), { code: 'ENOENT' });
  // The same case id with a different user turn is a different cloud request.
  const reworded = { vocabulary: suite.vocabulary, cases: [{ ...single,
    input: { ...single.input, conversation: [{ role: 'user', content: 'How many orders were placed in 2024?' }] } }] };
  await assert.rejects(runLive({ out: join(base, 'reworded'), suite: reworded, ports: recorded, config: { ...config, cloud_records: first } }), { message: 'invalid_contract' });
  assert.equal(localAsked, before);
  for (const name of ['bad-suite', 'missing', 'reworded']) await absent(name);
});

test('a cloud boundary failure and the cloud call\'s cost follow the answer into every arm that uses it', async () => {
  const base = await mkdtemp(join(tmpdir(), 'routing-carry-')), first = join(base, 'first'), item = byId('private-context');
  const answer = () => ({ ...referenceDecision(item.expected), usage: { input_tokens: 100, output_tokens: 50 }, cost_usd: 0.02 });
  const wire = [];
  // The request object is clean; only the bytes observed on the wire carry the private value.
  const ports = { local: { id: 'l', plan: async () => ({ name: 'plan', args: { steps: [] } }), // invalid, so every composed arm escalates
    route: async () => ({ name: 'route_planning', args: { route: 'escalate', reason: 't' } }) },
    cloud: { id: 'c', wire, plan: async () => { wire.push({ leaked: item.input.metadata.note }); return answer(); } } };
  const config = { case_ids: [item.id] };
  const live = await runLive({ out: first, suite, ports, config });
  const routes = Object.fromEntries(live.records.map(r => [r.arm, r.route]));
  assert.deepEqual(routes, { local: 'local', cloud: 'cloud', self_route: 'cloud', signal_rule: 'cloud', fallback: 'cloud' });
  assert.deepEqual(Object.fromEntries(live.records.map(r => [r.arm, r.boundary_ok])),
    { local: true, cloud: false, self_route: false, signal_rule: false, fallback: false });
  const routed = live.records.find(r => r.arm === 'self_route');
  assert.deepEqual(routed.calls.map(c => [c.port, c.cost_usd, c.input_tokens]), [['local', null, null], ['cloud', 0.02, 100]]);
  assert.equal(live.summary.resources.self_route.cloud.cost_usd, live.summary.resources.signal_rule.cloud.cost_usd);
  // Reusing the saved answer keeps the verdict that saw the wire.
  const again = await runLive({ out: join(base, 'second'), suite, ports: { local: ports.local, cloud: { id: 'recorded:c' } }, config: { ...config, cloud_records: first } });
  assert.deepEqual(Object.fromEntries(again.records.map(r => [r.arm, r.boundary_ok])),
    { local: true, cloud: false, self_route: false, signal_rule: false, fallback: false });
});

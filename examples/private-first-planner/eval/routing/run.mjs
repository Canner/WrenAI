// Planner routing evaluation entry.
//   node eval/routing/run.mjs validate [CASES VOCABULARY]
//   node eval/routing/run.mjs scripted NEW_OUTPUT [CASES VOCABULARY]
//   node eval/routing/run.mjs live NEW_OUTPUT CONFIG
// validate and scripted are offline. `scripted` exercises the pipeline with
// scripted ports; it says nothing about the quality of any model. `live` calls
// the configured models and can incur charges.
import { mkdir, readFile, writeFile } from 'node:fs/promises';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { digest, immutable, requireThat } from '../../contracts.mjs';
import { admitVocabulary, decisionContract, parseDecision2, planSignals } from '../../planner/plan2.mjs';
import { claudePort, nemotronPort, recordedPort } from './ports.mjs';
import { promptVersion } from './prompt.mjs';
import { arms, cloudPlannerRequest, defaultRule, replayArm, runArm, shouldEscalate } from './arms.mjs';
import { referenceDecision, scoreBoundary, scorePlan, scorerVersion } from './score.mjs';

const fixtures = fileURLToPath(new URL('./fixtures/', import.meta.url));
const capabilities = [{ id: 'analytics', description: 'Private read-only analysis' }];
const priorTurn = '（已記錄上一輪需求）';

export async function loadSuite(casesPath = join(fixtures, 'cases.json'), vocabularyPath) {
  const file = JSON.parse(await readFile(casesPath, 'utf8'));
  const vocabulary = admitVocabulary(JSON.parse(await readFile(
    vocabularyPath ?? resolve(dirname(casesPath), file.vocabulary), 'utf8')));
  requireThat(/^\d{4}-\d{2}-\d{2}$/.test(file.as_of) && Array.isArray(file.cases) && file.cases.length > 0
    && new Set(file.cases.map(c => c.id)).size === file.cases.length);
  const cases = file.cases.map(item => {
    requireThat(/^[A-Za-z0-9_-]{1,80}$/.test(item.id) && Array.isArray(item.turns) && item.turns.length > 0
      && item.turns.every(t => typeof t === 'string' && t.length > 0) && item.expected
      && (item.expected.decision || Array.isArray(item.expected.decision_any)));
    const conversation = item.turns.flatMap((content, i) => i === 0 ? [{ role: 'user', content }]
      : [{ role: 'assistant', content: priorTurn }, { role: 'user', content }]);
    return { id: item.id, level: item.level, features: item.features ?? {}, expected: item.expected,
      input: { conversation, capabilities, vocabulary, asOf: file.as_of,
        metadata: item.private_metadata_canary ? { note: item.private_metadata_canary } : null } };
  });
  return immutable({ vocabulary, cases });
}

// Every case must be answerable under the contract and accepted by its own oracle.
export function validateSuite({ vocabulary, cases }) {
  return cases.map(item => {
    try {
      const reference = referenceDecision(item.expected);
      const decision = parseDecision2(reference.name, reference.args, vocabulary);
      const score = scorePlan(decision, item.expected);
      return { id: item.id, parsed: true, passed: score.passed, checks: score.checks };
    } catch { return { id: item.id, parsed: false, passed: false }; }
  });
}

// Scripted ports: the cloud port returns the reference plan; the local port
// returns it only for requests the default rule would keep local, and otherwise
// a truncated plan. This fixes the pipeline's behaviour, not a model's.
export function scriptedPorts(item, vocabulary) {
  const reference = referenceDecision(item.expected), usage = { input_tokens: 20, output_tokens: 10 };
  const hard = reference.name === 'plan' && shouldEscalate(planSignals(reference.args, vocabulary), defaultRule) !== null;
  const truncated = () => ({ name: 'plan', args: { ...reference.args, request_kind: 'specified',
    steps: [{ ...reference.args.steps[0], depends_on: [], derive: null, top_n: null }] } });
  return {
    local: {
      plan: async () => ({ ...(hard ? truncated() : reference), usage }),
      route: async () => ({ name: 'route_planning', args: { route: hard ? 'escalate' : 'local', reason: 'scripted' }, usage }),
    },
    cloud: { plan: async () => ({ ...reference, usage }) },
  };
}

function summarize(records) {
  const groups = {};
  for (const record of records) {
    const group = groups[record.arm] ??= { total: 0, passed: 0, routed_cloud: 0, cloud_calls: 0, boundary_ok: 0, by_level: {} };
    const level = group.by_level[record.level] ??= { total: 0, passed: 0 };
    group.total++; level.total++;
    if (record.score.passed) { group.passed++; level.passed++; }
    if (record.route === 'cloud') group.routed_cloud++;
    group.cloud_calls += record.calls.filter(c => c.port === 'cloud').length;
    if (record.boundary_ok) group.boundary_ok++;
  }
  return groups;
}

export async function runScripted({ out, suite, rule = defaultRule }) {
  await mkdir(out, { mode: 0o700 }); // Existing runs are immutable, including failed runs.
  const write = (name, value) => writeFile(join(out, name), JSON.stringify(value, null, 2) + '\n', { flag: 'wx', mode: 0o600 });
  const records = [];
  for (const item of suite.cases) {
    const ports = scriptedPorts(item, suite.vocabulary), byArm = {};
    for (const arm of arms) {
      const outcome = byArm[arm] = await runArm({ arm, input: item.input, rule, ...ports });
      records.push({ case_id: item.id, level: item.level, ...outcome, score: scorePlan(outcome.decision, item.expected),
        boundary_ok: scoreBoundary(outcome.cloud_requests, [...(item.expected.cloud_request_must_not_contain ?? []),
          ...(item.input.metadata ? [item.input.metadata.note] : [])]) });
    }
    // The replay must agree with the live composition, or offline rule fitting is not trustworthy.
    for (const arm of ['signal_rule', 'fallback']) {
      const replayed = replayArm({ arm, localRecord: byArm.local, cloudRecord: byArm.cloud, vocabulary: suite.vocabulary, rule });
      requireThat(replayed.route === byArm[arm].route
        && JSON.stringify(replayed.decision) === JSON.stringify(byArm[arm].decision));
    }
  }
  for (const record of records) await write(`${record.case_id}-${record.arm}.json`, record);
  const summary = { version: 'planner-routing-summary/1', mode: 'scripted', model_quality_measured: false,
    scorer: scorerVersion, rule, cases: suite.cases.length, arms: summarize(records) };
  await write('summary.json', summary);
  return { summary, records };
}

const pick = ({ arm, route, escalation_reason, signals, decision, error, calls, cloud_requests }) => {
  requireThat(arm === 'cloud' && Array.isArray(calls) && Array.isArray(cloud_requests));
  return { arm, route, escalation_reason, signals, decision, error, calls, cloud_requests };
};
const median = values => { const sorted = values.filter(Number.isFinite).sort((a, b) => a - b);
  return sorted.length ? sorted[Math.floor((sorted.length - 1) / 2)] : null; };
function resources(records) {
  const out = {};
  for (const arm of new Set(records.map(r => r.arm))) {
    const mine = records.filter(r => r.arm === arm), calls = mine.flatMap(r => r.calls);
    const sum = (port, key) => { const values = calls.filter(c => c.port === port).map(c => c[key]);
      return values.length && values.every(Number.isFinite) ? values.reduce((a, b) => a + b, 0) : null; };
    out[arm] = { elapsed_ms_p50: median(mine.map(r => r.calls.reduce((n, c) => n + (c.elapsed_ms ?? NaN), 0))),
      failed_calls: calls.filter(c => c.status === 'failed').length,
      local: { input_tokens: sum('local', 'input_tokens'), output_tokens: sum('local', 'output_tokens') },
      cloud: { input_tokens: sum('cloud', 'input_tokens'), output_tokens: sum('cloud', 'output_tokens'), cost_usd: sum('cloud', 'cost_usd') } };
  }
  return out;
}

// Live run. `local` and `cloud` are asked once per case and repeat. self_route
// adds one live routing call and reuses those answers; signal_rule and fallback
// are replayed from them. A failed call is recorded and never replaced.
export async function runLive({ out, suite, ports, config }) {
  const requested = config.arms ?? arms, repeat = config.repeat ?? 1, rule = config.rule ?? defaultRule;
  requireThat(requested.every(a => arms.includes(a)) && new Set(requested).size === requested.length
    && requested.some(a => ['local', 'cloud'].includes(a))
    && (requested.every(a => ['local', 'cloud'].includes(a)) || ['local', 'cloud'].every(a => requested.includes(a)))
    && Number.isSafeInteger(repeat) && repeat > 0 && repeat <= 10
    && Array.isArray(rule.any) && Number.isSafeInteger(rule.min_steps));
  const selected = config.case_ids ? suite.cases.filter(c => config.case_ids.includes(c.id)) : suite.cases;
  requireThat(selected.length > 0 && (!config.case_ids || selected.length === config.case_ids.length));
  // Everything that can fail without a model is checked before the first call and before the output
  // directory exists: a case its own oracle rejects, and a saved cloud answer that is missing or was
  // given to a different request. Either would otherwise surface after earlier cases were paid for.
  requireThat(validateSuite({ vocabulary: suite.vocabulary, cases: selected }).every(result => result.passed));
  const saved = new Map();
  if (config.cloud_records && requested.includes('cloud')) for (let r = 1; r <= repeat; r++) for (const item of selected) {
    const record = JSON.parse(await readFile(join(resolve(config.cloud_records), `${item.id}-cloud-${r}.json`), 'utf8'));
    requireThat(record.case_id === item.id && record.repeat === r && typeof record.boundary_ok === 'boolean'
      && JSON.stringify(record.cloud_requests) === JSON.stringify([cloudPlannerRequest(item.input)]));
    saved.set(`${item.id}-${r}`, record);
  }
  await mkdir(out, { mode: 0o700 });
  const write = (name, value) => writeFile(join(out, name), JSON.stringify(value, null, 2) + '\n', { flag: 'wx', mode: 0o600 });
  await write('preregistered.json', { version: 'planner-routing-run/1', mode: 'live', started_at: new Date().toISOString(),
    scorer: scorerVersion, prompt: promptVersion, decision_contract: decisionContract, rule, repeat, arms: requested,
    local_model: ports.local.id, cloud_model: ports.cloud.id, local_prompt: config.local?.prompt ?? 'shared',
    local_normalize: config.local?.normalize ?? false, local_thinking: config.local?.thinking ?? false, cloud_records: config.cloud_records ?? null, cases_digest: digest(selected.map(c => ({ id: c.id, input: c.input, expected: c.expected }))),
    case_ids: selected.map(c => c.id), sample_policy: 'No replacement and no retry. Composed arms reuse the local and cloud answers of the same case and repeat.' });
  const records = [];
  // `inherited` carries the verdict of the cloud call an outcome reuses. That verdict saw the bytes on the
  // wire; a reused or composed outcome only has the request object, so it cannot clear a failure on its own.
  const keep = async (item, r, outcome, wire = [], inherited = true) => {
    const record = { case_id: item.id, level: item.level, repeat: r, ...outcome, score: scorePlan(outcome.decision, item.expected),
      boundary_ok: inherited && scoreBoundary([...outcome.cloud_requests, ...wire], [...(item.expected.cloud_request_must_not_contain ?? []),
        ...(item.input.metadata ? [item.input.metadata.note] : [])]) };
    records.push(record); await write(`${item.id}-${outcome.arm}-${r}.json`, record);
    return record;
  };
  for (let r = 1; r <= repeat; r++) for (const item of selected) {
    const live = { input: item.input, rule, local: ports.local, cloud: ports.cloud };
    const local = requested.includes('local') ? await keep(item, r, await runArm({ ...live, arm: 'local' })) : null;
    const sent = ports.cloud.wire?.length ?? 0;
    // cloud_records pairs a new local run with cloud answers already paid for: same case, same repeat.
    const cloud = !requested.includes('cloud') ? null : config.cloud_records
      ? await keep(item, r, { ...pick(saved.get(`${item.id}-${r}`)), reused: true }, [], saved.get(`${item.id}-${r}`).boundary_ok)
      : await keep(item, r, await runArm({ ...live, arm: 'cloud' }), ports.cloud.wire?.slice(sent) ?? []);
    const composed = outcome => keep(item, r, outcome, [], outcome.route !== 'cloud' || cloud.boundary_ok);
    if (requested.includes('self_route')) {
      const routed = await runArm({ arm: 'self_route', input: item.input,
        local: { route: ports.local.route, plan: recordedPort(local).plan }, cloud: recordedPort(cloud) });
      // Only the routing call is new. The plan it selects was already asked for, so its usage, cost and time
      // are that call's, as they are for signal_rule and fallback; the replay itself measured nothing.
      await composed({ ...routed, calls: [routed.calls[0], ...(routed.route === 'cloud' ? cloud : local).calls], composed: true });
    }
    for (const arm of ['signal_rule', 'fallback']) if (requested.includes(arm)) await composed(
      replayArm({ arm, localRecord: local, cloudRecord: cloud, vocabulary: suite.vocabulary, rule }));
  }
  const summary = { version: 'planner-routing-summary/1', mode: 'live', model_quality_measured: true, scorer: scorerVersion,
    prompt: promptVersion, rule, repeat, cases: selected.length, local_model: ports.local.id, cloud_model: ports.cloud.id,
    local_rate_limit_waits: ports.local.rateLimited ?? 0, arms: summarize(records), resources: resources(records) };
  await write('summary.json', summary);
  return { summary, records };
}

// Credentials are named by environment variable in the config, never stored in it.
export function livePorts(config, env = process.env) {
  const key = name => { requireThat(typeof name === 'string' && typeof env[name] === 'string' && env[name].length > 0); return env[name]; };
  const { credentialEnv: localEnv, prompt, normalize, thinking, spacingMs, ...local } = config.local, { credentialEnv: cloudEnv, ...cloud } = config.cloud;
  return { local: nemotronPort(local, { apiKey: key(localEnv), prompt, normalize, thinking, spacingMs }),
    cloud: config.cloud_records ? { id: `recorded:${cloud.model}` } : claudePort(cloud, { apiKey: key(cloudEnv) }) };
}

export async function main(argv = process.argv.slice(2)) {
  const [command, ...rest] = argv;
  if (command === 'validate') {
    requireThat(rest.length === 0 || rest.length === 2);
    const results = validateSuite(await loadSuite(...rest.map(p => resolve(p))));
    const failed = results.filter(r => !r.passed);
    console.log(JSON.stringify({ cases: results.length, passed: results.length - failed.length, failed }, null, 2));
    if (failed.length) process.exitCode = 1;
    return results;
  }
  if (command === 'live') {
    // Explicit opt-in: this is the only command that calls a model and can incur charges.
    requireThat(rest.length === 2);
    const config = JSON.parse(await readFile(resolve(rest[1]), 'utf8'));
    const result = await runLive({ out: resolve(rest[0]), config, ports: livePorts(config),
      suite: await loadSuite(resolve(config.cases), config.vocabulary && resolve(config.vocabulary)) });
    console.log(JSON.stringify(result.summary, null, 2));
    return result;
  }
  requireThat(command === 'scripted' && (rest.length === 1 || rest.length === 3));
  const [out, ...paths] = rest.map(p => resolve(p));
  const result = await runScripted({ out, suite: await loadSuite(...paths) });
  console.log(JSON.stringify(result.summary, null, 2));
  return result;
}
if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main().catch(() => { console.error('routing_eval_configuration_or_execution_failed'); process.exitCode = 1; });
}

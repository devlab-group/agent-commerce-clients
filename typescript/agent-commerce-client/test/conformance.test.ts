import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AgentCommerceError, createAgentCommerceClient, memorySpendStore } from '../src/index';
import type { Attempt } from '../src/index';
import { GATEWAY, account, fixture, micro, scenarios, scripted, signed, toResponse, utcDay } from './support';
import type { MockResponse, Recorded } from './support';

const KNOWN_EXPECT_KEYS = new Set([
  'tools',
  'toolNames',
  'needsApproval',
  'skipped',
  'error',
  'requests',
  'signatures',
  'signedOffer',
  'paymentIdentifier',
  'result',
  'spentAfter',
]);
const KNOWN_STEP_KEYS = new Set(['requests', 'signatures', 'payment', 'result', 'error', 'openAttempts', 'spentAfter']);

function options(config: Record<string, unknown>, extra: Record<string, unknown> = {}) {
  const merged: Record<string, unknown> = { ...scenarios.defaults, ...config };
  for (const key of Object.keys(merged)) if (merged[key] === null) delete merged[key];
  const { maxPerCall, maxPerDay, ...rest } = merged;
  return { ...rest, limits: { maxPerCall, maxPerDay }, wallet: account, ...extra } as never;
}

function expectError(
  error: unknown,
  expected: { code: string; status?: number; messageContains?: string[]; messageExcludes?: string[] },
) {
  expect(error).toBeInstanceOf(AgentCommerceError);
  expect((error as AgentCommerceError).code).toBe(expected.code);
  if (expected.status !== undefined) expect((error as AgentCommerceError).status).toBe(expected.status);
  // The message starts with the code because frameworks often show the model only the message
  expect((error as Error).message.startsWith(`${expected.code}: `)).toBe(true);
  expect((error as Error).message).not.toContain(scenarios.testSignerPrivateKey);
  for (const part of expected.messageContains ?? []) expect((error as Error).message).toContain(part);
  for (const part of expected.messageExcludes ?? []) expect((error as Error).message).not.toContain(part);
}

async function failure(promise: Promise<unknown>) {
  try {
    await promise;
  } catch (error) {
    return error;
  }
  throw new Error('expected the call to fail');
}

beforeEach(() => {
  // Pin the UTC day to keep spentToday and the day key from straddling midnight
  vi.useFakeTimers({ toFake: ['Date'] });
  vi.setSystemTime(new Date('2026-11-13T12:00:00Z'));
});
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

it('loads a non-trivial suite', () => {
  expect(scenarios.version).toBe(1);
  expect(scenarios.config.length).toBeGreaterThan(0);
  expect(scenarios.discovery.length).toBeGreaterThan(0);
  expect(scenarios.invocations.length).toBeGreaterThan(0);
  expect(scenarios.attempts.length).toBeGreaterThan(0);
});

describe('conformance: config', () => {
  for (const scenario of scenarios.config) {
    it(scenario.name, () => {
      const create = () => createAgentCommerceClient(options(scenario.config, { fetch: scripted([]).fetch }));
      if (scenario.expect === 'ok') {
        expect(create).not.toThrow();
      } else {
        expect(scenario.expect).toBe('error');
        expect(create).toThrow();
        // A configuration error is a plain Error, not one of the runtime codes
        expect(create).not.toThrow(AgentCommerceError);
      }
    });
  }
});

describe('conformance: discovery', () => {
  for (const scenario of scenarios.discovery) {
    it(scenario.name, async () => {
      for (const key of Object.keys(scenario.expect)) expect(KNOWN_EXPECT_KEYS.has(key)).toBe(true);
      const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
      const response: MockResponse = scenario.resources
        ? { status: 200, body: fixture(scenario.resources) }
        : scenario.response;
      const mock = scripted([response]);
      const client = createAgentCommerceClient(options(scenario.config, { fetch: mock.fetch }));

      if (scenario.expect.error) {
        expectError(await failure(client.listTools()), scenario.expect.error);
        expect(mock.requests.map((request) => request.redirect)).toEqual(['manual']);
        return;
      }
      const tools = await client.listTools();
      expect(mock.requests).toHaveLength(1);
      expect(mock.requests[0]).toMatchObject({ url: `${GATEWAY}/api/resources`, method: 'GET' });

      if (scenario.expect.tools) expect(tools).toEqual(scenario.expect.tools);
      if (scenario.expect.toolNames) expect(tools.map((t) => t.name)).toEqual(scenario.expect.toolNames);
      if (scenario.expect.needsApproval) {
        expect(Object.fromEntries(tools.map((t) => [t.name, t.needsApproval]))).toEqual(scenario.expect.needsApproval);
      }
      if (scenario.expect.skipped) {
        const messages = warn.mock.calls.map((call) => String(call[0]));
        expect(messages).toHaveLength(scenario.expect.skipped.length);
        for (const id of scenario.expect.skipped) {
          expect(messages.filter((m) => m.includes(`"${id}"`))).toHaveLength(1);
        }
      }
    });
  }
});

describe('conformance: invocations', () => {
  for (const scenario of scenarios.invocations) {
    it(scenario.name, async () => {
      for (const key of Object.keys(scenario.expect)) expect(KNOWN_EXPECT_KEYS.has(key)).toBe(true);
      const store = memorySpendStore();
      if (scenario.spentToday) await store.add(utcDay(), micro(scenario.spentToday));
      const mock = scripted(scenario.responses);
      const client = createAgentCommerceClient(options(scenario.config, { fetch: mock.fetch, spendStore: store }));

      const { resource, input } = scenario.call;
      const outcome = client.invoke(resource, input);
      if (scenario.expect.error) {
        expectError(await failure(outcome), scenario.expect.error);
      } else {
        const result = await outcome;
        const { status, body, payment } = scenario.expect.result;
        expect(result).toEqual({ status, body, payment: payment === null ? null : fixture(payment), redelivered: false });
      }

      expect(mock.state.overrun).toBe(false);
      expect(mock.requests.every((request) => request.redirect === 'manual')).toBe(true);
      expect(mock.requests).toHaveLength(scenario.expect.requests);
      expect(signed(mock.requests)).toHaveLength(scenario.expect.signatures);
      expect(mock.requests[0]).toMatchObject({
        url: `${GATEWAY}/api/resources/${resource}/invoke`,
        method: 'POST',
        body: JSON.stringify(input),
      });
      const payload = () => {
        const header = signed(mock.requests)[0]?.headers.get('payment-signature') ?? '';
        return JSON.parse(Buffer.from(header, 'base64').toString('utf8'));
      };
      if (scenario.expect.signedOffer) expect(payload().accepted).toMatchObject(scenario.expect.signedOffer);
      if (scenario.expect.paymentIdentifier !== undefined) {
        // The gateway refuses a payment that changes any declared field, therefore only the id may be new
        const { extensions } = fixture(scenario.responses[0].paymentRequired);
        const { id, ...info } = payload().extensions['payment-identifier'].info;
        expect({ ...payload().extensions['payment-identifier'], info }).toEqual(extensions['payment-identifier']);
        if (scenario.expect.paymentIdentifier) expect(id).toMatch(/^[A-Za-z0-9_-]{16,128}$/);
        else expect(id).toBeUndefined();
      }
      expect(await store.add(utcDay(), 0n)).toBe(micro(scenario.expect.spentAfter));
    });
  }
});

describe('conformance: attempts', () => {
  const START = new Date('2026-11-13T12:00:00Z').getTime();
  const RPC = 'https://rpc.example.com';
  const FINALIZED = '0x64';
  const paymentOf = (request: Recorded) => JSON.parse(Buffer.from(request.headers.get('payment-signature')!, 'base64').toString());

  for (const scenario of scenarios.attempts) {
    it(scenario.name, async () => {
      const store = memorySpendStore();
      const attempts = new Map<string, Attempt>();
      let mock = scripted([]);
      let chain:
        | { finalizedAfter?: number; used?: boolean; usedAtFinalized?: boolean | null; chainId?: number; networkError?: boolean }
        | undefined;
      let sent: Recorded | undefined;

      const rpc = async (init?: RequestInit) => {
        if (!chain || chain.networkError) throw new TypeError('fetch failed');
        const { method, params } = JSON.parse(init!.body as string);
        const { authorization } = paymentOf(sent!).payload;
        const state = `0xe94a0102${authorization.from.slice(2).toLowerCase().padStart(64, '0')}${authorization.nonce.slice(2)}`;
        const finalized = { number: FINALIZED, timestamp: `0x${(START / 1000 + (chain.finalizedAfter ?? 0)).toString(16)}` };
        const block = method === 'eth_call' ? params[1] : undefined;
        expect([undefined, 'latest', FINALIZED]).toContain(block);
        const used = block === FINALIZED && chain.usedAtFinalized !== undefined ? chain.usedAtFinalized : (chain.used ?? false);
        if (used === null) {
          return new Response(JSON.stringify({ jsonrpc: '2.0', id: 1, error: { code: -32000, message: 'no state' } }));
        }
        const answers: Record<string, [unknown[], unknown]> = {
          eth_chainId: [[], `0x${(chain.chainId ?? 84532).toString(16)}`],
          eth_getBlockByNumber: [['finalized', false], finalized],
          eth_call: [[{ to: paymentOf(sent!).accepted.asset, data: state }, block], `0x${(used ? '1' : '0').padStart(64, '0')}`],
        };
        const [expected, result] = answers[method]!;
        expect(params).toEqual(expected);
        return new Response(JSON.stringify({ jsonrpc: '2.0', id: 1, result }));
      };
      const fetch = (url: string | URL | Request, init?: RequestInit) => (String(url) === RPC ? rpc(init) : mock.fetch(url, init));
      const start = (changes: Record<string, unknown>) =>
        createAgentCommerceClient(options({ ...scenario.config, ...changes }, { fetch, spendStore: store, attemptStore: attempts }));
      let client = start({});

      let elapsed = 0;
      for (const { after = 0, config, call, rpc: node, responses, expect: expected } of scenario.steps) {
        for (const key of Object.keys(expected)) expect(KNOWN_STEP_KEYS.has(key)).toBe(true);
        if (config) client = start(config);
        elapsed += after;
        vi.setSystemTime(START + elapsed * 1000);
        mock = scripted(responses);
        chain = node;

        const outcome = client.invoke(call.resource, call.input);
        if (expected.error) {
          const error = await failure(outcome);
          expectError(error, expected.error);
          const { attemptId } = error as AgentCommerceError;
          if (expected.error.attemptId) expect(attempts.has(attemptId!)).toBe(true);
          else expect(attemptId).toBeUndefined();
        } else {
          expect(await outcome).toEqual({ redelivered: false, ...expected.result, payment: fixture(expected.result.payment) });
        }

        expect(mock.state.overrun).toBe(false);
        expect(mock.requests).toHaveLength(expected.requests);
        const payments = signed(mock.requests);
        expect(payments).toHaveLength(expected.signatures);
        if (payments[0]) {
          const header = (request?: Recorded) => request?.headers.get('payment-signature');
          if (expected.payment === 'same') expect(header(payments[0])).toBe(header(sent));
          else expect(header(payments[0])).not.toBe(header(sent));
          sent = payments[0];
        }
        expect(attempts.size).toBe(expected.openAttempts);
        expect(await store.add(utcDay(), 0n)).toBe(micro(expected.spentAfter));
      }
    });
  }
});

it('toResponse base64-encodes fixtures the way the gateway does', () => {
  const response = toResponse({ status: 402, paymentRequired: 'payment-required.json' });
  const header = response.headers.get('PAYMENT-REQUIRED') ?? '';
  expect(JSON.parse(Buffer.from(header, 'base64').toString('utf8'))).toEqual(fixture('payment-required.json'));
});

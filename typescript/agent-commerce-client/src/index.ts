import { ExactEvmScheme } from '@x402/evm/exact/client';
import type { ClientEvmSigner } from '@x402/evm';
import { decodePaymentResponseHeader, x402Client, x402HTTPClient } from '@x402/fetch';
import type { PaymentRequired } from '@x402/fetch';

/** Client failure categories; see {@link AgentCommerceError} */
export type ErrorCode =
  | 'INPUT_INVALID'
  | 'LIMIT_EXCEEDED'
  | 'NETWORK_NOT_ALLOWED'
  | 'PAYMENT_FAILED'
  | 'PAYMENT_UNRESOLVED'
  | 'BACKEND_ERROR'
  | 'GATEWAY_UNREACHABLE';

/**
 * Client runtime failure with a short message for the model.
 * Client-generated messages omit secrets and start with the error code.
 */
export class AgentCommerceError extends Error {
  readonly code: ErrorCode;
  /** HTTP status, set for `BACKEND_ERROR` */
  readonly status?: number;
  /** ID of the open payment, for use with {@link AgentCommerceClient.checkAttempt} */
  readonly attemptId?: string;

  constructor(code: ErrorCode, message: string, status?: number, attemptId?: string) {
    super(`${code}: ${message}`);
    this.name = 'AgentCommerceError';
    this.code = code;
    if (status !== undefined) this.status = status;
    if (attemptId !== undefined) this.attemptId = attemptId;
  }
}

/** Daily spending counter in USDC base units (6 decimals) */
export interface SpendStore {
  /**
   * Atomically adds `amount` (negative to roll back) to the total of the UTC
   * day `day` (`YYYY-MM-DD`) and returns the new total
   */
  add(day: string, amount: bigint): bigint | Promise<bigint>;
}

/** A signed payment stored as plain JSON for a possible repeat call */
export interface Attempt {
  /** EIP-3009 authorization nonce that identifies this attempt */
  id: string;
  /** SHA-256 hash of the payer address, gateway URL, resource ID and input */
  call: string;
  resource: string;
  network: string;
  /** Address of the USDC token contract */
  asset: string;
  payer: string;
  /** Amount reserved as a string in USDC base units (6 decimals) */
  amount: string;
  /** UTC day (`YYYY-MM-DD`) when the client reserved the amount */
  day: string;
  /** Unix timestamp in seconds when the payment authorization expires */
  expiresAt: number;
  /** Keep the `PAYMENT-SIGNATURE` value private because it can grant access to the paid response */
  payment: string;
}

/** Stores open attempts by ID, for example in a `Map<string, Attempt>` */
export interface AttemptStore {
  get(id: string): Attempt | undefined | Promise<Attempt | undefined>;
  /** Must finish writing before returning or resolving so the client can safely send the payment */
  set(id: string, attempt: Attempt): unknown;
  /** Must remove the attempt atomically and return true only if it existed */
  delete(id: string): boolean | Promise<boolean>;
  values(): Iterable<Attempt> | Promise<Iterable<Attempt>>;
}

/**
 * `paid` means the nonce is used. An unused nonce stays `pending` until a finalized
 * block reaches expiry, then becomes `unpaid`. A failed or missing RPC check gives `unknown`.
 */
export type AttemptStatus = 'paid' | 'unpaid' | 'pending' | 'unknown';

export interface AgentCommerceOptions {
  /** Gateway base URL, `http` or `https` */
  gatewayUrl: string;
  /** Wallet object such as a viem account; raw private keys are refused */
  wallet: ClientEvmSigner;
  /** Allowed EVM networks from the supported set, for example `eip155:84532` */
  networks: string[];
  /** Non-negative USDC limits as decimal strings with up to 6 decimal places */
  limits: { maxPerCall: string; maxPerDay: string };
  /** Allowlist of resource ids; every eligible resource when omitted */
  resources?: string[];
  /** Must be `true` before any mainnet network is accepted */
  allowMainnet?: boolean;
  /** Approval requirement recorded on tools, default `paid` */
  approval?: 'paid' | 'always' | 'never';
  /** Daily spending counter, process memory by default */
  spendStore?: SpendStore;
  /** Store for open payment attempts, kept in memory by default */
  attemptStore?: AttemptStore;
  /** JSON-RPC URLs keyed by network for checking open payments on chain */
  rpcUrls?: Record<string, string>;
  /** Gateway and JSON-RPC requests use `globalThis.fetch` unless you supply `fetch` */
  fetch?: typeof fetch;
}

export interface ResourceTool {
  name: string;
  description: string;
  inputSchema: Record<string, unknown>;
  paid: boolean;
  needsApproval: boolean;
}

/** Decoded `PAYMENT-RESPONSE` header: network, transaction hash, payer */
export type Payment = ReturnType<typeof decodePaymentResponseHeader>;

export interface InvokeResult {
  status: number;
  body: unknown;
  payment: Payment | null;
  /** True if the gateway returned the stored response of an earlier call */
  redelivered: boolean;
}

export interface AgentCommerceClient {
  listTools(): Promise<ResourceTool[]>;
  /**
   * Invoke a resource and pay if required. For a matching open attempt, reuse the
   * saved payment unless the chain shows it expired unused. In that case the call
   * can make a new payment.
   */
  invoke(resource: string, input?: Record<string, unknown>): Promise<InvokeResult>;
  /**
   * Check an open payment through `rpcUrls` without contacting the gateway.
   * Returns `undefined` if the attempt isn't open. An `unpaid` result closes the
   * attempt and releases the reservation for the original UTC day.
   */
  checkAttempt(id: string): Promise<AttemptStatus | undefined>;
}

/** Create a spend store in process memory */
export function memorySpendStore(): SpendStore {
  const totals = new Map<string, bigint>();
  return {
    add(day, amount) {
      const total = (totals.get(day) ?? 0n) + amount;
      totals.set(day, total);
      return total;
    },
  };
}

// Supported EVM networks and their USDC contracts; local Anvil allows any asset
const NETWORKS = new Map<string, { mainnet: boolean; usdc?: string }>([
  ['eip155:31337', { mainnet: false }],
  ['eip155:84532', { mainnet: false, usdc: '0x036CbD53842c5426634e7929541eC2318f3dCF7e' }],
  ['eip155:421614', { mainnet: false, usdc: '0x75faf114eafb1BDbe2F0316DF893fd58CE46AA4d' }],
  ['eip155:8453', { mainnet: true, usdc: '0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913' }],
  ['eip155:1', { mainnet: true, usdc: '0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48' }],
  ['eip155:137', { mainnet: true, usdc: '0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359' }],
  ['eip155:42161', { mainnet: true, usdc: '0xaf88d065e77c8cC2239327C5EDb3A432268e5831' }],
  ['eip155:43114', { mainnet: true, usdc: '0xB97EF9Ef8734C71904D8002F8b6Bc66Dd9c48a6E' }],
]);
const TIMEOUT_MS = 60_000;
// Bytes in one response
const MAX_BODY = 10 * 1024 * 1024;
// A lost reply can block the same call until the payment expires, and the gateway chooses that time
const MAX_VALIDITY_SECONDS = 3600;
const MAYBE_SENT = '; a payment may have been sent, repeat the call to check';
// Function selector for the USDC contract's authorizationState(address authorizer, bytes32 nonce)
const AUTHORIZATION_STATE = '0xe94a0102';

// Accept bare gateway codes and x402 reason tokens for error details
const token = (value: unknown, pattern: RegExp) =>
  typeof value === 'string' && pattern.test(value) ? value : undefined;
const gatewayToken = (value: unknown) => token(value, /^[A-Z_]{1,64}$/);
const reasonToken = (value: unknown) => token(value, /^[a-z0-9_]{1,64}$/);
const detail = (...tokens: (string | undefined)[]) => {
  const text = tokens.filter(Boolean).join(', ');
  return text ? ` (${text})` : '';
};

function toMicro(name: string, value: unknown): bigint {
  if (typeof value !== 'string' || !/^\d+(\.\d{1,6})?$/.test(value)) {
    throw new TypeError(`${name} must be a non-negative decimal string with at most 6 decimals`);
  }
  const [whole, fraction = ''] = value.split('.');
  return BigInt(whole + fraction.padEnd(6, '0'));
}

// Ignore JSON object key order when matching a call to an open attempt
async function callId(...parts: unknown[]): Promise<string> {
  const sorted = JSON.stringify(parts, (_key, value) =>
    typeof value === 'object' && value !== null && !Array.isArray(value)
      ? Object.fromEntries(Object.keys(value).sort().map((key) => [key, value[key]]))
      : value,
  );
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(sorted));
  return Array.from(new Uint8Array(digest), (byte) => byte.toString(16).padStart(2, '0')).join('');
}

async function readBody(response: Response): Promise<string> {
  const decoder = new TextDecoder();
  let text = '';
  let size = 0;
  for await (const chunk of response.body ?? []) {
    size += chunk.length;
    if (size > MAX_BODY) throw new RangeError('response body is too large');
    text += decoder.decode(chunk, { stream: true });
  }
  return text + decoder.decode();
}

const has = (list: unknown, item: string) => Array.isArray(list) && list.includes(item);

interface Reply {
  status: number;
  headers: Headers;
  text: string;
}

interface Resource {
  id: string;
  name?: string;
  description?: string;
  inputSchema?: Record<string, unknown>;
  pricing?: { type?: string; amount?: string; currency?: string };
  exposedVia?: string[];
  paymentMethods?: string[];
}

/** Create a client, throwing if configuration is invalid */
export function createAgentCommerceClient(options: AgentCommerceOptions): AgentCommerceClient {
  if (typeof options !== 'object' || options === null) throw new TypeError('options are required');
  const { gatewayUrl, wallet, networks, resources: allowlist, allowMainnet, approval = 'paid' } = options;

  if (typeof gatewayUrl !== 'string') throw new TypeError('gatewayUrl is required');
  if (!/^https?:$/.test(new URL(gatewayUrl).protocol)) throw new TypeError('gatewayUrl must be http or https');
  if (/[?#]/.test(gatewayUrl)) throw new TypeError('gatewayUrl must not have a query or a fragment');
  const base = gatewayUrl.replace(/\/+$/, '');

  if (typeof wallet?.address !== 'string' || typeof wallet.signTypedData !== 'function') {
    throw new TypeError(
      'wallet must be an account object with address and signTypedData, such as a viem account, not a raw private key',
    );
  }

  if (!Array.isArray(networks) || networks.length === 0) throw new TypeError('networks must not be empty');
  for (const network of networks) {
    const known = NETWORKS.get(network);
    if (!known) throw new TypeError('networks may only list the EVM networks ACG supports, such as eip155:84532');
    if (known.mainnet && allowMainnet !== true) {
      throw new TypeError(`${network} is a mainnet; set allowMainnet to true to accept it`);
    }
  }

  const maxPerCall = toMicro('limits.maxPerCall', options.limits?.maxPerCall);
  const maxPerDay = toMicro('limits.maxPerDay', options.limits?.maxPerDay);

  if (!['paid', 'always', 'never'].includes(approval)) throw new TypeError('approval must be paid, always or never');
  if (allowlist !== undefined && (!Array.isArray(allowlist) || allowlist.some((id) => typeof id !== 'string'))) {
    throw new TypeError('resources must be an array of resource ids');
  }
  const store = options.spendStore ?? memorySpendStore();
  if (typeof store.add !== 'function') throw new TypeError('spendStore must have an add method');
  const attempts: AttemptStore = options.attemptStore ?? new Map<string, Attempt>();
  if ((['get', 'set', 'delete', 'values'] as const).some((method) => typeof attempts[method] !== 'function')) {
    throw new TypeError('attemptStore must have get, set, delete and values methods, like a Map');
  }
  const rpcUrls = new Map(Object.entries(options.rpcUrls ?? {}));
  for (const [network, url] of rpcUrls) {
    if (!networks.includes(network)) throw new TypeError('rpcUrls may only list networks that are in networks');
    // Report the network because the RPC URL may contain an API key
    if (!/^https?:\/\/[^/\s]\S*$/.test(url) || !URL.canParse(url)) {
      throw new TypeError(`rpcUrls for ${network} must be an http or https URL`);
    }
    // `fetch` refuses a URL with credentials
    const { username, password } = new URL(url);
    if (username || password) throw new TypeError(`rpcUrls for ${network} must not contain a username or password`);
  }
  // Skip attempts awaiting their first reply so parallel calls can pay separately
  const awaited = new Set<string>();
  const fetchImpl = options.fetch ?? globalThis.fetch;

  // Accept exact EIP-3009 offers on configured networks, using their USDC asset
  // This client does not set up Permit2 approvals or ERC-7710 delegations
  const acceptable = (offer: PaymentRequired['accepts'][number]) => {
    const usdc = NETWORKS.get(offer.network)?.usdc;
    return (
      offer.scheme === 'exact' &&
      networks.includes(offer.network) &&
      (offer.extra?.assetTransferMethod ?? 'eip3009') === 'eip3009' &&
      Number.isInteger(offer.maxTimeoutSeconds) &&
      offer.maxTimeoutSeconds <= MAX_VALIDITY_SECONDS &&
      (usdc === undefined || (typeof offer.asset === 'string' && offer.asset.toLowerCase() === usdc.toLowerCase()))
    );
  };

  // Register the exact scheme for each configured network
  const x402 = new x402Client();
  for (const network of networks) x402.register(network as `${string}:${string}`, new ExactEvmScheme(wallet));
  // Use the hook's limits instead of x402's $1 cap and token allowlist
  x402.setSpendControls(false);
  // Concurrent calls share this client, so track each reservation by its payment challenge
  const reservations = new WeakMap<PaymentRequired, { day: string; amount: bigint }>();
  x402.onBeforePaymentCreation(async ({ selectedRequirements: offer, paymentRequired }) => {
    if (!acceptable(offer)) {
      throw new AgentCommerceError('NETWORK_NOT_ALLOWED', 'Gateway offered a payment that is not acceptable');
    }
    if (!/^\d+$/.test(offer.amount)) throw new AgentCommerceError('PAYMENT_FAILED', 'Gateway sent an invalid price');
    const amount = BigInt(offer.amount);
    if (amount > maxPerCall) throw new AgentCommerceError('LIMIT_EXCEEDED', 'Price is above the per-call limit');
    // Roll back an over-limit reservation; retain it after signing
    const day = new Date().toISOString().slice(0, 10);
    // Check for an integer first because `undefined` and `NaN` would both pass a simple limit check
    const total = String(await store.add(day, amount));
    const valid = /^-?\d+$/.test(total);
    if (!valid || BigInt(total) > maxPerDay) {
      await store.add(day, -amount);
      throw valid
        ? new AgentCommerceError('LIMIT_EXCEEDED', 'Price is above the remaining daily limit')
        : new AgentCommerceError('PAYMENT_FAILED', 'Spend store returned no valid daily total');
    }
    reservations.set(paymentRequired, { day, amount });
  });
  // Release the reservation for the original UTC day, even if signing failed after midnight
  x402.onPaymentCreationFailure(async ({ paymentRequired }) => {
    const reserved = reservations.get(paymentRequired);
    if (reserved) await store.add(reserved.day, -reserved.amount);
  });
  const http = new x402HTTPClient(x402);

  async function send(url: string, init: RequestInit, attempt?: Attempt): Promise<Reply> {
    try {
      // Keep discovery requests and signed payments at the configured gateway
      const response = await fetchImpl(url, { ...init, redirect: 'manual', signal: AbortSignal.timeout(TIMEOUT_MS) });
      return { status: response.status, headers: response.headers, text: await readBody(response) };
    } catch {
      const note = attempt ? MAYBE_SENT : '';
      throw new AgentCommerceError('GATEWAY_UNREACHABLE', `Gateway could not be reached${note}`, undefined, attempt?.id);
    }
  }

  const ok = (reply: Reply) => reply.status >= 200 && reply.status < 300;

  function parse(reply: Reply): unknown {
    if (!(reply.headers.get('content-type') ?? '').includes('json')) return reply.text;
    try {
      return JSON.parse(reply.text);
    } catch {
      return reply.text;
    }
  }

  const gatewayCode = (reply: Reply) => gatewayToken((parse(reply) as { code?: unknown } | null)?.code);

  function backendError(reply: Reply, note = '', attemptId?: string) {
    return new AgentCommerceError(
      'BACKEND_ERROR',
      `Gateway answered HTTP ${reply.status}${detail(gatewayCode(reply))}${note}`,
      reply.status,
      attemptId,
    );
  }

  function settlement(reply: Reply): Payment | null {
    const header = reply.headers.get('PAYMENT-RESPONSE');
    if (!header) return null;
    try {
      return decodePaymentResponseHeader(header);
    } catch {
      return null;
    }
  }

  function challenge(reply: Reply): PaymentRequired | null {
    try {
      const required = http.getPaymentRequiredResponse((name) => reply.headers.get(name), undefined);
      return Array.isArray(required.accepts) ? required : null;
    } catch {
      return null;
    }
  }

  // Only the caller that removes the attempt can release its reservation
  async function close(attempt: Attempt, unpaid = false) {
    try {
      if ((await attempts.delete(attempt.id)) && unpaid) await store.add(attempt.day, -BigInt(attempt.amount));
    } catch {
      console.warn(`agent-commerce: payment attempt ${attempt.id} could not be closed`);
    }
  }

  async function chainStatus({ network, asset, payer, id, expiresAt }: Attempt): Promise<AttemptStatus> {
    const url = rpcUrls.get(network);
    if (!url) return 'unknown';
    const rpc = async (method: string, ...params: unknown[]) => {
      const body = JSON.stringify({ jsonrpc: '2.0', id: 1, method, params });
      const reply = await send(url, { method: 'POST', headers: { 'content-type': 'application/json' }, body });
      return JSON.parse(reply.text).result;
    };
    const nonceUsed = async (block: string) => {
      const data = `${AUTHORIZATION_STATE}${payer.slice(2).toLowerCase().padStart(64, '0')}${id.slice(2)}`;
      const used = await rpc('eth_call', { to: asset, data }, block);
      if (!/^0x0{63}[01]$/.test(used)) throw new TypeError('unexpected contract answer');
      return used.endsWith('1');
    };
    try {
      if (BigInt(await rpc('eth_chainId')) !== BigInt(network.split(':')[1]!)) return 'unknown';
      const finalized = await rpc('eth_getBlockByNumber', 'finalized', false);
      if (await nonceUsed('latest')) return 'paid';
      if (BigInt(finalized.timestamp) < expiresAt) return 'pending';
      // Another node may have answered `latest` from an older block. Only the state of the finalized block
      // proves that the payment expired unused.
      return (await nonceUsed(`0x${BigInt(finalized.number).toString(16)}`)) ? 'paid' : 'unpaid';
    } catch {
      return 'unknown';
    }
  }

  async function check(attempt: Attempt): Promise<AttemptStatus> {
    const status = await chainStatus(attempt);
    if (status === 'unpaid') await close(attempt, true);
    return status;
  }

  // Save before sending so the client can reuse the payment if the reply is lost
  async function record(attempt: Attempt) {
    awaited.add(attempt.id);
    try {
      await attempts.set(attempt.id, attempt);
    } catch {
      awaited.delete(attempt.id);
      try {
        // Clear any partial write before releasing the reservation, since a later call could resend the payment
        await attempts.delete(attempt.id);
        await store.add(attempt.day, -BigInt(attempt.amount));
      } catch {
        // Keep the amount in the daily total if cleanup fails
      }
      throw new AgentCommerceError('PAYMENT_FAILED', 'Payment attempt could not be saved; nothing was sent');
    }
  }

  async function sign(required: PaymentRequired, resource: string, call: string): Promise<Attempt> {
    try {
      // Filter unacceptable offers before x402 selects one
      const accepts = required.accepts.filter(acceptable);
      if (accepts.length === 0) {
        throw new AgentCommerceError('NETWORK_NOT_ALLOWED', 'Gateway offered no exact USDC payment that expires within an hour on an allowed network');
      }
      const offered = { ...required, accepts };
      const payload = await x402.createPaymentPayload(offered);
      // Give each payment a unique ID so ACG can find the stored response if we resend it
      const { info } = (payload.extensions?.['payment-identifier'] ?? {}) as { info?: { required?: unknown; id?: string } };
      if (typeof info?.required === 'boolean') info.id = crypto.randomUUID();
      const { authorization } = payload.payload as { authorization: { from: string; nonce: string; validBefore: string } };
      const { day, amount } = reservations.get(offered)!;
      const attempt: Attempt = {
        id: authorization.nonce,
        call,
        resource,
        network: payload.accepted.network,
        asset: payload.accepted.asset,
        payer: authorization.from,
        amount: String(amount),
        day,
        expiresAt: Number(authorization.validBefore),
        payment: http.encodePaymentSignatureHeader(payload)['PAYMENT-SIGNATURE']!,
      };
      await record(attempt);
      return attempt;
    } catch (error) {
      if (error instanceof AgentCommerceError) throw error;
      throw new AgentCommerceError('PAYMENT_FAILED', 'Payment could not be created');
    }
  }

  // Associate payment errors with the signed request that produced this reply
  function finish(reply: Reply, attempt?: Attempt): InvokeResult {
    const payment = settlement(reply);
    const transaction = token(payment?.transaction, /^0x[0-9a-fA-F]{64}$/);
    const tx = transaction && `tx ${transaction}`;
    if (payment?.success === false || (attempt && reply.status === 402)) {
      const reason = reasonToken(payment?.errorReason ?? challenge(reply)?.error);
      if (reply.status === 402) {
        throw new AgentCommerceError('PAYMENT_FAILED', `Gateway did not accept the payment${detail(gatewayCode(reply), reason)}`);
      }
      // Failed settlement on another status (ACG uses 502) may still complete on chain
      throw new AgentCommerceError(
        'PAYMENT_FAILED',
        `Settlement not confirmed${detail(reason, tx)}; the payment may still complete on chain, repeat the call to check`,
        undefined,
        attempt?.id,
      );
    }
    if (!ok(reply)) {
      if (!attempt) throw backendError(reply);
      // With `upfront`, ACG can settle the payment before the backend fails
      if (payment?.success === true) throw backendError(reply, `; the payment was settled${detail(tx)}`);
      throw backendError(reply, MAYBE_SENT, attempt.id);
    }
    const redelivered = reply.headers.get('idempotent-replayed') === 'true';
    return { status: reply.status, body: parse(reply), payment, redelivered };
  }

  // Look for earlier payments that match this call and can be resent
  async function findOpen(call: string): Promise<Attempt[]> {
    try {
      return [...(await attempts.values())].filter((attempt) => attempt.call === call && !awaited.has(attempt.id));
    } catch {
      throw new AgentCommerceError('PAYMENT_FAILED', 'Payment attempts could not be read; nothing was sent');
    }
  }

  // Hold back a payment that could still settle if the current settings would not allow it
  function allowResend(attempt: Attempt, status: AttemptStatus) {
    const amount = BigInt(attempt.amount);
    if (networks.includes(attempt.network) && amount <= maxPerCall && amount <= maxPerDay) return;
    // A used or expired payment cannot charge the buyer, and the gateway may still have its result
    if (status === 'paid' || Date.now() / 1000 >= attempt.expiresAt) return;
    throw new AgentCommerceError(
      'PAYMENT_UNRESOLVED',
      'The earlier payment for this call is outside the current networks or limits; nothing was sent, repeat the call after the payment expires',
      undefined,
      attempt.id,
    );
  }

  // Handle the reply to a saved payment without signing a new one
  async function repeat(attempt: Attempt, status: AttemptStatus, reply: Reply): Promise<InvokeResult> {
    const settled = settlement(reply)?.success;
    if (ok(reply) && settled !== false) {
      await close(attempt);
      return finish(reply, attempt);
    }
    // ACG refuses a saved payment with 402 or 409; another status can come from a proxy and says nothing about it
    const refused = (reply.status === 402 || reply.status === 409) && !reply.headers.has('retry-after');
    const paid = settled === true || (refused && status === 'paid');
    // Without an RPC URL, warn once if the gateway refuses an expired payment, then close the attempt
    const lost = refused && !rpcUrls.has(attempt.network) && Date.now() / 1000 >= attempt.expiresAt;
    if (paid || lost) {
      await close(attempt);
      throw new AgentCommerceError(
        'PAYMENT_UNRESOLVED',
        `The earlier payment for this call ${paid ? 'was settled' : 'may have been charged'}, but its result is not available; a new call makes a new payment`,
      );
    }
    throw new AgentCommerceError(
      'PAYMENT_UNRESOLVED',
      'The earlier payment for this call is not confirmed yet, and nothing new was paid; repeat the call later',
      undefined,
      attempt.id,
    );
  }

  return {
    async listTools() {
      const reply = await send(`${base}/api/resources`, { headers: { accept: 'application/json' } });
      if (!ok(reply)) throw backendError(reply);
      const list = (parse(reply) as { resources?: unknown } | null)?.resources;
      if (!Array.isArray(list)) {
        throw new AgentCommerceError('BACKEND_ERROR', 'Gateway sent an unexpected resource list', reply.status);
      }

      const tools: ResourceTool[] = [];
      for (const resource of list as Resource[]) {
        if (typeof resource?.id !== 'string') continue;
        const paid = resource.pricing?.type !== 'free';
        const skipped = !has(resource.exposedVia, 'http')
          ? 'not exposed over http'
          : paid && !has(resource.paymentMethods, 'x402')
            ? 'not payable with x402'
            : allowlist && !allowlist.includes(resource.id)
              ? 'not in the resources allowlist'
              : undefined;
        if (skipped) {
          console.warn(`agent-commerce: skipped resource "${resource.id}": ${skipped}`);
          continue;
        }
        const text = resource.description || resource.name || resource.id;
        const { amount, currency } = resource.pricing ?? {};
        tools.push({
          name: resource.id,
          description: `${/[.!?]$/.test(text) ? text : `${text}.`} ${
            !paid ? 'Free.' : amount && currency ? `Costs ${amount} ${currency} per call.` : 'Paid.'
          }`,
          inputSchema: resource.inputSchema ?? { type: 'object', properties: {} },
          paid,
          needsApproval: approval === 'always' || (approval === 'paid' && paid),
        });
      }
      return tools;
    },

    async invoke(resource, input = {}) {
      const url = `${base}/api/resources/${encodeURIComponent(resource)}/invoke`;
      let body: string;
      let call: string;
      try {
        body = JSON.stringify(input);
        call = await callId(wallet.address.toLowerCase(), base, resource, input);
      } catch {
        throw new AgentCommerceError('INPUT_INVALID', 'Input is not valid JSON data; nothing was sent');
      }
      const post = (attempt?: Attempt) => {
        const headers = { 'content-type': 'application/json', accept: 'application/json' };
        const payment = attempt && { 'PAYMENT-SIGNATURE': attempt.payment };
        return send(url, { method: 'POST', headers: { ...headers, ...payment }, body }, attempt);
      };

      // Parallel identical calls can leave several open attempts
      const kept: { attempt: Attempt; status: AttemptStatus }[] = [];
      for (const attempt of await findOpen(call)) {
        const status = await check(attempt);
        if (status !== 'unpaid') kept.push({ attempt, status });
      }
      // Prefer a payment the chain already used, because resending another one could complete a second purchase
      const open = kept.find(({ status }) => status === 'paid') ?? kept[0];
      if (open) {
        allowResend(open.attempt, open.status);
        return repeat(open.attempt, open.status, await post(open.attempt));
      }

      const first = await post();
      if (first.status !== 402) return finish(first);

      const required = challenge(first);
      if (!required) throw backendError(first);
      const attempt = await sign(required, resource, call);
      try {
        // Only a later invocation can resend this payment
        const reply = await post(attempt);
        const settled = settlement(reply)?.success;
        // Close on delivery, rejection or confirmed settlement, even if the backend failed
        if (reply.status === 402 || settled === true || (ok(reply) && settled !== false)) await close(attempt);
        return finish(reply, attempt);
      } finally {
        awaited.delete(attempt.id);
      }
    },

    async checkAttempt(id) {
      const attempt = await attempts.get(id);
      return attempt && check(attempt);
    },
  };
}

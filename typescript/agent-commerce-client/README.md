# @devlab.group/agent-commerce-client

Buyer-side client for [Agent Commerce Gateway](https://acg.devlab.group) (ACG). It discovers and invokes gateway
resources, paying with [x402](https://www.x402.org) (`exact` scheme on EVM chains) within spending limits that the
calling model cannot change.

Framework wrappers use this client for payments. For the Vercel AI SDK, see
[`@devlab.group/agent-commerce-ai-sdk`](https://www.npmjs.com/package/@devlab.group/agent-commerce-ai-sdk). The behavior
contract shared with the Python client is the [buyer core page](https://acg.devlab.group/docs/integrations/buyer-core).

## Install

```bash
npm install @devlab.group/agent-commerce-client viem
```

Node.js 20 or later. `viem` provides the wallet account.

## Quick start

```ts
import { privateKeyToAccount } from 'viem/accounts';
import { AgentCommerceError, createAgentCommerceClient } from '@devlab.group/agent-commerce-client';

const client = createAgentCommerceClient({
  gatewayUrl: 'https://merchant.example.com',
  wallet: privateKeyToAccount(process.env.BUYER_PRIVATE_KEY as `0x${string}`),
  networks: ['eip155:84532'],
  limits: { maxPerCall: '0.05', maxPerDay: '1.00' },
});

for (const tool of await client.listTools()) {
  console.log(`${tool.name}: ${tool.description}`);
}

try {
  const { status, body, payment } = await client.invoke('report', { topic: 'solar panels' });
  console.log(status, body, payment?.transaction);
} catch (error) {
  if (!(error instanceof AgentCommerceError)) throw error;
  console.error(error.code, error.status, error.message);
}
```

`BUYER_PRIVATE_KEY` is read by your application. Pass the resulting account object to the client; raw private keys are
rejected. Use a dedicated wallet that holds little more than the daily limit.

`invoke` returns `{ status, body, payment, redelivered }`: the HTTP status, response body and decoded `PAYMENT-RESPONSE`
header (network, transaction hash, payer). `redelivered` is `true` if the gateway returned the stored response of an
earlier call, which can be old. The body is parsed when its `Content-Type` contains `json` and parsing succeeds;
otherwise it remains text. `payment` is `null` when the response has no valid payment header, as with a free call.

## Options

| Option              | Required | Meaning                                                                                                  |
| ------------------- | -------- | -------------------------------------------------------------------------------------------------------- |
| `gatewayUrl`        | Yes      | Gateway base URL using `http` or `https` with no query string or fragment                                |
| `wallet`            | Yes      | Account object with `address` and `signTypedData`, for example a viem account                            |
| `networks`          | Yes      | Allowed networks, from the table below, for example `eip155:84532` (Base Sepolia)                        |
| `limits.maxPerCall` | Yes      | Per-invocation limit in USDC, a decimal string with up to 6 decimals                                     |
| `limits.maxPerDay`  | Yes      | Limit per UTC day in USDC                                                                                |
| `resources`         | No       | Allowlist of resource ids; every eligible resource when omitted                                          |
| `allowMainnet`      | No       | Must be `true` before any mainnet network is accepted                                                    |
| `approval`          | No       | `paid` (default), `always` or `never`; sets `needsApproval` on each tool                                 |
| `spendStore`        | No       | Daily spending counter; process memory by default                                                        |
| `attemptStore`      | No       | Open [payment attempts](#payment-attempts). The default store keeps them in memory                       |
| `rpcUrls`           | No       | JSON-RPC URL, without a username or password, for each network where the client checks payments on chain |
| `fetch`             | No       | Gateway and JSON-RPC requests use `globalThis.fetch` unless you supply `fetch`                           |

`networks` accepts the EVM networks below. Payments use each network's USDC, with any asset allowed on local Anvil:

| Kind    | Networks                                                                                                                               |
| ------- | -------------------------------------------------------------------------------------------------------------------------------------- |
| Testnet | `eip155:84532` (Base Sepolia), `eip155:421614` (Arbitrum Sepolia), `eip155:31337` (local Anvil, any asset)                             |
| Mainnet | `eip155:8453` (Base), `eip155:1` (Ethereum), `eip155:137` (Polygon), `eip155:42161` (Arbitrum One), `eip155:43114` (Avalanche C-Chain) |

Mainnet networks require `allowMainnet: true`. Unknown network ids are rejected even with that setting. The USDC address
of each network is listed on the [buyer core page](https://acg.devlab.group/docs/integrations/buyer-core#configuration).

`createAgentCommerceClient()` throws if the configuration is invalid. Each HTTP request has its own 60-second timeout,
including the time to read the full response. Signing takes place outside that timeout.

## Spending limits

The x402 client registers the `exact` scheme for the configured `networks`. When a paid resource returns `402`, the
client filters offers by scheme, network, USDC asset, EIP-3009 transfer method (`extra.assetTransferMethod` absent or
`eip3009`) and validity (`maxTimeoutSeconds` of at most 3600). Permit2 approvals and ERC-7710 delegations are not
supported. The x402 before-payment hook then checks the selected offer before signing:

1. it must meet those conditions;
2. its amount, in USDC base units (6 decimals), must not exceed `limits.maxPerCall`;
3. the amount is added to the day's total in the spend store, and the total must not exceed `limits.maxPerDay`.

If the challenge includes the x402 `payment-identifier` extension, the client assigns a random `id` to each new payment.
Each invocation sends at most one request with `PAYMENT-SIGNATURE` and never retries it automatically.

An unacceptable or over-limit offer throws `NETWORK_NOT_ALLOWED` or `LIMIT_EXCEEDED` before signing. A reservation is
released if it would exceed the daily limit or signing fails. If the client can't save the payment, it sends nothing and
releases the reservation only after clearing any partial write. Once sent, the payment counts toward the daily limit
even if the gateway rejects it. The client releases that amount only if an open attempt expires unused on chain.

Each client has its own spend store in process memory by default; restarting the process resets the daily total. For a
limit that survives restarts or spans processes, pass a `spendStore`: any object with an `add(day, amount)` method that
atomically adds a `bigint` number of USDC base units (negative to roll back) to the total of the UTC day `day`
(`YYYY-MM-DD`) and returns the new total as a `bigint`. If the total doesn't represent an integer, the client throws
`PAYMENT_FAILED` before signing. `SpendStore` defines the interface. `memorySpendStore()` creates the default store.

## Payment attempts

The client saves each signed payment before sending it. If you lose the reply, look for `attemptId` on the error. To
recover the result, call `invoke` again with the same wallet, gateway, resource and input.

Use `rpcUrls` to map each network to a trusted JSON-RPC endpoint. If the chain confirms that the payment expired unused,
the client releases the reservation for the original UTC day and starts a fresh call that may incur a new charge.
Otherwise it resends the saved payment, which can settle only once. The endpoint must still have the contract state for
the finalized block, or the payment's status stays `unknown`.

If you restart the client with other `networks` or lower limits, it holds back a saved payment that they no longer allow
until the payment expires.

On a repeat call, the gateway can return a stored result if redelivery is enabled. If the client resends the payment and
loses the reply, it throws `GATEWAY_UNREACHABLE`. If the reply arrives without a result, it throws `PAYMENT_UNRESOLVED`.
When that error has no attempt ID, another call can charge you again. For example, if the gateway refuses an expired
payment and the network has no configured RPC URL, the client closes the attempt and warns once that you "may have been
charged".

To check an open attempt without contacting the gateway, await `checkAttempt(error.attemptId)`. It returns `paid`,
`unpaid`, `pending` or `unknown`. It returns `undefined` if the attempt isn't open. See the
[buyer core page](https://acg.devlab.group/docs/integrations/buyer-core) for the full retry rules.

To keep attempts across restarts, pass an `attemptStore` with the `get`, `set`, `delete` and `values` methods of a
`Map`. These methods can return promises. The file store below supports one process at a time.

```ts
import { existsSync, readFileSync, renameSync, writeFileSync } from 'node:fs';
import type { Attempt, AttemptStore } from '@devlab.group/agent-commerce-client';

// Keeps open payment attempts in a file, for one process at a time
export function fileAttemptStore(path: string): AttemptStore {
  let attempts = new Map<string, Attempt>(existsSync(path) ? JSON.parse(readFileSync(path, 'utf8')) : []);
  // Write the file first to leave memory unchanged if that fails
  const save = (next: Map<string, Attempt>) => {
    writeFileSync(`${path}.tmp`, JSON.stringify([...next]), { mode: 0o600 });
    renameSync(`${path}.tmp`, path);
    attempts = next;
  };
  return {
    get: (id) => attempts.get(id),
    values: () => attempts.values(),
    set: (id, attempt) => save(new Map(attempts).set(id, attempt)),
    delete: (id) => {
      const next = new Map(attempts);
      if (!next.delete(id)) return false;
      save(next);
      return true;
    },
  };
}
```

Restrict access to the file. The signed payment can grant access to the paid response. Keep `spendStore` as durable as
the attempt store so you don't subtract old reservations from a daily total that has reset.

## Approval

The client records approval requirements but does not prompt the user. `listTools()` sets `needsApproval` to `true` for
paid resources under `approval: 'paid'`, for every tool under `'always'`, for none under `'never'`. The framework
wrapper uses this flag to configure its approval mechanism.

## Errors

`AgentCommerceError` includes a `code` and an HTTP `status` when available. If the error refers to an open payment,
`attemptId` identifies it. The message starts with the code and omits secrets, backend bodies and headers. The client
includes a gateway code or x402 failure reason only if it's a single token such as `INPUT_INVALID` or `invalid_payload`.

| Code                  | When                                                                                                                                                                    |
| --------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `INPUT_INVALID`       | The client couldn't encode the input as JSON. It sent no request.                                                                                                       |
| `LIMIT_EXCEEDED`      | The price is above the per-call limit or the remaining daily allowance                                                                                                  |
| `NETWORK_NOT_ALLOWED` | The gateway offered no `exact` USDC payment on an allowed network that is valid for at most an hour                                                                     |
| `PAYMENT_FAILED`      | The gateway refused the signed payment, or could not confirm settlement; the message then says the payment may still complete on chain                                  |
| `PAYMENT_UNRESOLVED`  | The client resent a saved payment but couldn't retrieve the result, or held it back because it is outside the current networks or limits. It didn't sign a new payment. |
| `BACKEND_ERROR`       | Other HTTP errors, redirects or an initial `402` with an unreadable or missing x402 challenge. The error includes the HTTP status.                                      |
| `GATEWAY_UNREACHABLE` | The client couldn't reach the gateway, or couldn't read the full response within 60 seconds and 10 MiB.                                                                 |

If a signed request fails with `BACKEND_ERROR` or `GATEWAY_UNREACHABLE`, the message warns that the client may have sent
the payment and suggests repeating the call. If `PAYMENT-RESPONSE` confirms settlement, `BACKEND_ERROR` says the payment
settled. In the default `authorization` flow, ACG settles only after the backend succeeds.

Resources that the client cannot use (not exposed over HTTP, not payable with x402, or outside `resources`) are excluded
from `listTools()` with one `console.warn` per resource.

## Not supported

MPP, Solana and NEAR rails (only x402 `exact` on EVM), ACP and UCP checkout, the MCP transport, resources that require
an AP2 mandate or other authorization, and wallet key storage.

## License

Apache-2.0

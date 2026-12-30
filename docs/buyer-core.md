# Buyer core

The buyer core lets an agent discover and pay for resources behind an Agent Commerce Gateway (ACG). The Python and
TypeScript implementations use the same conformance suite in [`conformance/`](../conformance):

| Language   | Package                                     |
| ---------- | ------------------------------------------- |
| Python     | `agent-commerce-client` (PyPI)              |
| TypeScript | `@devlab.group/agent-commerce-client` (npm) |

Framework integrations ([LangChain](langchain.md), [Microsoft Agent Framework](microsoft-agent-framework.md),
[Vercel AI SDK](ai-sdk.md)) map core resources to framework tools and approval settings. The core handles payments.

The core talks to the gateway only through its public HTTP contract: `GET /api/resources`,
`POST /api/resources/{id}/invoke` and x402 v2 headers (`PAYMENT-REQUIRED`, `PAYMENT-SIGNATURE`, `PAYMENT-RESPONSE`).
Merchants need no gateway changes to use these clients.

## Configuration

| Python          | TypeScript          | Required | Meaning                                                                                                  |
| --------------- | ------------------- | -------- | -------------------------------------------------------------------------------------------------------- |
| `gateway_url`   | `gatewayUrl`        | Yes      | Gateway base URL using `http` or `https` with no query string or fragment                                |
| `signer`        | `wallet`            | Yes      | Wallet object (`eth_account` account, viem account). Raw keys are refused                                |
| `networks`      | `networks`          | Yes      | Allowed CAIP-2 EVM networks, for example `eip155:84532` (Base Sepolia)                                   |
| `max_per_call`  | `limits.maxPerCall` | Yes      | Per-invocation limit in USDC, a decimal string such as `"0.05"`                                          |
| `max_per_day`   | `limits.maxPerDay`  | Yes      | Limit per UTC day in USDC                                                                                |
| `resources`     | `resources`         | No       | Allowlist of resource ids; every eligible resource when omitted                                          |
| `allow_mainnet` | `allowMainnet`      | No       | Must be `true` before any mainnet network is accepted                                                    |
| `approval`      | `approval`          | No       | `paid` (default), `always` or `never`: which tools need human approval                                   |
| `spend_store`   | `spendStore`        | No       | Daily spending counter; process memory by default                                                        |
| `attempt_store` | `attemptStore`      | No       | Open [payment attempts](#payment-attempts). The default store keeps them in memory                       |
| `rpc_urls`      | `rpcUrls`           | No       | JSON-RPC URL, without a username or password, for each network where the client checks payments on chain |
| -               | `fetch`             | No       | Gateway and JSON-RPC requests use `globalThis.fetch` unless you supply `fetch`                           |
| `transport`     | -                   | No       | HTTP transport override for tests (Python); closed after each call                                       |

Limits must be non-negative decimal strings with up to 6 decimal places. `networks` accepts the EVM networks below.
Payments use each network's USDC, with any asset allowed on local Anvil:

| Network           | Id              | Kind    | USDC                                         |
| ----------------- | --------------- | ------- | -------------------------------------------- |
| Local Anvil       | `eip155:31337`  | testnet | any asset (local development chain)          |
| Base Sepolia      | `eip155:84532`  | testnet | `0x036CbD53842c5426634e7929541eC2318f3dCF7e` |
| Arbitrum Sepolia  | `eip155:421614` | testnet | `0x75faf114eafb1BDbe2F0316DF893fd58CE46AA4d` |
| Base              | `eip155:8453`   | mainnet | `0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913` |
| Ethereum          | `eip155:1`      | mainnet | `0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48` |
| Polygon           | `eip155:137`    | mainnet | `0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359` |
| Arbitrum One      | `eip155:42161`  | mainnet | `0xaf88d065e77c8cC2239327C5EDb3A432268e5831` |
| Avalanche C-Chain | `eip155:43114`  | mainnet | `0xB97EF9Ef8734C71904D8002F8b6Bc66Dd9c48a6E` |

Mainnet networks require `allow_mainnet=True` in Python or `allowMainnet: true` in TypeScript. Unknown network ids are
rejected even with that setting. Invalid configuration fails during client construction. An empty `resources` list
excludes every resource; omit it to include all eligible resources.

## Discovery

The core reads `GET /api/resources` and keeps resources that meet all three conditions:

- `exposedVia` includes `http`;
- `pricing.type` is `free`, or `paymentMethods` includes `x402`;
- the `resources` allowlist is absent or lists its `id`.

Each resource excluded by these filters produces one warning. Eligible resources become tool descriptions:

- `name`: the resource `id`;
- `description`: `description`, falling back to `name`, then `id`; a full stop is added unless the text ends with `.`,
  `!` or `?`, followed by a space and `Costs <amount> <currency> per call.`, `Free.`, or `Paid.` when the price has no
  fixed amount;
- `inputSchema`: `inputSchema`, or `{"type": "object", "properties": {}}`;
- `paid`: `true` unless `pricing.type` is `free`;
- `needsApproval`: `paid` under `approval: paid`, always `true` under `always`, always `false` under `never`.

Free pricing covers only the gateway's own charge. If a merchant exposes an ACP or UCP checkout operation over `http`,
it becomes a free tool that needs no approval under `approval: paid`, although completing a checkout can place an order
and charge the buyer. To prevent that, list only the resources you want in `resources` or set `approval` to `always`.

## Invocation and spending limits

An invocation sends the tool input as the JSON body of `POST /api/resources/{id}/invoke`. A free resource returns its
result directly. A paid resource returns `402` with an x402 challenge. The core pays through the official x402 client
(`@x402/fetch` and `@x402/evm`, or the Python `x402` package):

1. An offer is acceptable only with the `exact` scheme, a network listed in `networks`, that network's USDC, the
   EIP-3009 transfer method (`extra.assetTransferMethod` absent or `eip3009`; Permit2 would need a prior on-chain
   approval) and a `maxTimeoutSeconds` of at most 3600. The gateway chooses how long a signed payment stays valid, and a
   lost reply can block the same call for that long. Unacceptable offers are removed before the x402 client selects one.
   The exact EVM scheme is registered for the listed networks. If no acceptable offer remains, the core signs nothing.
2. Before the payload is signed, the x402 before-payment hook checks the selected offer's network, scheme, asset and
   transfer method again. Its amount, in USDC base units (6 decimals), must fit both the per-call limit and the
   remaining daily allowance. The hook atomically reserves that amount in the spend store before signing. A rejected
   offer is never signed.
3. If the challenge includes the x402 `payment-identifier` extension, the core assigns each new payment a random `id`.
   ACG can use that ID to return a stored response when the buyer resends the payment.
4. The core saves the signed payment as a [payment attempt](#payment-attempts) before sending it. Each invocation sends
   at most one signed request. The core doesn't follow redirects, and the default transport never retries.
5. If signing fails, the core releases the reservation for the original UTC day. If saving fails, the core sends nothing
   and releases the reservation only after it clears any partial write. Once sent, the amount counts toward the daily
   limit even if the gateway rejects the payment. The core releases it only if an open attempt expires unused on chain.

The model calling the tool cannot change any limit.

Each HTTP request has its own 60-second timeout, including the time to read the full response. Signing takes place
between requests and doesn't count toward either timeout. The core stops reading a response after 10 MiB, counted after
decompression.

A successful `2xx` response returns `{ status, body, payment, redelivered }`: the HTTP status, the body, the decoded
`PAYMENT-RESPONSE` header and whether the gateway marked the response as stored (`Idempotent-Replayed: true`). The body
is parsed as JSON when its `Content-Type` contains `json` and parsing succeeds; otherwise it remains text. `payment`
carries the network, transaction hash and payer, or is `null` when the response has no valid payment header, as with a
free call.

## Payment attempts

A lost reply can leave you without a result even if you paid. The core keeps the signed payment so you can repeat the
call without signing a second payment. Look for `attempt_id` (Python) or `attemptId` (TypeScript) on the error.

On the first signed request, the core closes the attempt if it receives a result, the gateway rejects the payment with
`402`, or `PAYMENT-RESPONSE` confirms settlement. A lost reply, uncertain settlement or backend error without settlement
confirmation leaves it open.

To recover a result, call `invoke` again with the same wallet, gateway, resource and input. The order of JSON object
keys doesn't matter. If the network has an RPC endpoint, the core checks the open attempt first. If it expired unused,
the core releases the reservation for the original UTC day and starts a fresh call. That call may incur a new charge. If
several open attempts match the call, the core checks each of them and prefers one that is already `paid`.

Otherwise the core resends the saved `PAYMENT-SIGNATURE` without reserving more money. This can complete a purchase that
never reached the gateway. The token contract accepts the same nonce only once. To retrieve a previous result, the
resource must have
[`idempotency.redelivery`](https://github.com/devlab-group/agent-commerce/blob/master/docs/configuration.md) enabled and
ACG must still have the response. That response can be old: check `redelivered` if the age of the data matters.

The core compares a saved payment with the current `networks` and limits before resending it. If a restart with tighter
settings would no longer allow the payment, the core holds it back and reports `PAYMENT_UNRESOLVED` without sending
anything. It resends such a payment only if the chain shows it `paid` or after it expires, when it can no longer charge
you.

| Response to the saved payment                                                        | What the core does                                                                    |
| ------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------- |
| The gateway returns the result                                                       | Closes the attempt and returns the result                                             |
| The gateway confirms settlement without a result, or refuses a payment marked `paid` | Closes the attempt and reports `PAYMENT_UNRESOLVED` once                              |
| The gateway refuses a locally expired payment and no RPC URL is configured           | Closes the attempt and reports `PAYMENT_UNRESOLVED` once with "may have been charged" |
| Any other response without a result                                                  | Reports `PAYMENT_UNRESOLVED` and keeps the attempt open                               |
| No reply or an incomplete response                                                   | Reports `GATEWAY_UNREACHABLE` and keeps the attempt open                              |

The core treats `402` and `409` as a refusal unless the response includes `Retry-After`. Other statuses, such as `403`,
`404` or `408`, can come from a proxy in front of the gateway and leave the attempt open. After the attempt closes,
repeating the call can charge you again.

Within one client, two identical calls can make separate purchases if the first is still waiting for its initial payment
reply. Clients that share a store can treat each other's calls as repeats even while they're in progress.

To check an attempt without contacting the gateway, use `check_attempt(id)` or `acheck_attempt(id)` in Python, or
`checkAttempt(id)` in TypeScript. If the attempt isn't open, you get `None` in Python or `undefined` in TypeScript.

| Status    | What the client found                                                                                                                               |
| --------- | --------------------------------------------------------------------------------------------------------------------------------------------------- |
| `paid`    | The token contract marks the nonce as used. The attempt stays open so you can still request the result.                                             |
| `unpaid`  | The nonce is unused at a finalized block that has reached expiry. The core closes the attempt and releases the reservation.                         |
| `pending` | The nonce is unused, but the latest finalized block still predates expiry.                                                                          |
| `unknown` | The network has no RPC URL, the request failed, or the endpoint returned the wrong chain ID, an invalid result or no state for the finalized block. |

`paid` alone doesn't prove settlement. The
[USDC contract](https://github.com/circlefin/stablecoin-evm/blob/fc85788bc7c23cefe3df1a757133048bfddadeaa/contracts/v2/EIP3009.sol#L252-L268)
also marks canceled authorizations as used. An expired payment can stay `pending` until the chain finalizes a block at
or after expiry. Finality takes [about 15 minutes on Ethereum](https://ethereum.org/roadmap/single-slot-finality/).
Timing varies by network.

Use trusted endpoints in `rpc_urls` (`rpcUrls`). The core relies on their answers to decide when it can sign another
payment. Client errors omit the RPC URL. Before it reports `unpaid`, the core reads the nonce at the finalized block
itself, because a provider with several nodes can answer `latest` from a node that lags behind. The endpoint must still
have the contract state for that block, which can be many blocks old on an L2. If the node has pruned it, the status is
`unknown` and the attempt stays open.

By default, open attempts disappear when the process restarts. To keep them, pass a mutable mapping as `attempt_store`
in Python. In TypeScript, pass an `attemptStore` with the `get`, `set`, `delete` and `values` methods of a `Map`. Those
methods can return promises. Both package READMEs show how to store attempts in a file.

- Finish each write before returning or resolving. The core sends the payment as soon as the write succeeds.
- Remove attempts atomically and report whether the entry existed. Only the caller that removed an unused attempt can
  subtract its amount from the daily total.
- Keep `spend_store` (`spendStore`) as durable as the attempt store. If the daily total resets, releasing an old
  reservation can drive it below zero.
- Restrict access to the store. Anyone with the signed payment may be able to retrieve the paid response. The store
  holds a hash of the call. It doesn't contain the raw tool input.

## Errors

Runtime failures raise `AgentCommerceError`. Its short message starts with the code and omits secrets, so frameworks can
show it to the model. For example: `LIMIT_EXCEEDED: Price is above the per-call limit`.

| Code                  | When                                                                                                                                                                                                                                                                                                                                                        |
| --------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `INPUT_INVALID`       | The client couldn't encode the input as JSON. It sent no request.                                                                                                                                                                                                                                                                                           |
| `LIMIT_EXCEEDED`      | The price is above the per-call limit or the remaining daily allowance                                                                                                                                                                                                                                                                                      |
| `NETWORK_NOT_ALLOWED` | The gateway offered no acceptable payment: `exact`, EIP-3009, USDC, allowed network, valid for at most an hour                                                                                                                                                                                                                                              |
| `PAYMENT_FAILED`      | The core couldn't create a payment or access the attempt store, or the gateway rejected the signed payment (HTTP `402`). If `PAYMENT-RESPONSE` reports failure on another status (ACG uses `502`), the payment may still settle on chain. The message includes a valid transaction hash if available. You can [check the attempt](#payment-attempts) later. |
| `PAYMENT_UNRESOLVED`  | The core resent a [saved payment](#payment-attempts) but couldn't retrieve the result, or held it back because it is outside the current networks or limits. It didn't sign a new payment.                                                                                                                                                                  |
| `BACKEND_ERROR`       | Other HTTP errors, redirects or an initial `402` with an unreadable or missing x402 challenge. The error includes the HTTP status.                                                                                                                                                                                                                          |
| `GATEWAY_UNREACHABLE` | The client couldn't reach the gateway, or couldn't read the full response within 60 seconds and 10 MiB.                                                                                                                                                                                                                                                     |

If a signed request fails with `BACKEND_ERROR` or `GATEWAY_UNREACHABLE`, the message warns that the client may have sent
the payment and suggests repeating the call. If `PAYMENT-RESPONSE` confirms settlement, `BACKEND_ERROR` says the payment
settled. In the default `authorization` flow, ACG settles only after the backend succeeds.

## Not supported

MPP, Solana and NEAR rails (only x402 `exact` on EVM), ACP and UCP checkout, the MCP transport, resources that require
an AP2 mandate or other authorization, and wallet key storage.
